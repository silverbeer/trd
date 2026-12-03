"""A k3s-owned home refuses a read-write open from outside the cluster (SB-1910).

DuckDB's file lock does not cross the Mac/VM share, so a writer on the Mac and
one in a pod both get it and rows are silently lost. scripts/deploy-k3s.sh marks
every engine home it deploys with `.k3s-owned`; from then on only pods (and
read-only opens) touch it. Pure-read CLI commands open read-only, so the owner,
the live runner and the deploy script keep working on the Mac. Writes go through
deploy/trd-pod.sh, exercised here against a stub kubectl — never a cluster.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

import trd.cli.app as cli
import trd.db.connection as connection
from trd.cli.app import app
from trd.config import get_settings
from trd.db.connection import (
    HOST_WRITE_MARKER,
    HOST_WRITE_MARKER_MAX_AGE,
    K3S_OWNED_MARKER,
    connect,
    connect_read_only,
)
from trd.errors import HostWriteInProgressError, HostWriteRefusedError, TrdError

from .conftest import FakeProvider
from .test_engine_close import _cli_live_home

runner = CliRunner()
REPO = Path(__file__).resolve().parents[1]
TRD_POD = REPO / "deploy" / "trd-pod.sh"
ENGINE_MODE = REPO / "scripts" / "engine_mode.py"


@pytest.fixture(autouse=True)
def _off_cluster(monkeypatch: pytest.MonkeyPatch):
    """As on the Mac: no pod environment, no override, no override marker left."""
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.delenv("TRD_ALLOW_HOST_WRITE", raising=False)
    yield
    connection._remove_host_write_markers()


def _owned(home: Path) -> Path:
    (home / K3S_OWNED_MARKER).write_text("trd/trd-live-scan\n")
    return home / "trd.duckdb"


# ---------------------------------------------------------------------- guard


def test_a_marked_home_refuses_a_writer_and_creates_nothing(tmp_path: Path) -> None:
    home = tmp_path / "live"
    home.mkdir()
    db = _owned(home)
    with pytest.raises(HostWriteRefusedError) as raised:
        connect(db)
    assert isinstance(raised.value, TrdError)
    assert f"TRD_HOME={home} deploy/trd-pod.sh" in str(raised.value)
    assert "launchctl bootout" in str(raised.value)
    assert sorted(p.name for p in home.iterdir()) == [K3S_OWNED_MARKER]


def test_a_marked_home_still_opens_read_only(tmp_path: Path) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    _owned(tmp_path)
    conn = connect_read_only(db)
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()
    conn.close()


def test_inside_a_pod_the_writer_is_allowed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    connect(_owned(tmp_path)).close()


def test_the_override_writes_its_marker_until_the_process_ends(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TRD_ALLOW_HOST_WRITE", "1")
    connect(_owned(tmp_path)).close()
    assert (tmp_path / HOST_WRITE_MARKER).is_file()
    connection._remove_host_write_markers()  # what atexit runs
    assert not (tmp_path / HOST_WRITE_MARKER).exists()


def test_the_override_marker_names_its_writer(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TRD_ALLOW_HOST_WRITE", "1")
    connect(_owned(tmp_path)).close()
    marker = json.loads((tmp_path / HOST_WRITE_MARKER).read_text())
    assert marker["pid"] == os.getpid()
    assert marker["host"] and datetime.fromisoformat(marker["started_at"])


def test_the_override_marker_goes_when_the_command_ends(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TRD_HOME", str(tmp_path))
    assert runner.invoke(app, ["init"]).exit_code == 0
    _owned(tmp_path)
    monkeypatch.setenv("TRD_ALLOW_HOST_WRITE", "1")
    result = runner.invoke(app, ["account", "add", "extra"])
    assert result.exit_code == 0, result.output
    assert not (tmp_path / HOST_WRITE_MARKER).exists()


@pytest.mark.parametrize(
    ("signum", "rc"), [(signal.SIGTERM, 128 + signal.SIGTERM), (signal.SIGINT, -signal.SIGINT)]
)
def test_a_signal_removes_the_override_marker(tmp_path: Path, signum: int, rc: int) -> None:
    _owned(tmp_path)
    code = (
        "import sys, time; from pathlib import Path; from trd.db.connection import connect; "
        "connect(Path(sys.argv[1])); print('up', flush=True); time.sleep(60)"
    )
    env = {**os.environ, "TRD_ALLOW_HOST_WRITE": "1"}
    env.pop("KUBERNETES_SERVICE_HOST", None)
    proc = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path / "trd.duckdb")],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdout is not None and proc.stdout.readline() == "up\n"
    assert (tmp_path / HOST_WRITE_MARKER).exists()
    proc.send_signal(signum)
    assert proc.wait(timeout=20) == rc
    assert not (tmp_path / HOST_WRITE_MARKER).exists()


def _stale_marker(home: Path, hours: float) -> None:
    started = datetime.now(UTC) - timedelta(hours=hours)
    marker = home / HOST_WRITE_MARKER
    marker.write_text(
        json.dumps({"pid": 1, "host": "mac", "started_at": started.isoformat()}) + "\n"
    )
    os.utime(marker, (started.timestamp(), started.timestamp()))


def test_a_pod_ignores_a_stale_marker_loudly(tmp_path: Path, monkeypatch, capsys) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    _stale_marker(tmp_path, hours=HOST_WRITE_MARKER_MAX_AGE.total_seconds() / 3600 + 1)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    connect(db).close()
    err = capsys.readouterr().err
    assert "WARNING" in err and str(tmp_path / HOST_WRITE_MARKER) in err


def test_a_pod_respects_a_fresh_json_marker(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    _stale_marker(tmp_path, hours=0.5)
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    with pytest.raises(HostWriteInProgressError):
        connect(db)


def test_a_pod_will_not_write_while_the_mac_does(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    (tmp_path / HOST_WRITE_MARKER).write_text("pid 1\n")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.43.0.1")
    with pytest.raises(HostWriteInProgressError):
        connect(db)
    connect_read_only(db).close()  # reads are never blocked


@pytest.mark.parametrize("value", ["", "0", "yes"])
def test_only_the_exact_override_counts(tmp_path: Path, monkeypatch, value: str) -> None:
    monkeypatch.setenv("TRD_ALLOW_HOST_WRITE", value)
    with pytest.raises(HostWriteRefusedError):
        connect(_owned(tmp_path))


def test_an_unmarked_home_is_untouched(tmp_path: Path) -> None:
    connect(tmp_path / "trd.duckdb").close()


def test_read_only_on_a_missing_database_is_a_trd_error(tmp_path: Path) -> None:
    with pytest.raises(TrdError, match="trd init"):
        connect_read_only(tmp_path / "trd.duckdb")
    assert list(tmp_path.iterdir()) == []


# ------------------------------------------------------------------------ CLI


def _main(args: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    """The real entry point in a fresh process: exit code and stdout as a caller sees them."""
    env = {k: v for k, v in os.environ.items() if k != "KUBERNETES_SERVICE_HOST"}
    env.pop("TRD_ALLOW_HOST_WRITE", None)
    env["TRD_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, "-c", "from trd.cli.app import main; main()", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_a_write_command_on_a_marked_home_names_the_exact_pod_command(tmp_path: Path) -> None:
    home = tmp_path / "live"
    connect(home / "trd.duckdb").close()
    _owned(home)
    done = _main(["engine", "halt", "--reason", "a test", "--json"], home)
    assert done.returncode == 1, done.stderr
    doc = json.loads(done.stdout)
    assert doc["error"] == "HostWriteRefusedError"
    assert (
        f"TRD_HOME={home} deploy/trd-pod.sh engine halt --reason 'a test' --json"
        in (doc["message"])
    )


def test_a_write_command_in_process_is_refused(cli_env: FakeProvider, monkeypatch) -> None:
    _cli_live_home(cli_env, monkeypatch, "AAA")
    _owned(get_settings().db_path.parent)
    result = runner.invoke(app, ["engine", "halt", "--json"])
    assert result.exit_code == 1
    assert isinstance(result.exception, HostWriteRefusedError)


def test_restore_force_refuses_before_deleting_anything(
    cli_env: FakeProvider, monkeypatch, tmp_path: Path
) -> None:
    _cli_live_home(cli_env, monkeypatch, "AAA")
    backup = tmp_path / "backup.json"
    assert runner.invoke(app, ["backup", str(backup)]).exit_code == 0
    db = get_settings().db_path
    _owned(db.parent)
    size = db.stat().st_size
    result = runner.invoke(app, ["restore", str(backup), "--force"])
    assert isinstance(result.exception, HostWriteRefusedError)
    assert db.is_file() and db.stat().st_size == size


def _reconcile_snapshot(tmp_path: Path) -> str:
    path = tmp_path / "positions.json"
    path.write_text(
        json.dumps(
            {"as_of": "2026-08-03T14:22:00", "positions": [{"symbol": "AAA", "quantity": "10"}]}
        )
    )
    return str(path)


@pytest.mark.parametrize(
    "args",
    [
        ["engine", "intents", "--json"],
        ["engine", "status", "--json"],
        ["engine", "positions", "--json"],
        ["engine", "report", "--json"],
        ["engine", "runs", "--json"],
        ["engine", "signals", "--json"],
        ["engine", "cash", "--json"],
        ["engine", "why", "AAA", "--json"],
        ["engine", "outbox", "--json"],
        ["engine", "guard", "--json"],
        ["engine", "config", "--json"],
        ["engine", "human", "--json"],
        ["engine", "outcomes", "--json"],
        ["engine", "rules"],
        ["history", "--all-time", "--all", "--json"],
        ["equity", "--all", "--json"],
        ["backup", "{tmp}/out.json"],
        ["engine", "reconcile", "{snapshot}", "--account", "brokerage", "--json"],
        ["engine", "daily-report", "--engines", "live={home}", "--json"],
    ],
)
def test_read_commands_work_on_a_marked_live_home(
    cli_env: FakeProvider, monkeypatch, tmp_path: Path, args: list[str]
) -> None:
    """Read-only connections all the way down: a write on any of these paths
    would fail in DuckDB here, so passing proves the path only reads."""
    _cli_live_home(cli_env, monkeypatch, "AAA")
    home = get_settings().db_path.parent
    _owned(home)
    fill = {"tmp": str(tmp_path), "home": str(home), "snapshot": _reconcile_snapshot(tmp_path)}
    result = runner.invoke(app, [a.format(**fill) for a in args])
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(
        result.exception
    )
    if args[0] == "equity":
        # The fixture stores no price history, so the curve answers a clean
        # TrdError; what matters is that it got that far on a read-only open.
        assert "No price history" in result.output
        return
    assert result.exit_code == 0, result.output
    if "--json" in args:
        doc = json.loads(result.output)
        assert not (isinstance(doc, dict) and "error" in doc), doc


@pytest.mark.parametrize(
    "args",
    [
        ["engine", "cash", "--bridge", "50", "--json"],
        ["engine", "guard", "--max-order", "30", "--json"],
        ["engine", "outcomes", "--backfill", "--json"],
    ],
)
def test_a_read_command_with_a_writing_flag_still_needs_a_writer(
    cli_env: FakeProvider, monkeypatch, args: list[str]
) -> None:
    _cli_live_home(cli_env, monkeypatch, "AAA")
    _owned(get_settings().db_path.parent)
    result = runner.invoke(app, args)
    assert isinstance(result.exception, HostWriteRefusedError)


def test_a_live_send_without_private_terms_warns(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.setenv("TRD_PRIVATE_TERMS", str(tmp_path / "missing.txt"))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    cli._send(["hello"], alert=True)
    assert "private-terms" in capsys.readouterr().err


def test_a_live_send_with_private_terms_does_not_warn(monkeypatch, tmp_path: Path, capsys) -> None:
    terms = tmp_path / "terms.txt"
    terms.write_text("somename\n")
    monkeypatch.setenv("TRD_PRIVATE_TERMS", str(terms))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    cli._send(["hello"], alert=True)
    assert "private-terms" not in capsys.readouterr().err


# ------------------------------------------------------- scripts/engine_mode.py


def _mode(db: Path) -> str:
    done = subprocess.run(
        [sys.executable, str(ENGINE_MODE), str(db)], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_engine_mode_reads_the_database_not_the_marker(
    cli_env: FakeProvider, monkeypatch, tmp_path: Path
) -> None:
    assert _mode(tmp_path / "nothing.duckdb") == "none"
    db = get_settings().db_path
    assert _mode(db) == "none"  # a home with no engine configured
    _cli_live_home(cli_env, monkeypatch, "AAA")
    cli._close_engine_conns()
    assert _mode(db) == "live"


def test_engine_mode_paper(cli_env: FakeProvider) -> None:
    cli_env.add_symbol("AAA", price="100")
    assert runner.invoke(app, ["engine", "init", "--symbols", "AAA"]).exit_code == 0
    cli._close_engine_conns()
    assert _mode(get_settings().db_path) == "paper"


# ---------------------------------------------------------------- trd-pod.sh


_STUB_KUBECTL = '''#!{python}
"""A stub kubectl: answers what trd-pod.sh asks, and plays the pod's part."""
import json, os, sys

args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
home = os.environ["STUB_HOSTPATH"]
if "create" in args and "--dry-run=client" in args:
    print(json.dumps({{
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {{"name": "NAME", "namespace": "trd",
                      "ownerReferences": [{{"kind": "CronJob", "name": "trd-live-scan"}}]}},
        "spec": {{"backoffLimit": 0, "template": {{"spec": {{
            "restartPolicy": "Never",
            "containers": [{{"name": "trd", "image": "trd:latest", "args": ["x"],
                "env": [{{"name": "TRD_HOME", "value": "/data"}}],
                "volumeMounts": [{{"name": "trd-home", "mountPath": "/data"}}]}}],
            "volumes": [{{"name": "trd-home", "hostPath": {{"path": home, "type": "Directory"}}}}],
        }}}}}},
    }}))
elif "create" in args and "-f" in args:
    job = json.load(open(args[args.index("-f") + 1]))
    os.makedirs(os.path.join(home, ".pod-io"), exist_ok=True)
    with open(os.path.join(home, ".pod-io", job["metadata"]["name"] + ".err"), "w") as err:
        err.write("pod stderr line\\n")
elif "get" in args and "job" in args:
    print(os.environ.get("STUB_JOB_STATE", "1//"), end="")
elif "logs" in args:
    if os.environ.get("STUB_LOGS_FAIL"):
        print("logs gone", file=sys.stderr)
        sys.exit(1)
    print(os.environ.get("STUB_STDOUT", "{{}}"))
elif "get" in args and "pods" in args:
    print(os.environ.get("STUB_EXIT", "0"), end="")
elif "delete" in args:
    pass
else:
    print("unexpected kubectl call: %s" % args, file=sys.stderr)
    sys.exit(99)
'''


@pytest.fixture
def pod_env(tmp_path: Path) -> dict[str, str]:
    if shutil.which("bash") is None or shutil.which("python3") is None:
        pytest.skip("needs bash and python3")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "kubectl"
    stub.write_text(_STUB_KUBECTL.format(python=sys.executable))
    stub.chmod(0o755)
    home = (tmp_path / "live").resolve()
    home.mkdir()
    (home / K3S_OWNED_MARKER).write_text("trd/trd-live-scan\n")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("TRD_POD_", "TRD_KUBE", "KUBECTL", "TRD_HOME"))
    }
    env.update(
        {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TRD_HOME": str(home),
            "STUB_HOSTPATH": str(home),
            "STUB_LOG": str(tmp_path / "kubectl.log"),
            "TRD_POD_DRY_RUN": "1",
        }
    )
    return env


def _pod(
    env: dict[str, str], *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(TRD_POD), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=60,
    )


def _calls(env: dict[str, str]) -> list[list[str]]:
    return [json.loads(line) for line in Path(env["STUB_LOG"]).read_text().splitlines()]


def _container(done: subprocess.CompletedProcess[str]) -> dict:
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["spec"]["template"]["spec"]["containers"][0]


def test_trd_pod_dry_run_builds_the_job(pod_env: dict[str, str]) -> None:
    pod_env["TRD_POD_TIMEOUT"] = "200"
    snapshot = f"{pod_env['TRD_HOME']}/runner-io/snapshot.json"
    done = _pod(pod_env, "engine", "fills", snapshot, "--notify", "--json")
    container = _container(done)
    job = json.loads(done.stdout)
    spec = job["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 200
    assert spec["ttlSecondsAfterFinished"] == 600
    assert "ownerReferences" not in job["metadata"]
    assert spec["template"]["spec"]["restartPolicy"] == "Never"
    assert "args" not in container
    assert container["workingDir"] == "/data"
    command = container["command"]
    assert command[:2] == ["sh", "-c"]
    assert command[-5:] == [
        "engine",
        "fills",
        "/data/runner-io/snapshot.json",
        "--notify",
        "--json",
    ]
    assert job["metadata"]["name"] in command[2]  # stderr file named for the job
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["TRD_DB_WAIT_SECONDS"] == "120"
    assert env["TRD_HOME"] == "/data"
    # The CronJob came from the home's marker; the context is pinned, never current.
    (first,) = _calls(pod_env)
    assert first[:2] == ["--context", "rancher-desktop"]
    assert any(a.startswith("--request-timeout") for a in first)
    assert "--from=cronjob/trd-live-scan" in first


def test_trd_pod_never_guesses_the_home(pod_env: dict[str, str]) -> None:
    del pod_env["TRD_HOME"]
    done = _pod(pod_env, "engine", "halt")
    assert done.returncode == 2
    assert "TRD_HOME" in done.stderr
    assert not Path(pod_env["STUB_LOG"]).exists()  # no kubectl call at all


def test_trd_pod_needs_a_marker_or_a_named_cronjob(pod_env: dict[str, str]) -> None:
    (Path(pod_env["TRD_HOME"]) / K3S_OWNED_MARKER).unlink()
    assert _pod(pod_env, "engine", "halt").returncode == 2
    pod_env["TRD_POD_CRONJOB"] = "trd-engine-scan"
    assert _pod(pod_env, "engine", "halt").returncode == 0
    assert "--from=cronjob/trd-engine-scan" in _calls(pod_env)[0]


def test_trd_pod_refuses_a_cronjob_that_mounts_another_home(
    pod_env: dict[str, str], tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    pod_env["STUB_HOSTPATH"] = str(other)
    done = _pod(pod_env, "engine", "halt")
    assert done.returncode == 2
    assert "wrong home" in done.stderr


def test_trd_pod_refuses_while_the_mac_writes(pod_env: dict[str, str]) -> None:
    (Path(pod_env["TRD_HOME"]) / HOST_WRITE_MARKER).write_text("pid 1\n")
    assert _pod(pod_env, "engine", "halt").returncode == 2


def test_trd_pod_ignores_a_stale_marker_loudly(pod_env: dict[str, str]) -> None:
    _stale_marker(Path(pod_env["TRD_HOME"]), hours=3)
    done = _pod(pod_env, "engine", "halt")
    assert done.returncode == 0, done.stderr
    assert "WARNING" in done.stderr and HOST_WRITE_MARKER in done.stderr


def test_trd_pod_respects_a_fresh_marker(pod_env: dict[str, str]) -> None:
    _stale_marker(Path(pod_env["TRD_HOME"]), hours=0.5)
    assert _pod(pod_env, "engine", "halt").returncode == 2


def test_trd_pod_paths(pod_env: dict[str, str]) -> None:
    home = Path(pod_env["TRD_HOME"])
    (home / "runner-io").mkdir()
    (home / "runner-io" / "snap.json").write_text("{}")
    command = _container(
        _pod(
            pod_env,
            "engine",
            "fills",
            "./snap.json",  # relative to the cwd below
            f"--file={home}/runner-io/snap.json",
            "snap.json",  # a bare name that is an existing file here
            "--error",
            "/v1/orders: 400",  # free text, not a path
            cwd=home / "runner-io",
        )
    )["command"]
    assert command[-6:] == [
        "fills",
        "/data/runner-io/snap.json",
        "--file=/data/runner-io/snap.json",
        "/data/runner-io/snap.json",
        "--error",
        "/v1/orders: 400",
    ]


@pytest.mark.parametrize("form", ["{path}", "--file={path}", "./elsewhere.json"])
def test_trd_pod_refuses_an_existing_path_the_pod_cannot_see(
    pod_env: dict[str, str], tmp_path: Path, form: str
) -> None:
    outside = tmp_path / "elsewhere.json"
    outside.write_text("{}")
    done = _pod(pod_env, "engine", "fills", form.format(path=outside), cwd=tmp_path)
    assert done.returncode == 2
    assert "outside" in done.stderr
    assert done.stdout == ""


def test_trd_pod_passes_named_env(pod_env: dict[str, str]) -> None:
    pod_env["TRD_POD_PASS_ENV"] = "TRD_LIVE_ALERT_CHAT_ID NOT_SET_ANYWHERE TRD_DB_WAIT_SECONDS"
    pod_env["TRD_LIVE_ALERT_CHAT_ID"] = "555"
    pod_env.pop("NOT_SET_ANYWHERE", None)
    pod_env["TRD_DB_WAIT_SECONDS"] = "30"
    env = _container(_pod(pod_env, "engine", "halt"))["env"]
    names = [e["name"] for e in env]
    assert len(names) == len(set(names))
    values = {e["name"]: e["value"] for e in env}
    assert values["TRD_LIVE_ALERT_CHAT_ID"] == "555"
    assert values["TRD_DB_WAIT_SECONDS"] == "30"
    assert "NOT_SET_ANYWHERE" not in values


@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "DB_PASSWORD"])
def test_trd_pod_never_copies_a_secret(pod_env: dict[str, str], name: str) -> None:
    pod_env["TRD_POD_PASS_ENV"] = name
    pod_env[name] = "x"
    done = _pod(pod_env, "engine", "halt")
    assert done.returncode == 2
    assert done.stdout == ""


def test_trd_pod_needs_arguments(pod_env: dict[str, str]) -> None:
    assert _pod(pod_env).returncode == 2


def _run(pod_env: dict[str, str], **stub: str) -> subprocess.CompletedProcess[str]:
    pod_env.pop("TRD_POD_DRY_RUN")
    pod_env.update(stub)
    return _pod(pod_env, "engine", "status", "--json")


def test_trd_pod_run_returns_the_pods_output_and_exit_code(pod_env: dict[str, str]) -> None:
    done = _run(pod_env, STUB_STDOUT='{"ok":true}', STUB_EXIT="7")
    assert done.returncode == 7
    assert json.loads(done.stdout) == {"ok": True}
    assert "pod stderr line" in done.stderr
    assert list((Path(pod_env["TRD_HOME"]) / ".pod-io").iterdir()) == []
    assert any("delete" in call for call in _calls(pod_env))


def test_trd_pod_deadline_is_124_and_cleans_up(pod_env: dict[str, str]) -> None:
    done = _run(pod_env, STUB_JOB_STATE="/1/DeadlineExceeded")
    assert done.returncode == 124
    assert done.stdout == ""
    assert "pod stderr line" in done.stderr
    assert list((Path(pod_env["TRD_HOME"]) / ".pod-io").iterdir()) == []
    assert any("delete" in call for call in _calls(pod_env))


def test_trd_pod_lost_output_is_125(pod_env: dict[str, str]) -> None:
    done = _run(pod_env, STUB_LOGS_FAIL="1")
    assert done.returncode == 125
    assert "output could not be read" in done.stderr


# ------------------------------------------------------------- CLI read paths


def test_engine_rules_needs_no_database(tmp_path: Path, monkeypatch) -> None:
    # The default home, absent: an explicit TRD_HOME with no database is refused
    # before any command runs (SB-1366), by design.
    monkeypatch.delenv("TRD_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["engine", "rules"])
    assert result.exit_code == 0, result.output
    assert "stop" in result.output.lower()
    assert not (tmp_path / ".trd" / "trd.duckdb").exists()


def test_per_pass_connections_do_not_pile_up(tmp_path: Path, monkeypatch) -> None:
    """engine monitor opens connections every pass; each is released, not kept
    for the end of the command."""
    monkeypatch.setenv("TRD_HOME", str(tmp_path))
    connect(tmp_path / "trd.duckdb").close()
    cli._close_engine_conns()
    for _ in range(5):
        assert cli._prefetched_quotes(lambda service: []) == {}
        assert cli._prefetched_quotes(lambda service: [], read_only=True) == {}
    assert cli._engine_conns == []

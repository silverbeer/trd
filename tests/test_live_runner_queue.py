"""deploy/live-runner.sh's bookkeeping between passes (SB-1910): the ack queue,
its give-up after ACK_MAX_PASSES, the pod budget, the pass lock and how a
refused pod is told apart from an unreachable cluster.

Driven as a real bash process against a copy of deploy/ whose trd-pod.sh and
runner trd are stubs, with an empty outbox, so no broker session ever starts.
"""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

POD_STUB = """#!/bin/bash
echo "$*" >> "$STUB_POD_LOG"
[[ -n "${STUB_POD_SLEEP:-}" ]] && sleep "$STUB_POD_SLEEP"
case "$*" in
    "engine status --json") echo '{"ok": true}'; exit "${STUB_STATUS_RC:-0}" ;;
    *"outbox ack"*) echo '{"error": "Boom", "message": "no"}'; exit "${STUB_ACK_RC:-1}" ;;
esac
echo '{}'
"""

TRD_STUB = """#!/bin/bash
case "$*" in
    "engine outbox --json") echo '{"orders": [], "halted": false}' ;;
    "engine intents --json") echo '[]' ;;
    *nudge*) echo '{"waiting": [], "sent": []}' ;;
    *) echo '{}' ;;
esac
"""


@pytest.fixture
def runner(tmp_path: Path):
    deploy = tmp_path / "deploy"
    shutil.copytree(ROOT / "deploy", deploy)
    (deploy / "trd-pod.sh").write_text(POD_STUB)
    trd = tmp_path / "trd"
    trd.write_text(TRD_STUB)
    for f in (deploy / "trd-pod.sh", trd):
        f.chmod(0o755)
    home = tmp_path / "live"
    home.mkdir()
    (home / "trd.duckdb").write_bytes(b"")
    env_file = tmp_path / "live.env"
    env_file.write_text("RH_ACCOUNT_NUMBER=TEST-ACCT-1\n")
    state = tmp_path / "state"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "RH_FORCE": "1",
        "RH_ENV_FILE": str(env_file),
        "RH_STATE_DIR": str(state),
        "RH_LOG": str(tmp_path / "runner.log"),
        "RH_PY": "python3",
        "RUNNER_TRD": str(trd),
        "TRD_LIVE_HOME": str(home),
        "STUB_POD_LOG": str(tmp_path / "pod.log"),
        "KUBECTL": "/nonexistent",
    }

    class Runner:
        def __init__(self) -> None:
            self.state = state
            self.env = env
            self.log = tmp_path / "runner.log"
            self.pod_log = tmp_path / "pod.log"

        def run(self, **extra: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["bash", str(deploy / "live-runner.sh")],
                env={**self.env, **extra},
                capture_output=True,
                text=True,
                timeout=60,
            )

        def queue(self, *lines: str) -> None:
            state.mkdir(exist_ok=True)
            (state / "acks-pending.tsv").write_text("".join(f"{line}\n" for line in lines))

        def pending(self) -> list[list[str]]:
            path = state / "acks-pending.tsv"
            text = path.read_text() if path.exists() else ""
            return [line.split("\t") for line in text.splitlines() if line]

    return Runner()


def test_failed_late_ack_counts_passes_then_moves_to_dead(runner) -> None:
    runner.queue("7\t--approval-id\tAPPR-1\t1")
    runner.run()
    assert runner.pending() == [["7", "--approval-id", "APPR-1", "2"]]
    runner.run()
    assert runner.pending() == []
    dead = (runner.state / "acks-dead.tsv").read_text().split("\t")
    assert dead[:4] == ["7", "--approval-id", "APPR-1", "3"]
    log = runner.log.read_text()
    assert "gave up recording the broker's answer for intent 7" in log
    # A third pass has nothing to retry: it does not ask again.
    runner.pod_log.unlink()
    runner.run()
    assert not runner.pod_log.exists() or "outbox ack" not in runner.pod_log.read_text()


def test_late_ack_that_lands_empties_the_queue(runner) -> None:
    runner.queue("7\t--broker-order-id\tORD-1\t1", "8\t--approval-id\tAPPR-2")
    runner.run(STUB_ACK_RC="0")
    assert runner.pending() == []
    assert not (runner.state / "acks-dead.tsv").exists()


def test_pod_budget_stops_new_writes_and_keeps_the_queue(runner) -> None:
    runner.queue("7\t--approval-id\tAPPR-1\t1", "8\t--approval-id\tAPPR-2\t1")
    runner.run(RH_POD_BUDGET_SECONDS="1", STUB_POD_SLEEP="1.2")
    # The round trip spent the budget: neither ack was tried, neither counted.
    assert "outbox ack" not in runner.pod_log.read_text()
    assert runner.pending() == [
        ["7", "--approval-id", "APPR-1", "1"],
        ["8", "--approval-id", "APPR-2", "1"],
    ]
    assert "pod_budget" in runner.log.read_text()


def test_refused_pod_is_not_reported_as_an_unreachable_cluster(runner) -> None:
    runner.queue("7\t--approval-id\tAPPR-1\t1")
    done = runner.run(STUB_STATUS_RC="2")
    assert done.returncode == 1
    log = runner.log.read_text()
    assert "REFUSED" in log and "pod_refused" in log
    assert runner.pending() == [["7", "--approval-id", "APPR-1", "1"]]


def test_unreachable_cluster_says_so(runner) -> None:
    runner.queue("7\t--approval-id\tAPPR-1\t1")
    runner.run(STUB_STATUS_RC="3")
    log = runner.log.read_text()
    assert "cluster is unreachable" in log and "cluster_down" in log


def test_lock_held_by_a_live_pid_is_respected_however_old(runner) -> None:
    lock = runner.state / "live-runner.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")
    old = time.time() - 30 * 60
    os.utime(lock, (old, old))
    runner.queue("7\t--approval-id\tAPPR-1\t1")
    runner.run()
    assert not runner.pod_log.exists()
    assert lock.exists()


def test_lock_of_a_dead_pid_is_taken_over(runner) -> None:
    lock = runner.state / "live-runner.lock"
    lock.mkdir(parents=True)
    dead = subprocess.Popen(["true"])
    dead.wait()
    (lock / "pid").write_text(f"{dead.pid}\n")
    runner.run()
    assert "stale lock removed (pid" in runner.log.read_text()
    assert not lock.exists()

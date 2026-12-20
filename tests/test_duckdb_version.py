"""One DuckDB build writes a home (SB-1773).

Mixed 1.5 and 2.0 writers corrupted a live home, so the version is pinned
exactly, each home records the build that writes it, and any other build is
refused before it opens the file.
"""

import json
import tomllib
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from trd.cli.app import app
from trd.config import get_settings
from trd.db.connection import (
    DUCKDB_VERSION_STAMP,
    K3S_OWNED_MARKER,
    connect,
    connect_read_only,
    duckdb_written_by,
)
from trd.errors import DuckDBVersionError

from .conftest import FakeProvider
from .test_engine_close import _cli_live_home

runner = CliRunner()
REPO = Path(__file__).resolve().parents[1]
OTHER = "9.9.9"


def _stamp(db: Path, version: str) -> None:
    (db.parent / DUCKDB_VERSION_STAMP).write_text(version + "\n")


def test_the_pin_is_exact_and_matches_the_lock_and_this_install() -> None:
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    pins = [d for d in project["dependencies"] if d.startswith("duckdb")]
    locked = [
        p["version"]
        for p in tomllib.loads((REPO / "uv.lock").read_text())["package"]
        if p["name"] == "duckdb"
    ]
    assert pins == [f"duckdb=={duckdb.__version__}"]
    assert locked == [duckdb.__version__]


def test_the_first_writer_stamps_the_home_and_the_same_build_reopens_it(tmp_path: Path) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    assert duckdb_written_by(db) == duckdb.__version__
    connect(db).close()
    assert sorted(p.name for p in tmp_path.iterdir()) == [DUCKDB_VERSION_STAMP, "trd.duckdb"]


@pytest.mark.parametrize("stamp", [None, ""])
def test_a_home_with_no_usable_stamp_is_adopted(tmp_path: Path, stamp: str | None) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    if stamp is None:
        (tmp_path / DUCKDB_VERSION_STAMP).unlink()
    else:
        _stamp(db, stamp)
    connect(db).close()
    assert duckdb_written_by(db) == duckdb.__version__


@pytest.mark.parametrize("in_pod", [False, True])
def test_another_build_is_refused_before_the_file_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_pod: bool
) -> None:
    if in_pod:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    _stamp(db, OTHER)
    before = db.read_bytes()

    def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("opened the database")

    monkeypatch.setattr(duckdb, "connect", never)
    with pytest.raises(DuckDBVersionError) as raised:
        connect(db)
    assert OTHER in str(raised.value)
    assert duckdb.__version__ in str(raised.value)
    assert db.read_bytes() == before
    assert duckdb_written_by(db) == OTHER


def test_the_host_write_override_does_not_lift_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setenv("TRD_ALLOW_HOST_WRITE", "1")
    db = tmp_path / "trd.duckdb"
    (tmp_path / K3S_OWNED_MARKER).write_text("trd/trd-live-scan\n")
    _stamp(db, OTHER)
    with pytest.raises(DuckDBVersionError):
        connect(db)
    assert sorted(p.name for p in tmp_path.iterdir()) == [DUCKDB_VERSION_STAMP, K3S_OWNED_MARKER]


def test_reading_another_builds_home_warns_on_stderr_and_works(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "trd.duckdb"
    connect(db).close()
    connect_read_only(db).close()
    assert capsys.readouterr().err == ""
    _stamp(db, OTHER)
    conn = connect_read_only(db)
    assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone() != (0,)
    conn.close()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"written by DuckDB {OTHER}" in captured.err


def test_restore_force_refuses_before_deleting_the_database(
    cli_env: FakeProvider, tmp_path: Path
) -> None:
    assert runner.invoke(app, ["init"]).exit_code == 0
    backup = tmp_path / "backup.json"
    assert runner.invoke(app, ["backup", str(backup)]).exit_code == 0
    db = get_settings().db_path
    _stamp(db, OTHER)
    before = db.read_bytes()
    result = runner.invoke(app, ["restore", str(backup), "--force"])
    assert isinstance(result.exception, DuckDBVersionError)
    assert db.read_bytes() == before


def test_engine_status_reports_both_versions(
    cli_env: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_live_home(cli_env, monkeypatch, "AAA")
    doc = json.loads(runner.invoke(app, ["engine", "status", "--json"]).stdout)
    assert doc["duckdb_version"] == duckdb.__version__
    assert doc["duckdb_written_by"] == duckdb.__version__

    _stamp(get_settings().db_path, OTHER)
    result = runner.invoke(app, ["engine", "status", "--json"])
    assert json.loads(result.stdout)["duckdb_written_by"] == OTHER
    human = runner.invoke(app, ["engine", "status"])
    assert human.exit_code == 0
    assert f"written by duckdb {OTHER}" in human.output

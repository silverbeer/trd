import atexit
import contextlib
import json
import os
import signal
import socket
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from trd.errors import (
    DatabaseBusyError,
    DuckDBVersionError,
    HostWriteInProgressError,
    HostWriteRefusedError,
    SchemaBehindError,
    TrdError,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

# A held lock is nearly always someone else's short write, not a stuck process:
# the engine CronJob scans every five minutes and holds the database only while
# it writes. Waiting briefly turns "the tool errored" into "the tool paused",
# which is the difference between the CLI being usable during market hours and
# not. Bounded, because a genuinely stuck writer should still surface.
_BACKOFF_SECONDS = (0.25, 0.5, 1.0, 2.0, 4.0)


# TRD_DB_WAIT_SECONDS: keep waiting for the writer lock this long after the
# backoff above runs out, polling every _WAIT_POLL_SECONDS (SB-1507). Unset for
# a scan or a terminal command, where seconds are the right patience. Set on the
# post-market report jobs: the close sync holds the writer for minutes (16:16 to
# 16:21 on 2026-11-02, while the 16:20 live report gave up after ~8s), and a
# report that waits is the day's report, where one that fails is no report.
_WAIT_POLL_SECONDS = 10.0


def _backoff() -> tuple[float, ...]:
    """The pause before each retry. TRD_DB_BACKOFF overrides it for tests, which
    must not actually sleep; TRD_DB_WAIT_SECONDS appends a longer wait."""
    raw = os.environ.get("TRD_DB_BACKOFF")
    waits = (
        _BACKOFF_SECONDS
        if raw is None
        else tuple(float(part) for part in raw.split(",") if part.strip())
    )
    try:
        extra = float(os.environ.get("TRD_DB_WAIT_SECONDS") or 0)
    except ValueError:
        extra = 0.0
    if extra <= 0:
        return waits
    poll = min(_WAIT_POLL_SECONDS, extra)
    return waits + (poll,) * max(1, round(extra / poll))


# Written by scripts/deploy-k3s.sh into every engine home it deploys (SB-1910).
K3S_OWNED_MARKER = ".k3s-owned"
# Written while a host command writes a k3s-owned home under TRD_ALLOW_HOST_WRITE;
# a pod refuses to write while it is there. JSON {pid, host, started_at}. Removed
# when the invocation ends, on SIGTERM/SIGINT and at exit — and a SIGKILL can still
# strand it, so a pod treats one older than HOST_WRITE_MARKER_MAX_AGE as stale:
# a stuck marker must never stop every scan for good.
HOST_WRITE_MARKER = ".host-write-in-progress"
HOST_WRITE_MARKER_MAX_AGE = timedelta(hours=2)
_host_writes: set[Path] = set()
_handlers_installed = False


def release_host_writes() -> None:
    """Remove every .host-write-in-progress this process wrote. Idempotent."""
    for home in _host_writes:
        (home / HOST_WRITE_MARKER).unlink(missing_ok=True)
    _host_writes.clear()


_remove_host_write_markers = release_host_writes  # what atexit runs


def _on_sigterm(signum: int, _frame: object) -> None:
    # Unwind like Ctrl-C does (finally blocks close the connection), then
    # atexit removes the marker — after the write, never during it.
    raise SystemExit(128 + signum)


def _install_release_hooks() -> None:
    global _handlers_installed
    if _handlers_installed:
        return
    _handlers_installed = True
    atexit.register(release_host_writes)
    # SIGINT already unwinds (KeyboardInterrupt) to atexit; SIGTERM's default
    # kills without it, so it is made to unwind the same way. Only the main
    # thread may set a handler, and a custom one already there is left alone.
    with contextlib.suppress(ValueError):
        if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
            signal.signal(signal.SIGTERM, _on_sigterm)


def _marker_age(marker: Path) -> timedelta:
    """How long ago the marker's writer started: its started_at, else its mtime."""
    now = datetime.now(UTC)
    try:
        started = datetime.fromisoformat(json.loads(marker.read_text())["started_at"])
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
    except (OSError, ValueError, KeyError, TypeError):
        try:
            started = datetime.fromtimestamp(marker.stat().st_mtime, UTC)
        except OSError:
            return timedelta(0)
    return now - started


def refuse_host_writer(db_path: Path) -> None:
    """Refuse a read-write open of a k3s-owned home from outside the cluster.

    The homes are hostPath shares from the Mac into the cluster VM, and DuckDB's
    file lock does not cross that share: a writer on the Mac and one in a pod
    both get the lock, and rows are silently lost or the file corrupts. Pod to
    pod the lock works, so inside the cluster (KUBERNETES_SERVICE_HOST is set in
    every pod) a write goes ahead — unless the Mac is writing the home under the
    override right now. Read-only opens never come here.

    Called by `connect`, and first by any command that deletes or creates files
    in the home before it connects (`restore --force`).
    """
    home = db_path.parent
    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        marker = home / HOST_WRITE_MARKER
        if marker.exists():
            if _marker_age(marker) < HOST_WRITE_MARKER_MAX_AGE:
                raise HostWriteInProgressError(str(home))
            print(
                f"WARNING: {marker} is older than {HOST_WRITE_MARKER_MAX_AGE} — treated as "
                "stale (a host write killed before it could remove it) and IGNORED. "
                "Remove it once you have checked nothing on the Mac is writing.",
                file=sys.stderr,
            )
        return
    if not (home / K3S_OWNED_MARKER).exists():
        return
    if os.environ.get("TRD_ALLOW_HOST_WRITE") != "1":
        raise HostWriteRefusedError(str(home))
    if home not in _host_writes:
        _install_release_hooks()
        (home / HOST_WRITE_MARKER).write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "host": socket.gethostname(),
                    "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
            + "\n"
        )
        _host_writes.add(home)


# The DuckDB build that writes this home, one line (SB-1773). A file beside the
# database, not a table in it: the check has to happen before DuckDB opens the
# file, because opening is already enough for a newer build to change it.
DUCKDB_VERSION_STAMP = ".duckdb-version"


def duckdb_written_by(db_path: Path) -> str | None:
    """The DuckDB build stamped on this home, or None when it has no stamp."""
    try:
        return (db_path.parent / DUCKDB_VERSION_STAMP).read_text().strip() or None
    except FileNotFoundError:
        return None


def refuse_other_duckdb(db_path: Path) -> None:
    """Refuse to write a home another DuckDB build writes. An unstamped home
    passes: the first writer stamps it.

    Called by `connect`, and first by any command that deletes files in the
    home before it connects (`restore --force`)."""
    written_by = duckdb_written_by(db_path)
    if written_by is not None and written_by != duckdb.__version__:
        raise DuckDBVersionError(str(db_path.parent), written_by, duckdb.__version__)


def _stamp_duckdb(db_path: Path) -> None:
    """Record this build as the home's writer. Called holding the writer lock.
    Renamed into place, so no reader ever sees half a version."""
    if duckdb_written_by(db_path) is not None:
        return
    stamp = db_path.parent / DUCKDB_VERSION_STAMP
    tmp = stamp.with_name(f"{stamp.name}.{os.getpid()}.tmp")
    tmp.write_text(duckdb.__version__ + "\n")
    tmp.replace(stamp)


def connect(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open (creating if needed) the database and bring schema up to date.

    Retries while another process holds the single-writer lock. See _BACKOFF_SECONDS.
    Refuses a k3s-owned home from outside the cluster (refuse_host_writer) and a
    home another DuckDB build writes (refuse_other_duckdb).
    """
    refuse_other_duckdb(db_path)
    refuse_host_writer(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    waits = _backoff()
    for attempt in range(len(waits) + 1):
        try:
            conn = duckdb.connect(str(db_path))
        except duckdb.IOException as exc:
            # Single-writer lock held by another trd process (the engine CronJob,
            # or a DB on a synced drive). Surface a clean message, not a traceback.
            if "lock" not in str(exc).lower():
                raise
            if attempt == len(waits):
                raise DatabaseBusyError() from exc
            time.sleep(waits[attempt])
            continue
        _stamp_duckdb(db_path)
        apply_migrations(conn)
        return conn
    raise AssertionError("unreachable")  # pragma: no cover


def connect_read_only(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open an existing database without the ability to write to it.

    For read paths that must be provably read-only — the decision review reaches
    into both engines' databases, and "it only reads" should be enforced by the
    connection rather than promised by the code above it.

    No migrations, because it could not run them: a database behind this build
    is refused here with SchemaBehindError, before any query can trip over a
    column it lacks (SB-1453). Same lock retry as `connect`, since a scan
    holding the writer lock keeps readers out too.

    A home another DuckDB build writes is only warned about: reading cannot
    corrupt it, and refusing would blind the tools used to look into it.
    """
    if not db_path.exists():
        # DuckDB cannot create a file read-only; its own error is a raw IOException.
        raise TrdError(f"No database at {db_path}. Run 'trd init' first.")
    written_by = duckdb_written_by(db_path)
    if written_by is not None and written_by != duckdb.__version__:
        print(
            f"WARNING: {db_path.parent} is written by DuckDB {written_by}; this trd runs "
            f"{duckdb.__version__}. Reading anyway; a write would be refused.",
            file=sys.stderr,
        )
    waits = _backoff()
    for attempt in range(len(waits) + 1):
        try:
            conn = duckdb.connect(str(db_path), read_only=True)
        except duckdb.IOException as exc:
            if "lock" not in str(exc).lower():
                raise
            if attempt == len(waits):
                raise DatabaseBusyError() from exc
            time.sleep(waits[attempt])
            continue
        pending = pending_migrations(conn)
        if pending:
            conn.close()
            raise SchemaBehindError(str(db_path), pending)
        return conn
    raise AssertionError("unreachable")  # pragma: no cover


def pending_migrations(conn: duckdb.DuckDBPyConnection) -> list[str]:
    """This build's migration files the database has not applied, oldest first.
    Reads only, so it works on a read-only connection. A migration the database
    has and this build lacks (a newer build wrote it) is not pending."""
    known = conn.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'schema_migrations'"
    ).fetchone()
    applied = (
        {row[0] for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()}
        if known and known[0]
        else set()
    )
    return [f.name for f in sorted(MIGRATIONS_DIR.glob("*.sql")) if f.name not in applied]


def apply_migrations(conn: duckdb.DuckDBPyConnection) -> list[str]:
    """Apply numbered .sql migrations not yet recorded. Returns filenames applied."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            filename TEXT PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT current_timestamp
        )
        """
    )
    applied = {row[0] for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()}
    ran: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if sql_file.name in applied:
            continue
        conn.execute(sql_file.read_text())
        conn.execute("INSERT INTO schema_migrations (filename) VALUES (?)", [sql_file.name])
        ran.append(sql_file.name)
    return ran

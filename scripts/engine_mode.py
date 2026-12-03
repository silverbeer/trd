"""Print what an engine home's database holds: none, paper or live (SB-1910).

    python scripts/engine_mode.py ~/.trd-live/trd.duckdb

For scripts/deploy-k3s.sh, which must decide "seed it", "deploy it" or "refuse"
without writing a home the cluster may own. A plain read-only DuckDB query:
no trd import, so it answers whatever migrations the database is behind, and
never migrates it from this Mac. `trd engine status` cannot do either — on a
database behind this build it can only refuse.

Prints one word and exits 0: none (no file or no engine configured), paper,
live; busy when a writer holds the lock; error otherwise.
"""

import sys
from pathlib import Path

import duckdb


def engine_mode(db: Path) -> str:
    if not db.is_file():
        return "none"
    try:
        conn = duckdb.connect(str(db), read_only=True)
    except duckdb.IOException as exc:
        return "busy" if "lock" in str(exc).lower() else "error"
    try:
        tables = conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'engine_config'"
        ).fetchone()
        if not tables or not tables[0]:
            return "none"
        columns = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'engine_config'"
            ).fetchall()
        }
        # Same row EngineConfigRepo.get() reads: the newest config wins.
        if "mode" not in columns:  # before migration 027 every engine was paper
            row = conn.execute("SELECT 'paper' FROM engine_config LIMIT 1").fetchone()
        else:
            row = conn.execute(
                "SELECT coalesce(mode, 'paper') FROM engine_config ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return str(row[0]) if row else "none"
    except duckdb.Error:
        return "error"
    finally:
        conn.close()


if __name__ == "__main__":
    print(engine_mode(Path(sys.argv[1]).expanduser()))

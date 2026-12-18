"""Portable backup of the user-owned facts — the irreplaceable data that can't be
re-fetched from a provider: accounts, transactions, DCA plans, watchlists, the
followed-indicator list, exit triggers, engine state, and the point-in-time earnings
archive (plus the instruments they reference). Prices, quotes and earnings *dates* are
deliberately excluded — they rebuild with `trd sync`.

The earnings archive is the exception that proves the rule. It comes from a provider,
but no provider can hand it back: yfinance reports only today's estimates, so a restore
followed by a sync would refill the dates and lose every value that was ever
point-in-time. Excluding it would make a documented workflow destroy data permanently.

Engine state travels with the transactions that produced it. A restore that brought
back the engine's buy/sell rows without `engine_position` would leave holdings the
engine no longer knows it owns — stops and targets silently gone.

This is the durable cross-machine sync path: export on one Mac, restore on another,
then sync. Text/JSON (mergeable, no single-file-binary corruption risk), with IDs
remapped on restore so it loads cleanly into a fresh database."""

import json
from datetime import date, datetime
from decimal import Decimal

import duckdb
from pydantic import BaseModel

from trd.errors import TrdError
from trd.models import EngineMode, SizingMode
from trd.repos.engine import DEFAULT_EARNINGS_BLACKOUT_DAYS

BACKUP_VERSION = 19
# v1 predates exit triggers and the engine; v2 keyed engine signals by bar date and
# dropped the engine config fields added after it; v3 predates the point-in-time
# earnings archive; v4 predates recorded income; v5 predates live-engine order
# intents; v6 predates the live engine's kill switch and hard caps. Every older
# version still reads —
# the missing sections are treated as empty, which is correct: they did not exist
# to be exported.
#
# The bump matters in the other direction. A v4 reader handed a v5 file would
# ignore the income section and restore silently, losing every dividend rather
# than refusing — the same failure as old code writing a new schema. Raising the
# number makes that a stated error instead. v6 is the same rule for order intents:
# an open one holds a slot and cash, and a restore that dropped it would let the
# next scan place the same order twice. v7 for the guard: a restore that dropped a
# thrown kill switch would hand back a live engine that trades again. v8 for
# deposits and allocation plans: a restore that dropped a deposit would hand back
# an account with negative cash and a return measured from the wrong day. v9: a
# target's pace (SB-1388) — old code would restore a paced moonshot as an ordinary
# fund the tranches try to fill. v10: the plan's stated cash yield (SB-1417) — old
# code would restore the plan with its cash reported as idle. v11: the broker
# import ledger (SB-1418) — a restore that dropped it would let the next import of
# the same export write every row a second time. v12: the engine's settlement
# bridge (SB-1445) — old code would restore a live engine that waits out T+1 on
# every refill its owner set spare cash aside to cover. v13: human slots (SB-1742)
# — old code would restore human positions as engine trades with no sleeve, their
# cash spent from the engine's ledger and their let-run flags gone. v15: a paced
# target's offset (SB-2166) — old code would restore a re-paced target as pacing
# its whole earmark again, its earlier buys read as months ahead. v16: the human
# sleeve's percent exits (SB-2189) — old code would restore it on the ATR plan, and
# the next pick would hold for days where its owner asked for a quick exit. v17:
# the human sleeve's hot-day target (SB-2193) — old code would restore it at the
# default, quietly undoing an owner's override. v18: per-position hot-day targets
# (SB-2194) — old code would drop them and a name set to run further would sell
# at the sleeve's level. v19: each position's closed_quantity and booked_pnl
# (SB-2197) — old code restored every closed trade as booked $0, so scorecards
# counted wins and losses as scratches. Older backups derive them on restore.
SUPPORTED_VERSIONS = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19)


class BackupStats(BaseModel):
    instruments: int
    accounts: int
    transactions: int
    plans: int
    watchlists: int
    indicators: int
    exit_triggers: int = 0
    income: int = 0
    earnings_results: int = 0
    engine_positions: int = 0
    engine_signals: int = 0
    order_intents: int = 0
    cash_flows: int = 0
    alloc_plans: int = 0
    import_rows: int = 0


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dec(value: str | None) -> Decimal | None:
    return Decimal(value) if value is not None else None


def _stamp_or_none(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _as_stamp(value: str) -> datetime:
    """A bar instant from either backup shape.

    v2 wrote a bare date, because a signal's bar was always a whole day. Midnight
    is that same instant, and is exactly what migration 015 converted the stored
    daily rows to — so an old backup restores onto the new key unchanged.
    """
    parsed = datetime.fromisoformat(value)
    return parsed


def _signal_stamp(signal: dict) -> datetime:
    value = signal.get("bar_ts") or signal["bar_date"]
    return _as_stamp(value)


def export_data(conn: duckdb.DuckDBPyConnection) -> dict:
    """Snapshot every user-owned table into a plain dict (JSON-ready)."""

    def rows(sql: str) -> list[tuple]:
        return conn.execute(sql).fetchall()

    instruments = [
        {
            "symbol": r[0],
            "name": r[1],
            "type": r[2],
            "exchange": r[3],
            "sector": r[4],
            "currency": r[5],
            "industry": r[6],
            "country": r[7],
            "summary": r[8],
        }
        for r in rows(
            "SELECT symbol, name, type, exchange, sector, currency, industry, country, summary "
            "FROM instrument"
        )
    ]
    accounts = [
        {"name": r[0], "type": r[1], "currency": r[2]}
        for r in rows("SELECT name, type, currency FROM account_named")
    ]
    transactions = [
        {
            "account": r[0],
            "symbol": r[1],
            "side": r[2],
            "quantity": str(r[3]),
            "price": str(r[4]),
            "fees": str(r[5]),
            "executed_at": r[6].isoformat(),
            "note": r[7],
            # a txn's plan (if any) is the plan on its own account — restore re-links by account
            "has_plan": r[8] is not None,
        }
        for r in rows(
            """
            SELECT a.name, i.symbol, t.side, t.quantity, t.price, t.fees,
                   t.executed_at, t.note, t.plan_id
            FROM txn t JOIN account_named a ON a.id=t.account_id
            JOIN instrument i ON i.id=t.instrument_id
            ORDER BY t.executed_at, t.id
            """
        )
    ]
    plans = []
    for r in rows(
        """
        SELECT a.name, p.id, p.monthly_amount, p.strategy, p.strategy_ticker,
               p.note, p.day_of_month, p.active
        FROM contribution_plan p JOIN account_named a ON a.id=p.account_id
        """
    ):
        allocations = [
            {"symbol": s, "weight": str(w)}
            for s, w in rows(f"SELECT symbol, weight FROM plan_allocation WHERE plan_id={r[1]}")
        ]
        plans.append(
            {
                "account": r[0],
                "monthly_amount": str(r[2]),
                "strategy": r[3],
                "strategy_ticker": r[4],
                "note": r[5],
                "day_of_month": r[6],
                "active": r[7],
                "allocations": allocations,
            }
        )
    watchlists = []
    for wid, name in rows("SELECT id, name FROM watchlist"):
        symbols = [
            s
            for (s,) in rows(
                f"""SELECT i.symbol FROM watchlist_item wi
                    JOIN instrument i ON i.id=wi.instrument_id
                    WHERE wi.watchlist_id={wid}"""
            )
        ]
        watchlists.append({"name": name, "symbols": symbols})
    indicators = [
        {
            "key": r[0],
            "params": json.loads(r[1]) if isinstance(r[1], str) else r[1],
            "enabled": r[2],
            "display_order": r[3],
            "note": r[4],
        }
        for r in rows("SELECT key, params, enabled, display_order, note FROM indicator_config")
    ]
    # User-owned and unrecoverable, like the transactions beside it: a provider
    # can tell you a symbol's dividend history, never which of those payments
    # landed in your account.
    income = [
        {
            "account": r[0],
            "symbol": r[1],
            "kind": r[2],
            "amount": str(r[3]),
            "received_at": r[4].isoformat(),
            "note": r[5],
        }
        for r in rows(
            """
            SELECT a.name, i.symbol, n.kind, n.amount, n.received_at, n.note
            FROM income n
            JOIN account_named a ON a.id = n.account_id
            LEFT JOIN instrument i ON i.id = n.instrument_id
            ORDER BY n.received_at, n.id
            """
        )
    ]
    exit_triggers = [
        {
            "account": r[0],
            "symbol": r[1],
            "stop_price": str(r[2]) if r[2] is not None else None,
            "target_price": str(r[3]) if r[3] is not None else None,
            "note": r[4],
        }
        for r in rows(
            """
            SELECT a.name, i.symbol, e.stop_price, e.target_price, e.note
            FROM exit_trigger e
            JOIN account_named a ON a.id=e.account_id
            JOIN instrument i ON i.id=e.instrument_id
            """
        )
    ]

    engine_config = None
    for r in rows(
        """
        SELECT a.name, c.watchlist, c.position_size, c.max_positions, c.strategies, c.exit_params,
               c.earnings_blackout_days, c.sizing_mode, c.timeframe, c.max_entries_per_day,
               c.capital, c.mode, c.bridge
        FROM engine_config c JOIN account_named a ON a.id=c.account_id
        ORDER BY c.id DESC LIMIT 1
        """
    ):
        # Every field, not just the original six. A restore that silently drops
        # sizing_mode or timeframe hands back an engine that looks like the one
        # backed up and trades like a different one.
        engine_config = {
            "account": r[0],
            "watchlist": r[1],
            "position_size": str(r[2]),
            "max_positions": r[3],
            "strategies": json.loads(r[4]) if isinstance(r[4], str) else r[4],
            "exit_params": json.loads(r[5]) if isinstance(r[5], str) else r[5],
            "earnings_blackout_days": r[6],
            "sizing_mode": r[7],
            "timeframe": r[8],
            "max_entries_per_day": r[9],
            # A string, like position_size: money stays Decimal across the JSON.
            # None is the cash ledger switched off, and must restore as off.
            "capital": str(r[10]) if r[10] is not None else None,
            # NULL is a pre-027 engine, which is paper by definition.
            "mode": r[11] or EngineMode.PAPER.value,
            # None is no bridge; a string so the money stays Decimal.
            "bridge": str(r[12]) if r[12] is not None else None,
        }

    # Signals are keyed by (symbol, strategy, bar_ts) — the same natural key the
    # scanner dedupes on — so positions can re-link to them without carrying IDs.
    engine_signals = [
        {
            "symbol": r[0],
            "strategy": r[1],
            "bar_ts": _iso(r[2]),
            "fired_at": _iso(r[3]),
            "price": str(r[4]),
            "score": r[5],
            "reason": r[6],
            "acted": r[7],
        }
        for r in rows(
            """
            SELECT i.symbol, s.strategy, s.bar_ts, s.fired_at, s.price, s.score, s.reason, s.acted
            FROM engine_signal s JOIN instrument i ON i.id=s.instrument_id
            ORDER BY s.fired_at, s.id
            """
        )
    ]
    engine_positions = [
        {
            "account": r[0],
            "symbol": r[1],
            "strategy": r[2],
            "opened_at": _iso(r[3]),
            "entry_price": str(r[4]),
            "quantity": str(r[5]),
            "stop_price": str(r[6]),
            "target_price": str(r[7]),
            "atr_at_entry": str(r[8]),
            "trail_high": str(r[9]),
            "bars_held": r[10],
            "last_bar_date": _iso(r[11]),
            "status": r[12],
            "closed_at": _iso(r[13]),
            "exit_price": str(r[14]) if r[14] is not None else None,
            "exit_reason": r[15],
            "exit_rule": r[16],
            "signal_bar_ts": _iso(r[17]),
            "let_run": r[18] is not None,
            "hot_target_pct": str(r[19]) if r[19] is not None else None,
            "closed_quantity": str(r[20]) if r[20] is not None else None,
            "booked_pnl": str(r[21]) if r[21] is not None else None,
        }
        for r in rows(
            """
            SELECT a.name, i.symbol, p.strategy, p.opened_at, p.entry_price, p.quantity,
                   p.stop_price, p.target_price, p.atr_at_entry, p.trail_high, p.bars_held,
                   p.last_bar_date, p.status, p.closed_at, p.exit_price, p.exit_reason,
                   p.exit_rule, s.bar_ts, lr.set_at, ht.hot_target_pct,
                   p.closed_quantity, p.booked_pnl
            FROM engine_position p
            JOIN account_named a ON a.id=p.account_id
            JOIN instrument i ON i.id=p.instrument_id
            LEFT JOIN engine_signal s ON s.id=p.signal_id
            LEFT JOIN engine_position_let_run lr ON lr.position_id=p.id
            LEFT JOIN engine_position_hot_target ht ON ht.position_id=p.id
            ORDER BY p.opened_at, p.id
            """
        )
    ]

    # The one provider-sourced table that belongs in a backup. Prices, quotes and
    # earnings *dates* are excluded because `trd sync` rebuilds them — this cannot
    # be rebuilt by anything. yfinance reports only today's values, so a restore
    # followed by a sync would refill the dates and silently lose every estimate
    # that was ever point-in-time. Losing it is permanent, which makes it
    # irreplaceable in exactly the sense this file is named for.
    # Keyed to their signal and position by the same natural keys the positions
    # use, since ids are remapped on restore. ref_id travels unchanged: it is the
    # broker's idempotency key, and a new one would let a retry become two orders.
    order_intents = [
        {
            "account": r[0],
            "symbol": r[1],
            "side": r[2],
            "quantity": str(r[3]),
            "ref_price": str(r[4]),
            "notional": str(r[5]),
            "reason": r[6],
            "rule": r[7],
            "strategy": r[8],
            "stop_price": str(r[9]) if r[9] is not None else None,
            "target_price": str(r[10]) if r[10] is not None else None,
            "atr_at_entry": str(r[11]) if r[11] is not None else None,
            "ref_id": r[12],
            "status": r[13],
            "approval_id": r[14],
            "broker_order_id": r[15],
            "created_at": _iso(r[16]),
            "submitted_at": _iso(r[17]),
            "resolved_at": _iso(r[18]),
            "error": r[19],
            "filled_quantity": str(r[20]) if r[20] is not None else None,
            "fill_price": str(r[21]) if r[21] is not None else None,
            "fees": str(r[22]) if r[22] is not None else None,
            "signal_strategy": r[23],
            "signal_bar_ts": _iso(r[24]),
            "position_opened_at": _iso(r[25]),
            # v14 (SB-1964): an order queued for the open or an after-hours limit.
            "not_before": _iso(r[26]),
            "expires_at": _iso(r[27]),
            "order_type": r[28],
            "limit_price": str(r[29]) if r[29] is not None else None,
            "market_hours": r[30],
        }
        for r in rows(
            """
            SELECT a.name, i.symbol, o.side, o.quantity, o.ref_price, o.notional, o.reason,
                   o.rule, o.strategy, o.stop_price, o.target_price, o.atr_at_entry, o.ref_id,
                   o.status, o.approval_id, o.broker_order_id, o.created_at, o.submitted_at,
                   o.resolved_at, o.error, o.filled_quantity, o.fill_price, o.fees,
                   s.strategy, s.bar_ts, p.opened_at, o.not_before, o.expires_at,
                   o.order_type, o.limit_price, o.market_hours
            FROM order_intent o
            JOIN account_named a ON a.id = o.account_id
            JOIN instrument i ON i.id = o.instrument_id
            LEFT JOIN engine_signal s ON s.id = o.signal_id
            LEFT JOIN engine_position p ON p.id = o.position_id
            ORDER BY o.created_at, o.id
            """
        )
    ]

    # The kill switch and hard caps, per account (migration 028). Only stored rows:
    # a live engine with none is read with its config's defaults, and restores so.
    engine_guards = [
        {
            "account": r[0],
            "halted": bool(r[1]),
            "halt_reason": r[2],
            "halted_at": _iso(r[3]),
            "halted_by": r[4],
            "max_order": str(r[5]) if r[5] is not None else None,
            "max_daily": str(r[6]) if r[6] is not None else None,
            "max_positions": r[7],
            "max_loss": str(r[8]) if r[8] is not None else None,
        }
        for r in rows(
            """
            SELECT a.name, g.halted, g.halt_reason, g.halted_at, g.halted_by, g.max_order,
                   g.max_daily, g.max_positions, g.max_loss
            FROM engine_guard g JOIN account_named a ON a.id = g.account_id
            ORDER BY a.name
            """
        )
    ]

    # Human slots (migration 037), per account.
    engine_humans = [
        {
            "account": r[0],
            "slots": r[1],
            "capital": str(r[2]),
            "bridge": str(r[3]) if r[3] is not None else None,
            "max_loss": str(r[4]) if r[4] is not None else None,
            "halted": bool(r[5]),
            "halt_reason": r[6],
            "halted_at": _iso(r[7]),
            "stop_pct": str(r[8]) if r[8] is not None else None,
            "target_pct": str(r[9]) if r[9] is not None else None,
            "hot_target_pct": str(r[10]) if r[10] is not None else None,
        }
        for r in rows(
            """
            SELECT a.name, h.slots, h.capital, h.bridge, h.max_loss, h.halted,
                   h.halt_reason, h.halted_at, h.stop_pct, h.target_pct, h.hot_target_pct
            FROM engine_human h JOIN account_named a ON a.id = h.account_id
            ORDER BY a.name
            """
        )
    ]

    earnings_results = [
        {
            "symbol": r[0],
            "released_on": _iso(r[1]),
            "release_timing": r[2],
            "source": r[3],
            "source_observed_at": _iso(r[4]),
            "eps_actual": str(r[5]) if r[5] is not None else None,
            "eps_estimate_pre_release": str(r[6]) if r[6] is not None else None,
            "revenue_actual": str(r[7]) if r[7] is not None else None,
            "revenue_estimate_pre_release": str(r[8]) if r[8] is not None else None,
            "guidance_direction": r[9],
            "next_quarter_revision_pct": r[10],
            "next_year_revision_pct": r[11],
            "earnings_day_return_pct": r[12],
            "earnings_day_relative_strength_pct": r[13],
            "quality_status": r[14],
        }
        for r in rows(
            """
            SELECT i.symbol, e.released_on, e.release_timing, e.source, e.source_observed_at,
                   e.eps_actual, e.eps_estimate_pre_release, e.revenue_actual,
                   e.revenue_estimate_pre_release, e.guidance_direction,
                   e.next_quarter_revision_pct, e.next_year_revision_pct,
                   e.earnings_day_return_pct, e.earnings_day_relative_strength_pct,
                   e.quality_status
            FROM earnings_result e
            JOIN instrument i ON i.id = e.instrument_id
            ORDER BY e.released_on, i.symbol
            """
        )
    ]

    # Deposits and withdrawals (migration 029): user-owned, and no provider knows
    # when money arrived in an account.
    cash_flows = [
        {
            "account": r[0],
            "kind": r[1],
            "amount": str(r[2]),
            "occurred_at": r[3].isoformat(),
            "note": r[4],
        }
        for r in rows(
            """
            SELECT a.name, c.kind, c.amount, c.occurred_at, c.note
            FROM cash_flow c JOIN account_named a ON a.id = c.account_id
            ORDER BY c.occurred_at, c.id
            """
        )
    ]
    alloc_plans = []
    for r in rows(
        """
        SELECT a.name, p.id, p.name, p.account_kind, p.brokerage, p.capital,
               p.drift_threshold, p.created_at, p.note
        FROM alloc_plan p JOIN account_named a ON a.id = p.account_id
        """
    ):
        alloc_plans.append(
            {
                "account": r[0],
                "name": r[2],
                "account_kind": r[3],
                "brokerage": r[4],
                "capital": str(r[5]),
                "drift_threshold": str(r[6]),
                "created_at": r[7].isoformat(),
                "note": r[8],
                "targets": [
                    {
                        "symbol": t[0],
                        "weight": str(t[1]),
                        "label": t[2],
                        "pace_months": t[3],
                        "pace_start": t[4].isoformat() if t[4] else None,
                        "pace_offset": str(t[5]) if t[5] is not None else None,
                    }
                    for t in rows(
                        "SELECT symbol, weight, label, pace_months, pace_start, pace_offset "
                        f"FROM alloc_target WHERE plan_id={r[1]}"
                    )
                ],
                "milestones": [
                    {
                        "seq": m[0],
                        "due_date": m[1].isoformat(),
                        "amount": str(m[2]),
                        "status": m[3],
                        "note": m[4],
                    }
                    for m in rows(
                        "SELECT seq, due_date, amount, status, note FROM alloc_milestone "
                        f"WHERE plan_id={r[1]} ORDER BY seq"
                    )
                ],
                "events": [
                    {"at": e[0].isoformat(), "what": e[1]}
                    for e in rows(
                        "SELECT logged_at, what FROM alloc_event "
                        f"WHERE plan_id={r[1]} ORDER BY logged_at, id"
                    )
                ],
                "cash_yield": next(
                    (
                        {"fund": y[0], "yield_pct": str(y[1]), "as_of": y[2].isoformat()}
                        for y in rows(
                            "SELECT fund, yield_pct, as_of FROM alloc_cash_yield "
                            f"WHERE plan_id={r[1]}"
                        )
                    ),
                    None,
                ),
            }
        )

    # v11: which broker-export rows are already in (SB-1418), and the accounts
    # an export feeds.
    import_rows = [
        {"account": r[0], "source": r[1], "row_key": r[2], "imported_at": r[3].isoformat()}
        for r in rows(
            """
            SELECT a.name, i.source, i.row_key, i.imported_at
            FROM import_row i JOIN account_named a ON a.id = i.account_id
            ORDER BY a.name, i.source, i.row_key
            """
        )
    ]
    import_accounts = [
        {"account": r[0], "source": r[1], "display_name": r[2], "created_at": r[3].isoformat()}
        for r in rows(
            """
            SELECT a.name, i.source, i.display_name, i.created_at
            FROM import_account i JOIN account_named a ON a.id = i.account_id
            ORDER BY a.name
            """
        )
    ]

    return {
        "version": BACKUP_VERSION,
        "cash_flows": cash_flows,
        "import_rows": import_rows,
        "import_accounts": import_accounts,
        "alloc_plans": alloc_plans,
        "instruments": instruments,
        "accounts": accounts,
        "transactions": transactions,
        "plans": plans,
        "watchlists": watchlists,
        "indicators": indicators,
        "exit_triggers": exit_triggers,
        "income": income,
        "earnings_results": earnings_results,
        "engine": {
            "config": engine_config,
            "signals": engine_signals,
            "positions": engine_positions,
            "intents": order_intents,
            "guards": engine_guards,
            "humans": engine_humans,
        },
    }


def _is_user_data_present(conn: duckdb.DuckDBPyConnection) -> bool:
    """True if the DB already holds restorable user data beyond a bare init."""
    txns = conn.execute("SELECT count(*) FROM txn").fetchone()
    accounts = conn.execute("SELECT count(*) FROM account_named WHERE name != 'main'").fetchone()
    return bool((txns and txns[0]) or (accounts and accounts[0]))


def restore_data(conn: duckdb.DuckDBPyConnection, data: dict) -> BackupStats:
    """Load a backup into a fresh database, remapping IDs. Refuses if the database
    already holds user data — restore rebuilds from scratch (the CLI's --force
    recreates the file first). Keeping this insert-only sidesteps a DuckDB catalog
    quirk where DELETE FROM a referenced parent table can fail after migrations."""
    if data.get("version") not in SUPPORTED_VERSIONS:
        raise TrdError(
            f"Unsupported backup version {data.get('version')} "
            f"(expected one of {', '.join(str(v) for v in SUPPORTED_VERSIONS)})."
        )
    if _is_user_data_present(conn):
        raise TrdError(
            "Database already has accounts/transactions. Restore rebuilds from scratch — "
            "pass --force to recreate the database from this backup."
        )

    # instruments — keep existing, add missing; build symbol -> id
    instrument_id: dict[str, int] = {
        r[0]: r[1] for r in conn.execute("SELECT symbol, id FROM instrument").fetchall()
    }
    for inst in data["instruments"]:
        if inst["symbol"] in instrument_id:
            continue
        row = conn.execute(
            """INSERT INTO instrument (symbol, name, type, exchange, sector, currency,
                                         industry, country, summary)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            [
                inst["symbol"],
                inst["name"],
                inst["type"],
                inst["exchange"],
                inst["sector"],
                inst["currency"],
                # .get: a backup written before migration 025 has none of these.
                inst.get("industry"),
                inst.get("country"),
                inst.get("summary"),
            ],
        ).fetchone()
        assert row is not None
        instrument_id[inst["symbol"]] = row[0]

    account_id: dict[str, int] = {}
    for acc in data["accounts"]:
        row = conn.execute(
            "INSERT INTO account (name, type, currency) VALUES (?, ?, ?) RETURNING id",
            [acc["name"], acc["type"], acc["currency"]],
        ).fetchone()
        assert row is not None
        account_id[acc["name"]] = row[0]

    # plans first so transactions can re-link plan_id by account
    plan_id_for_account: dict[str, int] = {}
    for plan in data["plans"]:
        row = conn.execute(
            """INSERT INTO contribution_plan
                 (account_id, monthly_amount, strategy, strategy_ticker, note, day_of_month, active)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            [
                account_id[plan["account"]],
                Decimal(plan["monthly_amount"]),
                plan["strategy"],
                plan["strategy_ticker"],
                plan["note"],
                plan["day_of_month"],
                plan["active"],
            ],
        ).fetchone()
        assert row is not None
        plan_id_for_account[plan["account"]] = row[0]
        for alloc in plan["allocations"]:
            conn.execute(
                "INSERT INTO plan_allocation (plan_id, symbol, weight) VALUES (?, ?, ?)",
                [row[0], alloc["symbol"], Decimal(alloc["weight"])],
            )

    for txn in data["transactions"]:
        plan_id = plan_id_for_account.get(txn["account"]) if txn["has_plan"] else None
        conn.execute(
            """INSERT INTO txn (account_id, instrument_id, side, quantity, price, fees,
                                 executed_at, note, plan_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                account_id[txn["account"]],
                instrument_id[txn["symbol"]],
                txn["side"],
                Decimal(txn["quantity"]),
                Decimal(txn["price"]),
                Decimal(txn["fees"]),
                datetime.fromisoformat(txn["executed_at"]),
                txn["note"],
                plan_id,
            ],
        )

    for wl in data["watchlists"]:
        row = conn.execute(
            "INSERT INTO watchlist (name) VALUES (?) RETURNING id", [wl["name"]]
        ).fetchone()
        assert row is not None
        for symbol in wl["symbols"]:
            conn.execute(
                "INSERT INTO watchlist_item (watchlist_id, instrument_id) VALUES (?, ?)",
                [row[0], instrument_id[symbol]],
            )

    for ind in data["indicators"]:
        conn.execute(
            """INSERT INTO indicator_config (key, params, enabled, display_order, note)
               VALUES (?, ?, ?, ?, ?)""",
            [
                ind["key"],
                json.dumps(ind["params"]),
                ind["enabled"],
                ind["display_order"],
                ind["note"],
            ],
        )

    # Backups written before income existed have no section; treat it as empty
    # rather than failing, the same as every other section added after v1.
    income = data.get("income", [])
    for entry in income:
        symbol = entry.get("symbol")
        conn.execute(
            """INSERT INTO income (account_id, instrument_id, kind, amount, received_at, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                account_id[entry["account"]],
                instrument_id[symbol] if symbol else None,
                entry.get("kind", "dividend"),
                _dec(entry["amount"]),
                datetime.fromisoformat(entry["received_at"]),
                entry.get("note"),
            ],
        )

    # v8: deposits and allocation plans. Absent from older files = empty.
    cash_flows = data.get("cash_flows", [])
    for flow in cash_flows:
        conn.execute(
            """INSERT INTO cash_flow (account_id, kind, amount, occurred_at, note)
               VALUES (?, ?, ?, ?, ?)""",
            [
                account_id[flow["account"]],
                flow["kind"],
                _dec(flow["amount"]),
                datetime.fromisoformat(flow["occurred_at"]),
                flow.get("note"),
            ],
        )
    # v11: the broker import ledger. Absent from older files = nothing imported.
    import_rows = data.get("import_rows", [])
    for entry in import_rows:
        conn.execute(
            "INSERT INTO import_row (account_id, source, row_key, imported_at) VALUES (?, ?, ?, ?)",
            [
                account_id[entry["account"]],
                entry["source"],
                entry["row_key"],
                datetime.fromisoformat(entry["imported_at"]),
            ],
        )
    for entry in data.get("import_accounts", []):
        conn.execute(
            "INSERT INTO import_account (account_id, source, display_name, created_at) "
            "VALUES (?, ?, ?, ?)",
            [
                account_id[entry["account"]],
                entry["source"],
                entry.get("display_name"),
                datetime.fromisoformat(entry["created_at"]),
            ],
        )
    alloc_plans = data.get("alloc_plans", [])
    for plan in alloc_plans:
        row = conn.execute(
            """INSERT INTO alloc_plan (account_id, name, account_kind, brokerage, capital,
                                       drift_threshold, created_at, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            [
                account_id[plan["account"]],
                plan["name"],
                plan.get("account_kind"),
                plan.get("brokerage"),
                _dec(plan["capital"]),
                _dec(plan["drift_threshold"]),
                datetime.fromisoformat(plan["created_at"]),
                plan.get("note"),
            ],
        ).fetchone()
        assert row is not None
        for t in plan.get("targets", []):
            conn.execute(
                """INSERT INTO alloc_target (plan_id, symbol, weight, label, pace_months,
                                            pace_start, pace_offset)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    row[0],
                    t["symbol"],
                    _dec(t["weight"]),
                    t.get("label"),
                    t.get("pace_months"),  # v9; absent = an ordinary target
                    date.fromisoformat(t["pace_start"]) if t.get("pace_start") else None,
                    _dec(t["pace_offset"]) if t.get("pace_offset") else None,  # v15
                ],
            )
        for m in plan.get("milestones", []):
            conn.execute(
                """INSERT INTO alloc_milestone (plan_id, seq, due_date, amount, status, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    row[0],
                    m["seq"],
                    date.fromisoformat(m["due_date"]),
                    _dec(m["amount"]),
                    m.get("status", "planned"),
                    m.get("note"),
                ],
            )
        for e in plan.get("events", []):
            conn.execute(
                "INSERT INTO alloc_event (plan_id, logged_at, what) VALUES (?, ?, ?)",
                [row[0], datetime.fromisoformat(e["at"]), e["what"]],
            )
        cash_yield = plan.get("cash_yield")  # v10; absent = no yield stated
        if cash_yield:
            conn.execute(
                """INSERT INTO alloc_cash_yield (plan_id, fund, yield_pct, as_of)
                   VALUES (?, ?, ?, ?)""",
                [
                    row[0],
                    cash_yield["fund"],
                    _dec(cash_yield["yield_pct"]),
                    date.fromisoformat(cash_yield["as_of"]),
                ],
            )

    # v1 backups predate these sections; treat them as empty rather than failing.
    exit_triggers = data.get("exit_triggers", [])
    for trigger in exit_triggers:
        conn.execute(
            """INSERT INTO exit_trigger (account_id, instrument_id, stop_price, target_price, note)
               VALUES (?, ?, ?, ?, ?)""",
            [
                account_id[trigger["account"]],
                instrument_id[trigger["symbol"]],
                _dec(trigger["stop_price"]),
                _dec(trigger["target_price"]),
                trigger["note"],
            ],
        )

    # Restored before the engine, and unconditionally: this is the only section
    # `trd sync` cannot regenerate, so dropping it on a restore would destroy the
    # history permanently rather than merely delay it.
    for result in data.get("earnings_results", []):
        conn.execute(
            """INSERT OR REPLACE INTO earnings_result
                   (instrument_id, released_on, release_timing, source, source_observed_at,
                    eps_actual, eps_estimate_pre_release, revenue_actual,
                    revenue_estimate_pre_release, guidance_direction,
                    next_quarter_revision_pct, next_year_revision_pct,
                    earnings_day_return_pct, earnings_day_relative_strength_pct,
                    quality_status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                instrument_id[result["symbol"]],
                date.fromisoformat(result["released_on"]),
                result["release_timing"],
                result["source"],
                _as_stamp(result["source_observed_at"]),
                _dec(result["eps_actual"]),
                _dec(result["eps_estimate_pre_release"]),
                _dec(result["revenue_actual"]),
                _dec(result["revenue_estimate_pre_release"]),
                result["guidance_direction"],
                result["next_quarter_revision_pct"],
                result["next_year_revision_pct"],
                result["earnings_day_return_pct"],
                result["earnings_day_relative_strength_pct"],
                result["quality_status"],
            ],
        )

    engine = data.get("engine") or {}
    config = engine.get("config")
    if config is not None:
        conn.execute(
            """INSERT INTO engine_config
                 (account_id, watchlist, position_size, max_positions, strategies, exit_params,
                  earnings_blackout_days, sizing_mode, timeframe, max_entries_per_day, capital,
                  mode, bridge)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                account_id[config["account"]],
                config["watchlist"],
                Decimal(config["position_size"]),
                config["max_positions"],
                json.dumps(config["strategies"]),
                json.dumps(config["exit_params"]),
                # A v2 backup carries none of these. Their defaults are the
                # behaviour an engine written before each field already had.
                config.get("earnings_blackout_days", DEFAULT_EARNINGS_BLACKOUT_DAYS),
                config.get("sizing_mode") or SizingMode.EXPOSURE.value,
                config.get("timeframe") or "1d",
                # Both were dropped by every backup before SB-1368, so a restore
                # quietly switched off the entry budget — and, once it existed,
                # would have switched off the cash ledger on a live cash account,
                # where every same-day refill is then an order the broker rejects.
                config.get("max_entries_per_day") or 0,
                Decimal(config["capital"]) if config.get("capital") is not None else None,
                # Every backup before SB-1374 is a paper engine: live did not exist.
                EngineMode(config.get("mode") or EngineMode.PAPER.value).value,
                # Every backup before SB-1445 carries no bridge: none existed.
                Decimal(config["bridge"]) if config.get("bridge") is not None else None,
            ],
        )

    signals = engine.get("signals", [])
    signal_id: dict[tuple[str, str, str], int] = {}
    for signal in signals:
        stamp = _signal_stamp(signal)
        row = conn.execute(
            """INSERT INTO engine_signal
                 (instrument_id, strategy, bar_ts, fired_at, price, score, reason, acted)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            [
                instrument_id[signal["symbol"]],
                signal["strategy"],
                stamp,
                datetime.fromisoformat(signal["fired_at"]),
                Decimal(signal["price"]),
                signal["score"],
                signal["reason"],
                signal["acted"],
            ],
        ).fetchone()
        assert row is not None
        signal_id[(signal["symbol"], signal["strategy"], stamp.isoformat())] = row[0]

    positions = engine.get("positions", [])
    position_id: dict[tuple[str, str, str], int] = {}
    for position in positions:
        stamp = position.get("signal_bar_ts") or position.get("signal_bar_date")
        key = (
            position["symbol"],
            position["strategy"],
            _as_stamp(stamp).isoformat() if stamp else "",
        )
        row = conn.execute(
            """INSERT INTO engine_position
                 (account_id, instrument_id, signal_id, strategy, opened_at, entry_price,
                  quantity, stop_price, target_price, atr_at_entry, trail_high, bars_held,
                  last_bar_date, status, closed_at, exit_price, exit_reason, exit_rule,
                  closed_quantity, booked_pnl)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               RETURNING id""",
            [
                account_id[position["account"]],
                instrument_id[position["symbol"]],
                signal_id.get(key),
                position["strategy"],
                datetime.fromisoformat(position["opened_at"]),
                Decimal(position["entry_price"]),
                Decimal(position["quantity"]),
                Decimal(position["stop_price"]),
                Decimal(position["target_price"]),
                Decimal(position["atr_at_entry"]),
                Decimal(position["trail_high"]),
                position["bars_held"],
                date.fromisoformat(position["last_bar_date"])
                if position["last_bar_date"]
                else None,
                position["status"],
                datetime.fromisoformat(position["closed_at"]) if position["closed_at"] else None,
                _dec(position["exit_price"]),
                position["exit_reason"],
                # Absent from a backup written before migration 021, which is
                # every backup the running engines have published so far.
                position.get("exit_rule"),
                *_booked(position),
            ],
        ).fetchone()
        assert row is not None
        position_id[(position["account"], position["symbol"], position["opened_at"])] = row[0]
        if position.get("let_run"):
            conn.execute(
                "INSERT INTO engine_position_let_run (position_id, set_at) VALUES (?, ?)",
                [row[0], datetime.now()],
            )
        if position.get("hot_target_pct") is not None:  # v18
            conn.execute(
                "INSERT INTO engine_position_hot_target (position_id, hot_target_pct, set_at) "
                "VALUES (?, ?, ?)",
                [row[0], Decimal(position["hot_target_pct"]), datetime.now()],
            )

    # v5 and older carry no intents: restored as none, which is what they had.
    intents = engine.get("intents", [])
    for intent in intents:
        signal_key = (
            intent["symbol"],
            intent.get("signal_strategy") or "",
            _as_stamp(intent["signal_bar_ts"]).isoformat() if intent.get("signal_bar_ts") else "",
        )
        opened = intent.get("position_opened_at")
        conn.execute(
            """INSERT INTO order_intent
                 (account_id, instrument_id, side, quantity, ref_price, notional, reason, rule,
                  strategy, signal_id, position_id, stop_price, target_price, atr_at_entry,
                  ref_id, status, approval_id, broker_order_id, created_at, submitted_at,
                  resolved_at, error, filled_quantity, fill_price, fees, not_before,
                  expires_at, order_type, limit_price, market_hours)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                       ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                account_id[intent["account"]],
                instrument_id[intent["symbol"]],
                intent["side"],
                Decimal(intent["quantity"]),
                Decimal(intent["ref_price"]),
                Decimal(intent["notional"]),
                intent["reason"],
                intent.get("rule"),
                intent["strategy"],
                signal_id.get(signal_key),
                position_id.get((intent["account"], intent["symbol"], opened)) if opened else None,
                _dec(intent.get("stop_price")),
                _dec(intent.get("target_price")),
                _dec(intent.get("atr_at_entry")),
                intent["ref_id"],
                intent["status"],
                intent.get("approval_id"),
                intent.get("broker_order_id"),
                datetime.fromisoformat(intent["created_at"]),
                _stamp_or_none(intent.get("submitted_at")),
                _stamp_or_none(intent.get("resolved_at")),
                intent.get("error"),
                _dec(intent.get("filled_quantity")),
                _dec(intent.get("fill_price")),
                _dec(intent.get("fees")),
                # v13 and older carry none: actionable at once, market, regular hours.
                _stamp_or_none(intent.get("not_before")),
                _stamp_or_none(intent.get("expires_at")),
                intent.get("order_type"),
                _dec(intent.get("limit_price")),
                intent.get("market_hours"),
            ],
        )

    # v6 and older carry no guard: a live engine restores on its defaults.
    for guard in engine.get("guards", []):
        conn.execute(
            """INSERT INTO engine_guard
                 (account_id, halted, halt_reason, halted_at, halted_by, max_order,
                  max_daily, max_positions, max_loss, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                account_id[guard["account"]],
                bool(guard.get("halted")),
                guard.get("halt_reason"),
                _stamp_or_none(guard.get("halted_at")),
                guard.get("halted_by"),
                _dec(guard.get("max_order")),
                _dec(guard.get("max_daily")),
                guard.get("max_positions"),
                _dec(guard.get("max_loss")),
                datetime.now(),
            ],
        )

    # v12 and older carry no human sleeve: restored as none, which is what they had.
    for human in engine.get("humans", []):
        conn.execute(
            """INSERT INTO engine_human
                 (account_id, slots, capital, bridge, max_loss, halted, halt_reason,
                  halted_at, stop_pct, target_pct, hot_target_pct, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                account_id[human["account"]],
                human["slots"],
                Decimal(human["capital"]),
                _dec(human.get("bridge")),
                _dec(human.get("max_loss")),
                bool(human.get("halted")),
                human.get("halt_reason"),
                _stamp_or_none(human.get("halted_at")),
                _dec(human.get("stop_pct")),  # v16; older = the ATR plan
                _dec(human.get("target_pct")),
                _dec(human.get("hot_target_pct")),  # v17; older = the default
                datetime.now(),
            ],
        )

    return BackupStats(
        instruments=len(data["instruments"]),
        accounts=len(data["accounts"]),
        transactions=len(data["transactions"]),
        plans=len(data["plans"]),
        watchlists=len(data["watchlists"]),
        indicators=len(data["indicators"]),
        exit_triggers=len(exit_triggers),
        income=len(income),
        earnings_results=len(data.get("earnings_results", [])),
        engine_positions=len(positions),
        engine_signals=len(signals),
        order_intents=len(intents),
        cash_flows=len(cash_flows),
        alloc_plans=len(alloc_plans),
        import_rows=len(import_rows),
    )


def _booked(position: dict) -> tuple[Decimal | None, Decimal | None]:
    """(closed_quantity, booked_pnl) for a restored position (SB-2197). v19
    carries them; an older backup's closed position derives them from its exit,
    since it closed in one go as far as the backup can tell. An open position
    from an older backup keeps NULL: nothing it shows says it was ever trimmed."""
    if position.get("closed_quantity") is not None:
        return _dec(position["closed_quantity"]), _dec(position.get("booked_pnl"))
    exit_price = _dec(position.get("exit_price"))
    if position["status"] == "closed" and exit_price is not None:
        quantity = Decimal(position["quantity"])
        return quantity, (exit_price - Decimal(position["entry_price"])) * quantity
    return None, None

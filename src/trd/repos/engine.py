import builtins
import json
import uuid
from datetime import date, datetime
from decimal import Decimal

import duckdb

from trd.models import (
    EXPIRABLE_INTENT_STATUSES,
    HUMAN_STRATEGY,
    OPEN_INTENT_STATUSES,
    CashRefusal,
    EngineConfig,
    EngineGuard,
    EngineHuman,
    EngineMode,
    EnginePosition,
    EngineRun,
    EngineSignal,
    Instrument,
    IntentStatus,
    MarketTemperature,
    OrderIntent,
    PositionStatus,
    Side,
    SizingMode,
)
from trd.repos.instruments import _row_to_instrument

# Kept here rather than imported from the service: repos must not depend on services.
DEFAULT_EARNINGS_BLACKOUT_DAYS = 3

_CONFIG_COLS = (
    "id, account_id, watchlist, position_size, max_positions, strategies, exit_params, "
    "earnings_blackout_days, sizing_mode, timeframe, max_entries_per_day, capital, mode, "
    "bridge"
)
_SIGNAL_COLS = "id, run_id, instrument_id, strategy, bar_ts, fired_at, price, score, reason, acted"
_POSITION_COLS = (
    "id, account_id, instrument_id, signal_id, strategy, opened_at, entry_price, quantity, "
    "stop_price, target_price, atr_at_entry, trail_high, bars_held, last_bar_date, status, "
    "closed_at, exit_price, exit_reason, exit_rule, closed_quantity, booked_pnl"
)
_RUN_COLS = "id, started_at, scanned, signals, opened, closed, paper, note, temperature"
_INTENT_COLS = (
    "id, account_id, instrument_id, side, quantity, ref_price, notional, reason, rule, "
    "strategy, signal_id, position_id, stop_price, target_price, atr_at_entry, ref_id, "
    "status, approval_id, broker_order_id, created_at, submitted_at, resolved_at, error, "
    "filled_quantity, fill_price, fees, not_before, expires_at, order_type, limit_price, "
    "market_hours"
)


def _row_to_config(row: tuple) -> EngineConfig:
    return EngineConfig(
        id=row[0],
        account_id=row[1],
        watchlist=row[2],
        position_size=row[3],
        max_positions=row[4],
        strategies=json.loads(row[5]),
        exit_params=json.loads(row[6]),
        # Nullable in the schema: the column is added bare because DuckDB rejects
        # ADD COLUMN with a constraint, so a pre-migration row can still read NULL.
        earnings_blackout_days=row[7] if row[7] is not None else DEFAULT_EARNINGS_BLACKOUT_DAYS,
        # Nullable for the same reason: a row written before migration 013 reads
        # NULL and must keep the behaviour it was created with.
        sizing_mode=SizingMode(row[8]) if row[8] is not None else SizingMode.EXPOSURE,
        # Nullable for the same reason again: an engine created before migration
        # 015 has always run on daily bars, and must keep doing so.
        timeframe=row[9] if row[9] is not None else "1d",
        # Nullable for the same reason again: an engine created before migration
        # 018 ran with no entry budget, and must keep running with none. An engine
        # that silently acquired a trade cap it was never configured with would be
        # the same unasked-for surprise the earnings blackout was.
        max_entries_per_day=row[10] if row[10] is not None else 0,
        # NULL is the ledger switched off — every engine created before migration
        # 026, and any engine since that was never given a capital. Read as None,
        # not a guess: a made-up balance would start refusing entries unasked.
        capital=row[11],
        # NULL is every engine created before migration 027, and all of them are
        # paper: live mode did not exist to be configured.
        mode=EngineMode(row[12]) if row[12] is not None else EngineMode.PAPER,
        # NULL is no bridge: every engine before migration 033, and any engine
        # never given one. Entries then need settled cash alone, as before.
        bridge=row[13],
    )


def _row_to_signal(row: tuple) -> EngineSignal:
    return EngineSignal(
        id=row[0],
        run_id=row[1],
        instrument_id=row[2],
        strategy=row[3],
        bar_ts=row[4],
        fired_at=row[5],
        price=row[6],
        score=row[7],
        reason=row[8],
        acted=row[9],
    )


def _row_to_position(row: tuple) -> EnginePosition:
    closed_quantity, booked_pnl = row[19], row[20]
    if closed_quantity is None and row[14] == "closed" and row[16] is not None:
        # A closed row with no booked columns came from a restore of a backup
        # that did not carry them (before v19, SB-2197). It closed in one go
        # as far as anything can tell: (exit - entry) x quantity is its P&L,
        # and the averaged exit price makes that exact for a trimmed one too.
        closed_quantity = row[7]
        booked_pnl = (row[16] - row[6]) * row[7]
    return EnginePosition(
        id=row[0],
        account_id=row[1],
        instrument_id=row[2],
        signal_id=row[3],
        strategy=row[4],
        opened_at=row[5],
        entry_price=row[6],
        quantity=row[7],
        stop_price=row[8],
        target_price=row[9],
        atr_at_entry=row[10],
        trail_high=row[11],
        bars_held=row[12],
        last_bar_date=row[13],
        status=row[14],
        closed_at=row[15],
        exit_price=row[16],
        exit_reason=row[17],
        exit_rule=row[18],
        # Nullable in the schema: DuckDB rejects ADD COLUMN with a constraint, so a
        # row written before migration 016 reads NULL and means 'nothing sold yet'.
        closed_quantity=closed_quantity if closed_quantity is not None else Decimal(0),
        booked_pnl=booked_pnl if booked_pnl is not None else Decimal(0),
    )


def _row_to_intent(row: tuple) -> OrderIntent:
    names = _INTENT_COLS.split(", ")
    return OrderIntent.model_validate(dict(zip(names, row, strict=True)))


def _row_to_run(row: tuple) -> EngineRun:
    return EngineRun(
        id=row[0],
        started_at=row[1],
        scanned=row[2],
        signals=row[3],
        opened=row[4],
        closed=row[5],
        paper=row[6],
        note=row[7],
        temperature=MarketTemperature.model_validate_json(row[8]) if row[8] else None,
    )


class EngineConfigRepo:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def get(self) -> EngineConfig | None:
        """The engine runs one config at a time — the most recently created wins."""
        row = self.conn.execute(
            f"SELECT {_CONFIG_COLS} FROM engine_config ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return _row_to_config(row) if row else None

    def upsert(
        self,
        account_id: int,
        watchlist: str,
        position_size: Decimal,
        max_positions: int,
        strategies: list[str],
        exit_params: dict[str, float],
        earnings_blackout_days: int = DEFAULT_EARNINGS_BLACKOUT_DAYS,
        sizing_mode: SizingMode = SizingMode.EXPOSURE,
        timeframe: str = "1d",
        max_entries_per_day: int = 0,
        capital: Decimal | None = None,
        mode: EngineMode = EngineMode.PAPER,
        bridge: Decimal | None = None,
    ) -> EngineConfig:
        self.conn.execute("DELETE FROM engine_config WHERE account_id = ?", [account_id])
        row = self.conn.execute(
            f"""
            INSERT INTO engine_config
                (account_id, watchlist, position_size, max_positions, strategies, exit_params,
                 earnings_blackout_days, sizing_mode, timeframe, max_entries_per_day, capital,
                 mode, bridge)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING {_CONFIG_COLS}
            """,
            [
                account_id,
                watchlist,
                position_size,
                max_positions,
                json.dumps(strategies),
                json.dumps(exit_params),
                earnings_blackout_days,
                sizing_mode.value,
                timeframe,
                max_entries_per_day,
                capital,
                mode.value,
                bridge,
            ],
        ).fetchone()
        assert row is not None
        return _row_to_config(row)


class CashRefusalRepo:
    """Entries a scan ranked and settled cash could not pay for (SB-1628)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def record(self, run_id: int, account_id: int, refusals: list[CashRefusal]) -> None:
        for r in refusals:
            self.conn.execute(
                """
                INSERT INTO engine_cash_refusal (run_id, account_id, refused_at, symbol, strategy,
                    score, cost, buying_power, settles_on, settles_amount)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    run_id,
                    account_id,
                    r.at,
                    r.symbol,
                    r.strategy,
                    r.score,
                    r.cost,
                    r.buying_power,
                    r.settles_on,
                    r.settles_amount,
                ],
            )

    def list_on(self, account_id: int, session: date) -> list[CashRefusal]:
        """Every refusal in one session, best score first, one row per name and
        strategy (its latest) — the same signal refused on six passes is one
        thing passed over, not six."""
        rows = self.conn.execute(
            """
            SELECT symbol, strategy, score, cost, buying_power, settles_on,
                settles_amount, refused_at
            FROM engine_cash_refusal
            WHERE account_id = ? AND CAST(refused_at AS DATE) = ?
            QUALIFY row_number() OVER (
                PARTITION BY symbol, strategy ORDER BY refused_at DESC, id DESC
            ) = 1
            ORDER BY score DESC, symbol
            """,
            [account_id, session],
        ).fetchall()
        return [
            CashRefusal(
                symbol=r[0],
                strategy=r[1],
                score=r[2],
                cost=r[3],
                buying_power=r[4],
                settles_on=r[5],
                settles_amount=r[6],
                at=r[7],
            )
            for r in rows
        ]


class EngineRunRepo:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def start(self, started_at: datetime, paper: bool) -> EngineRun:
        row = self.conn.execute(
            f"INSERT INTO engine_run (started_at, paper) VALUES (?, ?) RETURNING {_RUN_COLS}",
            [started_at, paper],
        ).fetchone()
        assert row is not None
        return _row_to_run(row)

    def finish(
        self,
        run_id: int,
        scanned: int,
        signals: int,
        opened: int,
        closed: int,
        temperature: MarketTemperature | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE engine_run SET scanned = ?, signals = ?, opened = ?, closed = ?,
                temperature = ?
            WHERE id = ?
            """,
            [
                scanned,
                signals,
                opened,
                closed,
                temperature.model_dump_json() if temperature else None,
                run_id,
            ],
        )

    def list_recent(self, limit: int = 20) -> list[EngineRun]:
        rows = self.conn.execute(
            f"SELECT {_RUN_COLS} FROM engine_run ORDER BY started_at DESC, id DESC LIMIT ?",
            [limit],
        ).fetchall()
        return [_row_to_run(r) for r in rows]

    def list_since(self, when: datetime, limit: int = 500) -> list[EngineRun]:
        """Scans since a moment, newest first."""
        rows = self.conn.execute(
            f"""
            SELECT {_RUN_COLS} FROM engine_run WHERE started_at >= ?
            ORDER BY started_at DESC, id DESC LIMIT ?
            """,
            [when, limit],
        ).fetchall()
        return [_row_to_run(r) for r in rows]

    def count_since(self, when: datetime) -> int:
        """Scans since a moment — 'has it run today' in one number. A silent engine
        and a broken one look identical until you count."""
        row = self.conn.execute(
            "SELECT count(*) FROM engine_run WHERE started_at >= ?", [when]
        ).fetchone()
        return row[0] if row else 0

    def sessions_since(self, when: datetime | None) -> int:
        """Distinct sessions with at least one scan after `when` (all of them when
        None). Sessions, not scans: a day engine scans ~78 times a session and a
        swing engine a handful, and "quiet for ten sessions" must mean the same
        on both."""
        if when is None:
            row = self.conn.execute(
                "SELECT count(DISTINCT CAST(started_at AS DATE)) FROM engine_run"
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT count(DISTINCT CAST(started_at AS DATE)) FROM engine_run "
                "WHERE started_at > ?",
                [when],
            ).fetchone()
        return row[0] if row else 0


class EngineSignalRepo:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def get(self, instrument_id: int, strategy: str, bar_ts: datetime) -> EngineSignal | None:
        """The signal this rule already fired on this bar, if any. A 60-second loop
        re-derives the same signal all day; it is stored once and reconsidered as a
        candidate until it is acted on."""
        row = self.conn.execute(
            f"""
            SELECT {_SIGNAL_COLS} FROM engine_signal
            WHERE instrument_id = ? AND strategy = ? AND bar_ts = ?
            """,
            [instrument_id, strategy, bar_ts],
        ).fetchone()
        return _row_to_signal(row) if row else None

    def insert(
        self,
        run_id: int | None,
        instrument_id: int,
        strategy: str,
        bar_ts: datetime,
        fired_at: datetime,
        price: Decimal,
        score: float,
        reason: str,
    ) -> EngineSignal:
        row = self.conn.execute(
            f"""
            INSERT INTO engine_signal
                (run_id, instrument_id, strategy, bar_ts, fired_at, price, score, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING {_SIGNAL_COLS}
            """,
            [run_id, instrument_id, strategy, bar_ts, fired_at, price, score, reason],
        ).fetchone()
        assert row is not None
        return _row_to_signal(row)

    def last_fired(self) -> dict[str, datetime]:
        """When each strategy last fired a signal, taken or not."""
        rows = self.conn.execute(
            "SELECT strategy, max(fired_at) FROM engine_signal GROUP BY strategy"
        ).fetchall()
        return {strategy: fired for strategy, fired in rows}

    def by_id(self, signal_id: int) -> EngineSignal | None:
        """The signal a position was opened from — the recorded 'why'."""
        row = self.conn.execute(
            f"SELECT {_SIGNAL_COLS} FROM engine_signal WHERE id = ?", [signal_id]
        ).fetchone()
        return _row_to_signal(row) if row else None

    def mark_acted(self, signal_id: int, score: float | None = None) -> None:
        """Mark a signal taken. With `score`, also record the score it was taken
        on (SB-1941): a row is stored at a bar's FIRST firing, and a later pass on
        the same bar can rank — and buy — on a different score. So a taken
        signal's stored score is the score at entry, which is what the rotation
        margin is measured against; a passed signal's stays its first firing."""
        if score is None:
            self.conn.execute("UPDATE engine_signal SET acted = TRUE WHERE id = ?", [signal_id])
            return
        self.conn.execute(
            "UPDATE engine_signal SET acted = TRUE, score = ? WHERE id = ?", [score, signal_id]
        )

    def list_recent(
        self, limit: int = 50, strategy: str | None = None
    ) -> list[tuple[EngineSignal, Instrument]]:
        where = "WHERE s.strategy = ?" if strategy else ""
        params: list[object] = [strategy] if strategy else []
        params.append(limit)
        rows = self.conn.execute(
            f"""
            SELECT {", ".join(f"s.{c}" for c in _SIGNAL_COLS.split(", "))},
                   i.id, i.symbol, i.name, i.type, i.exchange, i.sector, i.currency, i.tradable
            FROM engine_signal s
            JOIN instrument i ON i.id = s.instrument_id
            {where}
            ORDER BY s.fired_at DESC, s.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return [(_row_to_signal(r[:10]), _row_to_instrument(r[10:])) for r in rows]


class EnginePositionRepo:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def open(
        self,
        account_id: int,
        instrument_id: int,
        signal_id: int | None,
        strategy: str,
        opened_at: datetime,
        entry_price: Decimal,
        quantity: Decimal,
        stop_price: Decimal,
        target_price: Decimal,
        atr_at_entry: Decimal,
        last_bar_date: date | None,
    ) -> EnginePosition:
        row = self.conn.execute(
            f"""
            INSERT INTO engine_position
                (account_id, instrument_id, signal_id, strategy, opened_at, entry_price,
                 quantity, stop_price, target_price, atr_at_entry, trail_high, last_bar_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING {_POSITION_COLS}
            """,
            [
                account_id,
                instrument_id,
                signal_id,
                strategy,
                opened_at,
                entry_price,
                quantity,
                stop_price,
                target_price,
                atr_at_entry,
                entry_price,  # trail_high starts at entry
                last_bar_date,
            ],
        ).fetchone()
        assert row is not None
        return _row_to_position(row)

    def _list(self, where: str, params: list[object]) -> list[tuple[EnginePosition, Instrument]]:
        rows = self.conn.execute(
            f"""
            SELECT {", ".join(f"p.{c}" for c in _POSITION_COLS.split(", "))},
                   i.id, i.symbol, i.name, i.type, i.exchange, i.sector, i.currency, i.tradable
            FROM engine_position p
            JOIN instrument i ON i.id = p.instrument_id
            {where}
            ORDER BY p.opened_at DESC, p.id DESC
            """,
            params,
        ).fetchall()
        # Derived, not a literal: this split silently broke when migration 016
        # added two columns and the hardcoded 18 stopped matching.
        n = len(_POSITION_COLS.split(", "))
        return [(_row_to_position(r[:n]), _row_to_instrument(r[n:])) for r in rows]

    def list_open(self, account_id: int) -> list[tuple[EnginePosition, Instrument]]:
        return self._list("WHERE p.account_id = ? AND p.status = 'open'", [account_id])

    def list_closed(self, account_id: int) -> list[tuple[EnginePosition, Instrument]]:
        return self._list("WHERE p.account_id = ? AND p.status = 'closed'", [account_id])

    def list_all(self, account_id: int) -> list[tuple[EnginePosition, Instrument]]:
        return self._list("WHERE p.account_id = ?", [account_id])

    def count_opened_on(self, account_id: int, session: date) -> int:
        """Entries opened during one session, open or already closed.

        Closed ones must count: a day engine's whole pattern is open-and-close
        inside the session, so counting only what is still open would let the
        budget refill every time an exit fired — which is exactly the recycling
        the budget exists to bound.
        """
        row = self.conn.execute(
            """
            SELECT count(*) FROM engine_position
            WHERE account_id = ? AND CAST(opened_at AS DATE) = ?
            """,
            [account_id, session],
        ).fetchone()
        return int(row[0]) if row else 0

    def count_closed_on(self, account_id: int, session: date, rule: str) -> int:
        """Positions closed during one session by `rule` — how the paper scan
        knows it has already rotated today (SB-1941)."""
        row = self.conn.execute(
            """
            SELECT count(*) FROM engine_position
            WHERE account_id = ? AND CAST(closed_at AS DATE) = ? AND exit_rule = ?
            """,
            [account_id, session, rule],
        ).fetchone()
        return int(row[0]) if row else 0

    def instruments_closed_on(self, account_id: int, session: date) -> set[int]:
        """Instruments with a position closed during one session, by any rule —
        how a daily paper scan keeps a rotation from buying back a name it sold
        earlier that session (SB-1941), as the daily backtest does."""
        rows = self.conn.execute(
            """
            SELECT DISTINCT instrument_id FROM engine_position
            WHERE account_id = ? AND CAST(closed_at AS DATE) = ?
            """,
            [account_id, session],
        ).fetchall()
        return {int(r[0]) for r in rows}

    def get(self, position_id: int) -> EnginePosition | None:
        row = self.conn.execute(
            f"SELECT {_POSITION_COLS} FROM engine_position WHERE id = ?", [position_id]
        ).fetchone()
        return _row_to_position(row) if row else None

    def has_open(self, account_id: int, instrument_id: int) -> bool:
        row = self.conn.execute(
            """
            SELECT 1 FROM engine_position
            WHERE account_id = ? AND instrument_id = ? AND status = 'open'
            """,
            [account_id, instrument_id],
        ).fetchone()
        return row is not None

    def touch(
        self, position_id: int, trail_high: Decimal, bars_held: int, last_bar_date: date | None
    ) -> None:
        """Advance the exit state machine: new high-water mark and bar count."""
        self.conn.execute(
            """
            UPDATE engine_position
            SET trail_high = ?, bars_held = ?, last_bar_date = ?
            WHERE id = ?
            """,
            [trail_high, bars_held, last_bar_date, position_id],
        )

    def set_target(self, position_id: int, target_price: Decimal) -> None:
        """Move an open position's take-profit (SB-2196, human slots only). The
        initial stop is never moved: closed-trade R is measured from it."""
        self.conn.execute(
            "UPDATE engine_position SET target_price = ? WHERE id = ?",
            [target_price, position_id],
        )

    def close(
        self,
        position_id: int,
        closed_at: datetime,
        exit_price: Decimal,
        exit_reason: str,
        exit_rule: str | None = None,
    ) -> None:
        """Sell whatever is left and book the result.

        Written as one statement over the row's own values so it stays correct
        whether the position is untouched or has already been trimmed: the last
        piece is `quantity - closed_quantity`, and its P&L is added to whatever
        earlier exits already booked. `exit_price` becomes the quantity-weighted
        average across every exit, which is the only price that describes the
        whole trade.
        """
        self.conn.execute(
            """
            UPDATE engine_position
            SET status = ?,
                closed_at = ?,
                exit_reason = ?,
                exit_rule = ?,
                exit_price = CASE
                    WHEN coalesce(closed_quantity, 0) > 0 AND quantity > 0
                        THEN (coalesce(exit_price, 0) * coalesce(closed_quantity, 0)
                              + ? * (quantity - coalesce(closed_quantity, 0))) / quantity
                    ELSE ?
                END,
                booked_pnl = coalesce(booked_pnl, 0)
                    + (? - entry_price) * (quantity - coalesce(closed_quantity, 0)),
                closed_quantity = quantity
            WHERE id = ?
            """,
            [
                PositionStatus.CLOSED.value,
                closed_at,
                exit_reason,
                exit_rule,
                exit_price,
                exit_price,
                exit_price,
                position_id,
            ],
        )

    def trim(self, position_id: int, quantity: Decimal, price: Decimal) -> None:
        """Sell part of a position, leaving the rest running.

        Books the cash and advances `closed_quantity`; `quantity` is never
        touched, because R is measured against the size taken at entry. The stop,
        target and trail are untouched too — trimming takes money off the table,
        it does not change the plan for what is left.
        """
        self.conn.execute(
            """
            UPDATE engine_position
            SET closed_quantity = coalesce(closed_quantity, 0) + ?,
                booked_pnl = coalesce(booked_pnl, 0) + (? - entry_price) * ?,
                exit_price = CASE
                    WHEN coalesce(closed_quantity, 0) > 0
                        THEN (coalesce(exit_price, 0) * coalesce(closed_quantity, 0) + ? * ?)
                             / (coalesce(closed_quantity, 0) + ?)
                    ELSE ?
                END
            WHERE id = ?
            """,
            [quantity, price, quantity, price, quantity, quantity, price, position_id],
        )


class OrderIntentRepo:
    """Orders a live engine decided to place. Written by the scan; resolved later
    by whatever ingests the broker's answer."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def insert(
        self,
        account_id: int,
        instrument_id: int,
        side: Side,
        quantity: Decimal,
        ref_price: Decimal,
        reason: str,
        strategy: str,
        created_at: datetime,
        rule: str | None = None,
        signal_id: int | None = None,
        position_id: int | None = None,
        stop_price: Decimal | None = None,
        target_price: Decimal | None = None,
        atr_at_entry: Decimal | None = None,
        not_before: datetime | None = None,
        expires_at: datetime | None = None,
        order_type: str | None = None,
        limit_price: Decimal | None = None,
        market_hours: str | None = None,
    ) -> OrderIntent:
        if (order_type is None) != (limit_price is None):
            raise ValueError("a limit order needs a limit price, and only a limit order has one")
        row = self.conn.execute(
            f"""
            INSERT INTO order_intent
                (account_id, instrument_id, side, quantity, ref_price, notional, reason, rule,
                 strategy, signal_id, position_id, stop_price, target_price, atr_at_entry,
                 ref_id, status, created_at, not_before, expires_at, order_type, limit_price,
                 market_hours)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING {_INTENT_COLS}
            """,
            [
                account_id,
                instrument_id,
                side.value,
                quantity,
                ref_price,
                # A limit order can spend (or must take) up to its limit: what it
                # reserves in the cash ledger and counts against a cap (SB-1964).
                quantity * (limit_price if limit_price is not None else ref_price),
                reason,
                rule,
                strategy,
                signal_id,
                position_id,
                stop_price,
                target_price,
                atr_at_entry,
                # The broker's idempotency key. Minted here, once, so a retry of
                # the same intent carries the same key.
                str(uuid.uuid4()),
                IntentStatus.PENDING.value,
                created_at,
                not_before,
                expires_at,
                order_type,
                limit_price,
                market_hours,
            ],
        ).fetchone()
        assert row is not None
        return _row_to_intent(row)

    def _list(self, where: str, params: list[object]) -> list[tuple[OrderIntent, Instrument]]:
        rows = self.conn.execute(
            f"""
            SELECT {", ".join(f"o.{c}" for c in _INTENT_COLS.split(", "))},
                   i.id, i.symbol, i.name, i.type, i.exchange, i.sector, i.currency, i.tradable
            FROM order_intent o
            JOIN instrument i ON i.id = o.instrument_id
            {where}
            ORDER BY o.created_at DESC, o.id DESC
            """,
            params,
        ).fetchall()
        n = len(_INTENT_COLS.split(", "))
        return [(_row_to_intent(r[:n]), _row_to_instrument(r[n:])) for r in rows]

    def list_for(
        self, account_id: int, status: IntentStatus | None = None
    ) -> list[tuple[OrderIntent, Instrument]]:
        """Every intent on the account, newest first, optionally one status."""
        if status is None:
            return self._list("WHERE o.account_id = ?", [account_id])
        return self._list("WHERE o.account_id = ? AND o.status = ?", [account_id, status.value])

    def list_open(self, account_id: int) -> list[tuple[OrderIntent, Instrument]]:
        """Intents still in flight: each one still claims a slot, cash or an exit."""
        marks = ", ".join("?" for _ in OPEN_INTENT_STATUSES)
        return self._list(
            f"WHERE o.account_id = ? AND o.status IN ({marks})",
            [account_id, *(s.value for s in OPEN_INTENT_STATUSES)],
        )

    def get(self, intent_id: int) -> OrderIntent | None:
        row = self.conn.execute(
            f"SELECT {_INTENT_COLS} FROM order_intent WHERE id = ?", [intent_id]
        ).fetchone()
        return _row_to_intent(row) if row else None

    def find(self, account_id: int, key: str) -> tuple[OrderIntent, Instrument] | None:
        """One intent on the account by its id or its ref_id — the two handles an
        agent holds after reading the outbox."""
        key = key.strip()
        intent_id = int(key) if key.isdigit() else -1
        rows = self._list(
            "WHERE o.account_id = ? AND (o.id = ? OR o.ref_id = ?)",
            [account_id, intent_id, key],
        )
        return rows[0] if rows else None

    def has_open(self, account_id: int, instrument_id: int) -> bool:
        """Whether an order on this name is still in flight on the account."""
        marks = ", ".join("?" for _ in OPEN_INTENT_STATUSES)
        row = self.conn.execute(
            f"""
            SELECT 1 FROM order_intent
            WHERE account_id = ? AND instrument_id = ? AND status IN ({marks})
            LIMIT 1
            """,
            [account_id, instrument_id, *(s.value for s in OPEN_INTENT_STATUSES)],
        ).fetchone()
        return row is not None

    def update(self, intent_id: int, **fields: object) -> OrderIntent:
        """Write the named columns and return the row as it now stands. The one
        path every status change takes, so the columns it may touch are checked
        against the table's own list rather than trusted."""
        unknown = set(fields) - (set(_INTENT_COLS.split(", ")) - {"id"})
        if unknown:
            raise ValueError(f"not order_intent columns: {', '.join(sorted(unknown))}")
        values = [v.value if isinstance(v, IntentStatus) else v for v in fields.values()]
        assignments = ", ".join(f"{name} = ?" for name in fields)
        row = self.conn.execute(
            f"UPDATE order_intent SET {assignments} WHERE id = ? RETURNING {_INTENT_COLS}",
            [*values, intent_id],
        ).fetchone()
        assert row is not None
        return _row_to_intent(row)

    def relabel(self, intent_id: int, rule: str, reason: str) -> OrderIntent:
        """Give an intent a new rule and reason and nothing else — id, ref_id,
        status and quantity stand. How a manual close adopts a pending exit the
        runner may already have placed (SB-1741)."""
        return self.update(intent_id, rule=rule, reason=reason)

    def expire_before(
        self,
        account_id: int,
        cutoff: datetime,
        resolved_at: datetime,
        instrument_id: int | None = None,
    ) -> list[tuple[OrderIntent, Instrument]]:
        """Expire every unplaced or unapproved intent lapsed at `resolved_at` (now):
        one with its own expires_at once that has passed, any other that became
        actionable before `cutoff` —
        only those on `instrument_id` when given (a manual close sweeps its own
        name and leaves the rest, and their alert, to the scan).

        Returns what it expired, as it was before the change, so the caller can
        say what lapsed. SUBMITTED is never touched: the broker holds an order for
        it, and only the broker's answer may resolve that one.
        """
        marks = ", ".join("?" for _ in EXPIRABLE_INTENT_STATUSES)
        # An intent with its own expires_at (an after-hours limit order) lapses at
        # that instant; every other one by the session cutoff, measured from when
        # it became actionable — an order queued for the next open is not stale
        # tonight (SB-1964). Same rule as OrderIntent.lapsed_at.
        where = (
            f"WHERE o.account_id = ? AND o.status IN ({marks}) AND ("
            "(o.expires_at IS NULL AND coalesce(o.not_before, o.created_at) < ?) "
            "OR o.expires_at <= ?)"
        )
        params: list[object] = [
            account_id,
            *(s.value for s in EXPIRABLE_INTENT_STATUSES),
            cutoff,
            resolved_at,
        ]
        if instrument_id is not None:
            where += " AND o.instrument_id = ?"
            params.append(instrument_id)
        stale = self._list(where, params)
        for intent, _ in stale:
            self.update(intent.id, status=IntentStatus.EXPIRED, resolved_at=resolved_at)
        return stale

    def expire_pending_buys_before(
        self, account_id: int, cutoff: datetime, resolved_at: datetime
    ) -> list[tuple[OrderIntent, Instrument]]:
        """Expire unplaced BUY intents written before `cutoff` — sized off a quote
        too old to trust. Only PENDING: an approval or an order already exists for
        anything further along, and only the broker may resolve that."""
        stale = self._list(
            "WHERE o.account_id = ? AND o.status = ? AND o.side = ? "
            "AND coalesce(o.not_before, o.created_at) < ?",
            [account_id, IntentStatus.PENDING.value, Side.BUY.value, cutoff],
        )
        for intent, _ in stale:
            self.update(intent.id, status=IntentStatus.EXPIRED, resolved_at=resolved_at)
        return stale

    def count_buys_on(self, account_id: int, session: date) -> int:
        """ENGINE buy intents written during one session that did, or still may,
        become a position. Rejected, cancelled and expired ones bought nothing and
        do not spend the entry budget. A human buy (SB-1742) is the owner's, never
        the engine's budget."""
        live = (*OPEN_INTENT_STATUSES, IntentStatus.FILLED)
        marks = ", ".join("?" for _ in live)
        row = self.conn.execute(
            f"""
            SELECT count(*) FROM order_intent
            WHERE account_id = ? AND side = ? AND CAST(created_at AS DATE) = ?
              AND status IN ({marks}) AND strategy <> ?
            """,
            [account_id, Side.BUY.value, session, *(s.value for s in live), HUMAN_STRATEGY],
        ).fetchone()
        return int(row[0]) if row else 0

    def buy_notional_on(self, account_id: int, session: date) -> Decimal:
        """Dollars of ENGINE buying written during one session that did, or still
        may, become a position — the hard cap's daily total. A filled buy counts
        what the broker actually charged; an open one what it was sized at.
        Rejected, cancelled and expired ones bought nothing. Human buys (SB-1742)
        are left out: the engine's caps are on the engine."""
        live = (*OPEN_INTENT_STATUSES, IntentStatus.FILLED)
        marks = ", ".join("?" for _ in live)
        row = self.conn.execute(
            f"""
            SELECT coalesce(sum(CASE
                WHEN status = ? AND fill_price IS NOT NULL AND filled_quantity IS NOT NULL
                    THEN fill_price * filled_quantity
                ELSE notional
            END), 0)
            FROM order_intent
            WHERE account_id = ? AND side = ? AND CAST(created_at AS DATE) = ?
              AND status IN ({marks}) AND strategy <> ?
            """,
            [
                IntentStatus.FILLED.value,
                account_id,
                Side.BUY.value,
                session,
                *(s.value for s in live),
                HUMAN_STRATEGY,
            ],
        ).fetchone()
        return Decimal(row[0]) if row and row[0] is not None else Decimal(0)


_GUARD_COLS = (
    "account_id, halted, halt_reason, halted_at, halted_by, max_order, max_daily, "
    "max_positions, max_loss"
)


def _row_to_guard(row: tuple) -> EngineGuard:
    names = _GUARD_COLS.split(", ")
    return EngineGuard.model_validate({**dict(zip(names, row, strict=True)), "stored": True})


class EngineGuardRepo:
    """A live engine's kill switch and hard caps, one row per account (see
    migration 028 for why not columns on engine_config)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def get(self, account_id: int) -> EngineGuard | None:
        row = self.conn.execute(
            f"SELECT {_GUARD_COLS} FROM engine_guard WHERE account_id = ?", [account_id]
        ).fetchone()
        return _row_to_guard(row) if row else None

    def save(self, guard: EngineGuard, at: datetime) -> EngineGuard:
        """Write the whole row. One path for halt, resume and every cap, so no
        caller can update half of it."""
        values = [
            guard.halted,
            guard.halt_reason,
            guard.halted_at,
            guard.halted_by.value if guard.halted_by is not None else None,
            guard.max_order,
            guard.max_daily,
            guard.max_positions,
            guard.max_loss,
            at,
        ]
        if self.get(guard.account_id) is None:
            self.conn.execute(
                """
                INSERT INTO engine_guard
                    (halted, halt_reason, halted_at, halted_by, max_order, max_daily,
                     max_positions, max_loss, updated_at, account_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [*values, guard.account_id],
            )
        else:
            self.conn.execute(
                """
                UPDATE engine_guard
                SET halted = ?, halt_reason = ?, halted_at = ?, halted_by = ?, max_order = ?,
                    max_daily = ?, max_positions = ?, max_loss = ?, updated_at = ?
                WHERE account_id = ?
                """,
                [*values, guard.account_id],
            )
        found = self.get(guard.account_id)
        assert found is not None
        return found


_HUMAN_COLS = (
    "account_id, slots, capital, bridge, max_loss, halted, halt_reason, halted_at, "
    "stop_pct, target_pct, hot_target_pct"
)


class EngineHumanRepo:
    """A live engine's human sleeve, one row per account (migration 037)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def get(self, account_id: int) -> EngineHuman | None:
        row = self.conn.execute(
            f"SELECT {_HUMAN_COLS} FROM engine_human WHERE account_id = ?", [account_id]
        ).fetchone()
        if row is None:
            return None
        names = _HUMAN_COLS.split(", ")
        return EngineHuman.model_validate(dict(zip(names, row, strict=True)))

    def save(self, human: EngineHuman, at: datetime) -> EngineHuman:
        """Write the whole row — one path for set, halt and resume."""
        values = [
            human.slots,
            human.capital,
            human.bridge,
            human.max_loss,
            human.halted,
            human.halt_reason,
            human.halted_at,
            human.stop_pct,
            human.target_pct,
            human.hot_target_pct,
            at,
        ]
        if self.get(human.account_id) is None:
            self.conn.execute(
                """
                INSERT INTO engine_human
                    (slots, capital, bridge, max_loss, halted, halt_reason, halted_at,
                     stop_pct, target_pct, hot_target_pct, updated_at, account_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [*values, human.account_id],
            )
        else:
            self.conn.execute(
                """
                UPDATE engine_human
                SET slots = ?, capital = ?, bridge = ?, max_loss = ?, halted = ?,
                    halt_reason = ?, halted_at = ?, stop_pct = ?, target_pct = ?,
                    hot_target_pct = ?, updated_at = ?
                WHERE account_id = ?
                """,
                [*values, human.account_id],
            )
        found = self.get(human.account_id)
        assert found is not None
        return found


class HotTargetRepo:
    """Per-position hot-day targets on human positions (migration 042, SB-2194)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    def all(self) -> dict[int, Decimal]:
        rows = self.conn.execute(
            "SELECT position_id, hot_target_pct FROM engine_position_hot_target"
        ).fetchall()
        return {int(r[0]): Decimal(r[1]) for r in rows}

    def set(self, position_id: int, pct: Decimal, at: datetime) -> None:
        self.conn.execute(
            "DELETE FROM engine_position_hot_target WHERE position_id = ?", [position_id]
        )
        self.conn.execute(
            "INSERT INTO engine_position_hot_target (position_id, hot_target_pct, set_at) "
            "VALUES (?, ?, ?)",
            [position_id, pct, at],
        )

    def clear(self, position_id: int) -> bool:
        """Back to the sleeve's setting. False when there was no override."""
        if position_id not in self.all():
            return False
        self.conn.execute(
            "DELETE FROM engine_position_hot_target WHERE position_id = ?", [position_id]
        )
        return True


class LetRunRepo:
    """Human positions flagged "let it run" (migration 037)."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn

    # builtins.set: on 3.14 an annotation resolves in the class body, where `set`
    # is the method below.
    def ids(self) -> builtins.set[int]:
        rows = self.conn.execute("SELECT position_id FROM engine_position_let_run").fetchall()
        return {int(r[0]) for r in rows}

    def is_set(self, position_id: int) -> bool:
        return position_id in self.ids()

    def set(self, position_id: int, at: datetime) -> bool:
        """Flag a position. False when it already was."""
        if self.is_set(position_id):
            return False
        self.conn.execute(
            "INSERT INTO engine_position_let_run (position_id, set_at) VALUES (?, ?)",
            [position_id, at],
        )
        return True

    def clear(self, position_id: int) -> bool:
        """Unflag a position. False when it was not flagged."""
        if not self.is_set(position_id):
            return False
        self.conn.execute(
            "DELETE FROM engine_position_let_run WHERE position_id = ?", [position_id]
        )
        return True

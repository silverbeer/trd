"""Wins vs losses on the live engine (SB-2197), and the per-trade P&L a restore
used to drop."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from trd.models import HUMAN_STRATEGY
from trd.notify.bot import parse
from trd.notify.messages import win_loss_lines, win_loss_message
from trd.notify.privacy import guard
from trd.repos import InstrumentRepo
from trd.repos.engine import EnginePositionRepo
from trd.services import EngineService
from trd.services.backup import export_data, restore_data
from trd.services.record import BY_HAND, ENGINE, HUMAN, win_loss

from .test_engine_live import MONDAY, _live, _names
from .test_engine_outbox import _no_telegram
from .test_live_human_chat import live_bot, live_homes

__all__ = ["_no_telegram", "live_bot", "live_homes"]

D = Decimal
DAY1 = MONDAY - timedelta(days=3)


@pytest.fixture
def engine(conn, provider) -> EngineService:
    _names(conn, provider, "AAA", "BBB")
    service = EngineService(conn, provider)
    _live(service, ["AAA", "BBB"])
    return service


def _trade(engine, conn, strategy: str, exit_price: str, closed_at: datetime, rule="target"):
    """A trade bought at 100 x 1 sh and closed at `exit_price`."""
    repo = EnginePositionRepo(conn)
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    position = repo.open(
        account_id=engine.account().id,
        instrument_id=instrument.id,
        signal_id=None,
        strategy=strategy,
        opened_at=closed_at - timedelta(hours=1),
        entry_price=D("100"),
        quantity=D("1"),
        stop_price=D("95"),
        target_price=D("110"),
        atr_at_entry=D("2"),
        last_bar_date=None,
    )
    repo.close(position.id, closed_at, D(exit_price), "closed", rule)
    return position


def _book(engine, conn):
    # Oldest first: engine W, L, W (today); human L, W; by hand L; a scratch.
    _trade(engine, conn, "momentum", "110", DAY1)
    _trade(engine, conn, "momentum", "95", DAY1 + timedelta(hours=1), rule="stop")
    _trade(engine, conn, "momentum", "104", MONDAY)
    _trade(engine, conn, HUMAN_STRATEGY, "97", DAY1, rule="stop")
    _trade(engine, conn, HUMAN_STRATEGY, "103", MONDAY + timedelta(minutes=5))
    _trade(engine, conn, "breakout", "90", DAY1, rule="manual")
    _trade(engine, conn, "momentum", "100", DAY1 + timedelta(hours=2), rule="time")


def test_buckets_today_since_start_and_streaks(engine, conn):
    _book(engine, conn)
    record = win_loss(engine, MONDAY.date())
    eng, human, hand = (record.buckets[k] for k in (ENGINE, HUMAN, BY_HAND))

    assert (eng.all.wins, eng.all.losses, eng.all.scratches) == (2, 1, 1)
    assert (eng.today.wins, eng.today.losses) == (1, 0)
    assert eng.all.net == D("9") and eng.all.win_rate == D("67")
    assert eng.all.streak == "W1"  # the scratch neither extends nor breaks it

    assert (human.all.wins, human.all.losses, human.all.streak) == (1, 1, "W1")
    assert (hand.all.wins, hand.all.losses, hand.all.streak) == (0, 1, "L1")

    assert (record.total.all.wins, record.total.all.losses) == (3, 3)
    assert record.total.today.wins == 2 and record.since == DAY1.date()


def test_a_later_date_sees_nothing_closed_after_it(engine, conn):
    _book(engine, conn)
    record = win_loss(engine, DAY1.date())
    assert record.total.all.trades == 5 and record.total.today.trades == 5


def test_the_block_reads_on_a_phone_and_passes_the_guard(engine, conn):
    _book(engine, conn)
    text = win_loss_message(win_loss(engine, MONDAY.date()))
    assert "🤖 Engine: 1W 0L | 2W 1L 1S (67%) · +$9.00 · W1" in text
    assert "✋ By hand: — | 0W 1L (0%) · -$10.00 · L1" in text
    assert "Σ All:" in text
    guard(text)


def test_no_closed_trades_says_so(engine):
    lines = win_loss_lines(win_loss(engine, MONDAY.date()))
    assert "No closed trades yet." in lines


def test_the_live_report_carries_the_block(engine, conn):
    from trd.notify.messages import live_report_message
    from trd.services.live_report import live_report

    _book(engine, conn)
    report = live_report(engine, "live", MONDAY.date())
    assert report.record is not None
    assert "Wins vs losses" in live_report_message(report)


# ---------------------------------------------------------------- backup / restore


def test_backup_carries_booked_pnl(engine, conn, provider, tmp_path):
    from trd.db.connection import connect

    _book(engine, conn)
    data = export_data(conn)
    assert data["engine"]["positions"][0]["booked_pnl"] is not None
    other = connect(tmp_path / "restored.duckdb")
    restore_data(other, data)
    restored = win_loss(EngineService(other, provider), MONDAY.date())
    assert restored.total.all.net == win_loss(engine, MONDAY.date()).total.all.net


def test_an_older_backup_derives_booked_pnl_for_closed_trades(engine, conn, provider, tmp_path):
    from trd.db.connection import connect

    _book(engine, conn)
    data = export_data(conn)
    for position in data["engine"]["positions"]:  # as a v18 backup wrote them
        position.pop("closed_quantity")
        position.pop("booked_pnl")
    data["version"] = 18
    other = connect(tmp_path / "restored.duckdb")
    restore_data(other, data)
    record = win_loss(EngineService(other, provider), MONDAY.date())
    assert (record.total.all.wins, record.total.all.losses) == (3, 3)
    assert record.total.all.scratches == 1


def test_a_closed_row_with_null_booked_columns_reads_its_pnl(engine, conn):
    position = _trade(engine, conn, HUMAN_STRATEGY, "104", MONDAY)
    conn.execute(
        "UPDATE engine_position SET booked_pnl = NULL, closed_quantity = NULL WHERE id = ?",
        [position.id],
    )
    (closed, _), *_ = EnginePositionRepo(conn).list_closed(engine.account().id)
    assert closed.realized_pnl == D("4")


# ------------------------------------------------------------------- Telegram


def test_record_parses_without_the_slash(live_homes):
    assert parse("/record", live_homes).kind == "record"
    assert parse("record", live_homes).kind == "record"


def test_record_reads_the_published_snapshot(live_bot, live_homes):
    (live_homes[1].home / "live.json").write_text(
        json.dumps({"message": "m", "live": {"as_of": MONDAY.isoformat()}, "record": "🏁 W/L"})
    )
    assert live_bot._record() == "🏁 W/L"


def test_record_before_a_snapshot_or_without_one_says_so(live_bot, live_homes):
    assert "no live snapshot yet" in live_bot._record()
    (live_homes[1].home / "live.json").write_text(json.dumps({"message": "m"}))
    assert "no record" in live_bot._record()


def test_the_block_says_up_or_down_since_live(engine, conn):
    from trd.models import Side
    from trd.repos import TransactionRepo

    _book(engine, conn)
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    TransactionRepo(conn).insert(
        account_id=engine.account().id,
        instrument_id=instrument.id,
        side=Side.BUY,
        quantity=D("1"),
        price=D("100"),
        fees=D(0),
        executed_at=DAY1 - timedelta(days=30),
        note="fill",
    )
    capital = engine.config().capital
    assert capital is not None
    down = win_loss(engine, MONDAY.date(), worth=capital - D("2.5"))
    assert down.money is not None and down.money.change == D("-2.5")
    text = win_loss_message(down)
    assert "🔴 <b>DOWN -$2.50" in text and "since live" in text
    up = win_loss_message(win_loss(engine, MONDAY.date(), worth=capital + D("4")))
    assert "🟢 <b>UP +$4.00" in up
    assert win_loss(engine, MONDAY.date()).money is None  # no worth, no line


def test_best_runs_and_green_days():
    from trd.services.record import _green_days, _longest

    pnls = [D(x) for x in ("1", "2", "0", "3", "-1", "-2", "4")]
    assert _longest(pnls) == (3, 2)  # the scratch does not break the W run
    assert _green_days([D("5"), D("1"), D("-2"), D("3"), D("0"), D("4")]) == (2, 2)
    assert _green_days([]) == (0, 0)


def test_the_block_shows_the_run_to_beat_and_green_days(engine, conn):
    _book(engine, conn)
    record = win_loss(engine, MONDAY.date())
    assert (record.buckets[ENGINE].all.best_win_run, record.buckets[ENGINE].all.worst_loss_run) == (
        1,
        1,
    )
    assert (record.green_days, record.best_green_days) == (1, 1)  # DAY1 net -8, MONDAY +7
    text = win_loss_message(record)
    assert "· W1 (best W1)" in text and "📅 Green days: 1 in a row (best 1)" in text

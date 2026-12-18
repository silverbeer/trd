"""Human exits from the phone (SB-2196): /target SYM N moves one human position's
take-profit any day, /run SYM lets it run, and the messages describe a human
target as the percent it is."""

from datetime import datetime
from decimal import Decimal

import pytest

from trd.errors import TrdError
from trd.models import IntentStatus
from trd.models.engine import WaitingExit
from trd.notify.bot import ParseError, parse
from trd.notify.messages import exit_waiting_message
from trd.services.commands import CommandKind, CommandQueueService, QueuedCommand, pending
from trd.services.engine import human_target_reason, pct_text

from .test_bot import ME, message
from .test_engine_human import _sleeve
from .test_engine_live import MONDAY
from .test_engine_outbox import _no_telegram
from .test_hot_target import _day, _quick, _sells, engine, human
from .test_live_human_chat import live_bot, live_homes

__all__ = ["_no_telegram", "engine", "human", "live_bot", "live_homes"]

D = Decimal


def _command(kind: str, value: str, symbol: str = "AAA") -> QueuedCommand:
    return QueuedCommand(
        update_id=7, kind=kind, symbol=symbol, value=value, user_id=ME, queued_at=MONDAY
    )


# ----------------------------------------------------------------- formatting


def test_a_whole_percent_never_prints_in_scientific_notation():
    assert pct_text(D("10")) == "10"
    assert pct_text(D("10.000")) == "10"
    assert pct_text(D("2.50")) == "2.5"


def test_a_human_target_reason_names_its_percent():
    reason = human_target_reason(D("28.42"), D("29.2726"))
    assert reason.startswith("hit the +3% target at 29.27 (entry 28.42)")
    assert "R target" not in reason


# --------------------------------------------------------------- the target


def test_an_ordinary_day_human_target_sell_says_the_percent(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    _day(provider, "104", spy_pct="0")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]
    assert "+3% target at 103.00" in sells[0].reason and "2R" not in sells[0].reason


def test_hot_day_reason_prints_a_whole_percent(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.hot("AAA", MONDAY, D("10"))
    _day(provider, "110.5")
    _, sells = _sells(engine)
    assert "+10%" in sells[0].reason and "E+" not in sells[0].reason


def test_target_moves_one_position_any_day(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    moved = human.target("AAA", D("10"))
    assert (moved.old_target, moved.target_price, moved.let_run) == (D("103"), D("110"), False)

    _day(provider, "105", spy_pct="0")  # past the old +3%, short of +10%
    _, sells = _sells(engine)
    assert sells == []

    _day(provider, "110.2", spy_pct="0")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"] and "+10% target" in sells[0].reason


def test_target_can_come_down_and_the_stop_never_moves(engine, human, conn, provider):
    position = _quick(engine, human, conn, provider)
    human.target("AAA", D("1"))
    _day(provider, "101.5", spy_pct="0")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]
    (row,) = [p for p, _ in engine.positions.list_open(engine.account().id)]
    assert row.stop_price == position.stop_price


def test_target_is_refused_out_of_range_on_engine_positions_and_with_nothing_open(
    engine, human, conn, provider
):
    from .test_engine_live import _filled_position

    _sleeve(engine, human, conn, provider, "AAA", "BBB")
    with pytest.raises(TrdError, match="No open human position"):
        human.target("AAA", D("10"))
    _filled_position(engine, conn, "BBB")
    with pytest.raises(TrdError, match="engine position"):
        human.target("BBB", D("10"))
    for bad in ("0", "-1", "101"):
        with pytest.raises(TrdError, match="above 0"):
            human.target("BBB", D(bad))


def test_target_on_a_let_run_position_says_it_is_skipped(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.let_run("AAA", MONDAY)
    assert human.target("AAA", D("10")).let_run is True


# ------------------------------------------------------------------- Telegram


def test_target_and_run_parse(live_homes):
    target = parse("/target wolf 10%", live_homes)
    assert (target.kind, target.symbol, target.value) == (CommandKind.HUMAN_TARGET, "WOLF", "10")
    run = parse("/run WOLF", live_homes)
    assert (run.kind, run.symbol, run.value) == (CommandKind.HUMAN_RUN, "WOLF", "on")
    assert parse("/run WOLF off", live_homes).value == "off"
    for bad in (
        "target WOLF 10",
        "/target WOLF",
        "/target 10",
        "/target WOLF x",
        "/target WOLF 0",
        "/target ../x 5",
        "/run",
        "/run WOLF maybe",
        "run WOLF",
    ):
        with pytest.raises(ParseError):
            parse(bad, live_homes)


def test_target_and_run_queue_to_the_live_home_only(live_bot, live_homes):
    live_bot.handle(message("/target WOLF 10", update_id=31))
    live_bot.handle(message("/run WOLF", update_id=32))
    assert pending(live_homes[0].home) == []
    queued = pending(live_homes[1].home)
    assert [(q.kind, q.symbol, q.value) for q in queued] == [
        (CommandKind.HUMAN_TARGET, "WOLF", "10"),
        (CommandKind.HUMAN_RUN, "WOLF", "on"),
    ]
    assert "target WOLF +10%" in live_bot.transport.replies[0]
    assert "let run WOLF on" in live_bot.transport.replies[1]


def test_the_drain_applies_target_and_run(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    service = CommandQueueService(conn, provider)

    moved = service.apply(_command(CommandKind.HUMAN_TARGET, "10"), now=MONDAY)
    assert moved.ok and "103.00 → 110.00" in moved.message and "+10%" in moved.message

    ran = service.apply(_command(CommandKind.HUMAN_RUN, "on"), now=MONDAY)
    assert ran.ok and "LET RUN" in ran.message
    _day(provider, "111", spy_pct="0")
    _, sells = _sells(engine)
    assert sells == []  # let-run skips the target

    off = service.apply(_command(CommandKind.HUMAN_RUN, "off"), now=MONDAY)
    assert off.ok and "OFF" in off.message
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]


def test_the_drain_refuses_a_bad_target(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    result = CommandQueueService(conn, provider).apply(
        _command(CommandKind.HUMAN_TARGET, "abc"), now=MONDAY
    )
    assert not result.ok


# --------------------------------------------------------------------- nudge


def _waiting(human_slot: bool) -> WaitingExit:
    return WaitingExit(
        intent_id=1,
        symbol="WOLF",
        rule="target",
        status=IntentStatus.AWAITING_APPROVAL,
        since=datetime(2026, 1, 5, 9, 35),
        ref_price=D("29.69"),
        reason="hit the +3% target at 29.27 (entry 28.42) — took the win",
        lapses_at=datetime(2026, 1, 5, 16, 0),
        human=human_slot,
    )


def test_a_human_exit_nudge_names_the_phone_actions():
    text = exit_waiting_message(_waiting(True), 51)
    assert "/run WOLF" in text and "decline" in text
    assert "trd-pod.sh" not in text and "engine fills" not in text


def test_an_engine_exit_nudge_keeps_the_runbook_line():
    text = exit_waiting_message(_waiting(False), 51)
    assert "engine fills" in text and "/run WOLF" not in text

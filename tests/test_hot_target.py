"""Hot-day target for human slots (SB-2193): on a hot day a human winner runs past
its own (quick) target to the hot-day level, default +5% above its entry."""

from datetime import timedelta
from decimal import Decimal

import pytest

from trd.errors import TrdError
from trd.models import Side
from trd.notify.bot import ParseError, parse
from trd.services.backup import export_data, restore_data
from trd.services.commands import CommandKind, CommandQueueService, QueuedCommand, pending
from trd.services.engine import EngineService
from trd.services.human import HumanService

from .test_bot import ME, message
from .test_engine_human import FILLED, _bought, _sleeve
from .test_engine_live import MONDAY
from .test_engine_outbox import _no_telegram
from .test_live_human_chat import live_bot, live_homes

__all__ = ["_no_telegram", "live_bot", "live_homes"]

D = Decimal
AT = FILLED + timedelta(minutes=5)


@pytest.fixture
def engine(conn, provider) -> EngineService:
    return EngineService(conn, provider)


@pytest.fixture
def human(conn, provider) -> HumanService:
    return HumanService(conn, provider)


def _quick(engine, human, conn, provider):
    """A human position bought at 100 with 3% / 3% exits: target 103."""
    _sleeve(engine, human, conn, provider, "AAA")
    human.set(MONDAY, stop_pct=D("3"), target_pct=D("3"))
    _, position = _bought(engine, human, conn, "AAA", price="100")
    assert position.target_price == D("103")
    return position


def _day(provider, aaa: str, spy_pct: str = "2") -> None:
    """AAA at `aaa`; SPY up `spy_pct`% — 2% reads HOT, 0% does not."""
    provider.add_symbol("AAA", price=aaa)
    provider.add_symbol("SPY", price=str(D(500) * (1 + D(spy_pct) / 100)), prev_close="500")


def _sells(engine, at=AT):
    result = engine.scan(at=at)
    return result, [r.intent for r in result.intents if r.intent.side == Side.SELL]


# ------------------------------------------------------------------ the setting


def test_the_default_is_five_and_it_can_be_changed_or_switched_off(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    view = human.set(MONDAY, slots=2)
    assert view.sleeve is not None and view.sleeve.hot_target() == D(5)

    view = human.set(MONDAY, hot_target_pct=D("7.5"))
    assert view.sleeve is not None and view.sleeve.hot_target() == D("7.5")
    # Another change leaves it alone.
    view = human.set(MONDAY, slots=3)
    assert view.sleeve is not None and view.sleeve.hot_target() == D("7.5")

    view = human.set(MONDAY, hot_target_pct=D(0))
    assert view.sleeve is not None and view.sleeve.hot_target() == D(0)

    for bad in (D(-1), D(101)):
        with pytest.raises(TrdError, match="--hot-target-pct"):
            human.set(MONDAY, hot_target_pct=bad)


def test_backup_round_trips_the_hot_target(engine, human, conn, provider, tmp_path):
    _sleeve(engine, human, conn, provider, "AAA")
    human.set(MONDAY, hot_target_pct=D("8"))
    data = export_data(conn)
    assert data["version"] == 18
    from trd.db.connection import connect

    other = connect(tmp_path / "restored.duckdb")
    restore_data(other, data)
    sleeve = HumanService(other, provider).view().sleeve
    assert sleeve is not None and sleeve.hot_target() == D("8")


# ------------------------------------------------------------------- the scan


def test_on_a_hot_day_a_human_winner_runs_past_its_target(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    _day(provider, "104")  # past 103, short of 105
    result, sells = _sells(engine)
    assert result.temperature is not None and result.temperature.label == "hot"
    assert sells == []

    _day(provider, "105.2")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]
    assert "hot-day target" in sells[0].reason


def test_on_an_ordinary_day_the_target_is_its_own(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    _day(provider, "104", spy_pct="0")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]
    assert "hot-day" not in sells[0].reason


def test_switched_off_a_hot_day_sells_at_the_target(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.set(MONDAY, hot_target_pct=D(0))
    _day(provider, "104")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]


def test_a_hot_target_below_the_stored_one_never_sells_sooner(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.set(MONDAY, hot_target_pct=D(2))
    _day(provider, "102.5")  # past +2%, short of the 103 target
    _, sells = _sells(engine)
    assert sells == []


def test_the_stop_still_works_on_a_hot_day(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    _day(provider, "96.5")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["stop"]


# ------------------------------------------------------------------- Telegram


def test_hot_needs_the_slash_and_one_percent(live_homes):
    command = parse("/hot 7", live_homes)
    assert command.kind == CommandKind.HUMAN_HOT_TARGET and command.value == "7"
    assert parse("/hot 6%", live_homes).value == "6"
    for bad in ("hot 7", "/hot", "/hot 5 6", "/hot x", "/hot -1"):
        with pytest.raises(ParseError):
            parse(bad, live_homes)


def test_hot_queues_to_the_live_home_only(live_bot, live_homes):
    live_bot.handle(message("/hot 7", update_id=21))
    assert pending(live_homes[0].home) == []
    (queued,) = pending(live_homes[1].home)
    assert (queued.kind, queued.value) == (CommandKind.HUMAN_HOT_TARGET, "7")
    assert "hot-day target 7%" in live_bot.transport.replies[0]


def test_the_drain_applies_hot_like_the_cli(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    service = CommandQueueService(conn, provider)
    command = QueuedCommand(
        update_id=1,
        kind=CommandKind.HUMAN_HOT_TARGET,
        symbol="",
        value="6",
        user_id=ME,
        queued_at=MONDAY,
    )
    result = service.apply(command, now=MONDAY)
    assert result.ok and "+6%" in result.message
    sleeve = human.view().sleeve
    assert sleeve is not None and sleeve.hot_target() == D(6)

    off = service.apply(command.model_copy(update={"value": "0"}), now=MONDAY)
    assert off.ok and "OFF" in off.message


# --------------------------------------------------------- per stock (SB-2194)


def test_one_position_overrides_the_sleeve(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    assert human.hot("AAA", MONDAY, D(8)) == D(8)
    assert human.view().hot_targets == {"AAA": D(8)}

    _day(provider, "106")  # past the sleeve's +5%, short of AAA's +8%
    _, sells = _sells(engine)
    assert sells == []

    _day(provider, "108.1")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"] and "+8%" in sells[0].reason


def test_clearing_returns_to_the_sleeve(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.hot("AAA", MONDAY, D(8))
    assert human.hot("AAA", MONDAY, None) == D(5)
    assert human.view().hot_targets == {}
    _day(provider, "105.2")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]


def test_zero_switches_it_off_for_that_position_only(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    human.hot("AAA", MONDAY, D(0))
    _day(provider, "104")
    _, sells = _sells(engine)
    assert [s.rule for s in sells] == ["target"]  # its own +3%, hot day or not


def test_per_stock_is_human_only_and_needs_an_open_position(engine, human, conn, provider):
    from .test_engine_live import _filled_position

    _sleeve(engine, human, conn, provider, "AAA", "BBB")
    with pytest.raises(TrdError, match="No open human position"):
        human.hot("AAA", MONDAY, D(8))
    _filled_position(engine, conn, "BBB")
    with pytest.raises(TrdError, match="engine position"):
        human.hot("BBB", MONDAY, D(8))


def test_backup_round_trips_a_per_stock_target(engine, human, conn, provider, tmp_path):
    _quick(engine, human, conn, provider)
    human.hot("AAA", MONDAY, D(9))
    data = export_data(conn)
    from trd.db.connection import connect

    other = connect(tmp_path / "restored.duckdb")
    restore_data(other, data)
    assert HumanService(other, provider).view().hot_targets == {"AAA": D(9)}


def test_hot_sym_parses(live_homes):
    one = parse("/hot nvda 8", live_homes)
    assert (one.symbol, one.value) == ("NVDA", "8")
    off = parse("/hot NVDA off", live_homes)
    assert (off.symbol, off.value) == ("NVDA", "off")
    for bad in ("/hot NVDA", "/hot ../x 8", "/hot NVDA x", "/hot 8 off"):
        with pytest.raises(ParseError):
            parse(bad, live_homes)


def test_the_drain_applies_hot_sym(engine, human, conn, provider):
    _quick(engine, human, conn, provider)
    service = CommandQueueService(conn, provider)
    command = QueuedCommand(
        update_id=2,
        kind=CommandKind.HUMAN_HOT_TARGET,
        symbol="AAA",
        value="8",
        user_id=ME,
        queued_at=MONDAY,
    )
    result = service.apply(command, now=MONDAY)
    assert result.ok and "+8%" in result.message and "this position only" in result.message
    back = service.apply(command.model_copy(update={"value": "off"}), now=MONDAY)
    assert back.ok and "+5%" in back.message and "sleeve" in back.message
    assert human.view().hot_targets == {}

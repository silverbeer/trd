"""Live human slots from Telegram (SB-2105): /buy, /sell and /live.

The bot never opens the database. /buy and /sell queue a command for the LIVE
home only; the drain applies it with the same service calls as `trd engine
human buy` and `trd engine close`. /sell reaches human slots only. /live reads
the `live.json` snapshot the live scan publishes, split ENGINE / HUMAN.
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from trd.engine.exits import MANUAL_EXIT_RULE
from trd.models import HUMAN_STRATEGY, IntentStatus, Side
from trd.notify.bot import CommandBot, EngineTarget, ParseError, parse
from trd.notify.messages import live_now_message
from trd.notify.privacy import guard
from trd.services.commands import (
    ORDER_COMMAND_MAX_AGE,
    CommandKind,
    CommandQueueService,
    QueuedCommand,
    pending,
)
from trd.services.engine import EngineService
from trd.services.human import HumanService
from trd.services.live_now import Owner, live_now

from .test_bot import ME, FakeTransport, message
from .test_engine_human import _bought, _sleeve
from .test_engine_live import MONDAY, _filled_position, _names
from .test_engine_outbox import _no_telegram

__all__ = ["_no_telegram"]

D = Decimal


@pytest.fixture
def engine(conn, provider) -> EngineService:
    return EngineService(conn, provider)


@pytest.fixture
def human(conn, provider) -> HumanService:
    return HumanService(conn, provider)


def _command(kind: str, symbol: str, queued_at: datetime = MONDAY) -> QueuedCommand:
    return QueuedCommand(update_id=1, kind=kind, symbol=symbol, user_id=ME, queued_at=queued_at)


def _intents(conn, engine) -> list:
    return [row.intent for row in engine.intent_rows()]


# ------------------------------------------------------------------ the drain


def test_a_queued_buy_writes_a_human_buy_intent(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    queue = CommandQueueService(conn, provider)

    result = queue.apply(_command(CommandKind.HUMAN_BUY, "AAA"), now=MONDAY)

    assert result.ok, result.message
    (intent,) = _intents(conn, engine)
    assert intent.side == Side.BUY and intent.strategy == HUMAN_STRATEGY
    assert "HUMAN BUY AAA" in result.message and "stop" in result.message
    assert "approve it in your broker app" in result.message


def test_a_buy_outside_the_universe_adds_the_name_after_the_buy(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    _names(conn, provider, "ZZZ")  # priced and with history, not in the universe
    assert "ZZZ" not in {i.symbol for i in engine.universe()}

    result = CommandQueueService(conn, provider).apply(
        _command(CommandKind.HUMAN_BUY, "ZZZ"), now=MONDAY
    )

    assert result.ok, result.message
    assert "ZZZ" in {i.symbol for i in engine.universe()}
    assert "Universe:" in result.message and "engine's own rules may trade it" in result.message


def test_a_buy_of_a_universe_name_says_nothing_about_the_universe(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    result = CommandQueueService(conn, provider).apply(
        _command(CommandKind.HUMAN_BUY, "AAA"), now=MONDAY
    )
    assert result.ok and "Universe:" not in result.message


def test_a_refused_buy_leaves_the_universe_alone(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA", slots=1)
    _bought(engine, human, conn, "AAA")
    _names(conn, provider, "ZZZ")

    result = CommandQueueService(conn, provider).apply(
        _command(CommandKind.HUMAN_BUY, "ZZZ"), now=MONDAY
    )

    assert not result.ok and "slot" in result.message
    assert "ZZZ" not in {i.symbol for i in engine.universe()}


def test_a_refused_buy_reports_why_and_writes_nothing(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA", slots=1)
    _bought(engine, human, conn, "AAA")
    queue = CommandQueueService(conn, provider)
    before = len(_intents(conn, engine))

    result = queue.apply(_command(CommandKind.HUMAN_BUY, "AAA"), now=MONDAY)

    assert not result.ok
    assert len(_intents(conn, engine)) == before


def test_a_queued_sell_closes_a_human_slot(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    _bought(engine, human, conn, "AAA")
    queue = CommandQueueService(conn, provider)

    result = queue.apply(_command(CommandKind.HUMAN_SELL, "AAA"), now=MONDAY)

    assert result.ok, result.message
    sells = [i for i in _intents(conn, engine) if i.side == Side.SELL]
    assert len(sells) == 1 and sells[0].rule == MANUAL_EXIT_RULE
    assert sells[0].status == IntentStatus.PENDING
    assert "HUMAN SELL AAA" in result.message


def test_a_sell_of_an_engine_position_is_refused(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    _filled_position(engine, conn, "AAA")  # a rule's trade, not a human slot
    queue = CommandQueueService(conn, provider)

    result = queue.apply(_command(CommandKind.HUMAN_SELL, "AAA"), now=MONDAY)

    assert not result.ok
    assert "ENGINE position" in result.message and "trd engine close" in result.message
    assert [i for i in _intents(conn, engine) if i.side == Side.SELL] == []


def test_a_sell_with_nothing_held_says_so(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA")
    result = CommandQueueService(conn, provider).apply(
        _command(CommandKind.HUMAN_SELL, "AAA"), now=MONDAY
    )
    assert not result.ok and "No open position in AAA" in result.message


@pytest.mark.parametrize("kind", [CommandKind.HUMAN_BUY, CommandKind.HUMAN_SELL])
def test_an_order_that_waited_too_long_is_refused_not_placed_late(
    kind, engine, human, conn, provider
):
    _sleeve(engine, human, conn, provider, "AAA")
    if kind == CommandKind.HUMAN_SELL:
        _bought(engine, human, conn, "AAA")
    before = len(_intents(conn, engine))
    queued = MONDAY - ORDER_COMMAND_MAX_AGE - timedelta(minutes=1)

    result = CommandQueueService(conn, provider).apply(
        _command(kind, "AAA", queued_at=queued), now=MONDAY
    )

    assert not result.ok and "too old" in result.message
    assert len(_intents(conn, engine)) == before


# ------------------------------------------------------------------ live now


def test_live_now_splits_engine_and_human_and_marks_at_quotes(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA", "BBB")
    _filled_position(engine, conn, "AAA")
    _bought(engine, human, conn, "BBB", price="100")

    snapshot = live_now(
        engine, "live", MONDAY.date(), MONDAY, marks={"AAA": D("210"), "BBB": D("110")}
    )

    assert snapshot.live_marks
    assert [p.symbol for p in snapshot.engine.positions] == ["AAA"]
    assert snapshot.human is not None
    assert [p.symbol for p in snapshot.human.positions] == ["BBB"]
    assert snapshot.human.positions[0].owner == Owner.HUMAN
    (bbb,) = snapshot.human.positions
    assert bbb.mark == D("110") and bbb.unrealized == (D("110") - D("100")) * bbb.quantity
    assert snapshot.human.slots == 2 and snapshot.human.used == 1


def test_live_now_message_marks_both_sleeves_and_passes_the_guard(engine, human, conn, provider):
    _sleeve(engine, human, conn, provider, "AAA", "BBB")
    _filled_position(engine, conn, "AAA")
    _bought(engine, human, conn, "BBB")

    text = live_now_message(live_now(engine, "live", MONDAY.date(), MONDAY, marks={}))

    assert "🤖 ENGINE" in text and "🧑 HUMAN" in text
    assert text.index("AAA") < text.index("🧑 HUMAN") < text.index("BBB")
    assert "stored closes" in text  # no quotes handed in: says so
    guard(text)


def test_cli_live_now_is_refused_on_paper(cli_env, monkeypatch):
    from typer.testing import CliRunner

    from trd.cli.app import app

    runner = CliRunner()
    runner.invoke(app, ["init"])
    runner.invoke(app, ["engine", "init", "--symbols", "AAPL"])
    result = runner.invoke(app, ["engine", "live-now", "--no-quotes", "--json"])
    assert result.exit_code != 0
    assert json.loads(result.stdout)["error"]


# ------------------------------------------------------------------ the bot


@pytest.fixture
def live_homes(tmp_path: Path) -> list[EngineTarget]:
    targets = [EngineTarget("swing", tmp_path / "swing"), EngineTarget("live", tmp_path / "live")]
    for target in targets:
        target.home.mkdir()
    (targets[0].home / "status.json").write_text(json.dumps({"mode": "paper"}))
    (targets[1].home / "status.json").write_text(json.dumps({"mode": "live"}))
    return targets


@pytest.fixture
def live_bot(live_homes, tmp_path) -> CommandBot:
    state = tmp_path / "state"
    state.mkdir()
    return CommandBot(
        transport=FakeTransport(), engines=live_homes, allowed_user_ids={ME}, state_dir=state
    )


def test_buy_needs_the_slash_and_one_symbol(live_homes):
    assert parse("/buy amd", live_homes).kind == CommandKind.HUMAN_BUY
    assert parse("/sell AMD", live_homes).symbol == "AMD"
    for bad in ("buy AMD", "/buy", "/buy AMD NVDA", "/sell ../x"):
        with pytest.raises(ParseError):
            parse(bad, live_homes)


def test_buy_and_sell_queue_to_the_live_home_only(live_bot, live_homes):
    live_bot.handle(message("/buy AMD", update_id=11))
    live_bot.handle(message("/sell NVDA", update_id=12))

    assert pending(live_homes[0].home) == []  # paper engine untouched
    queued = pending(live_homes[1].home)
    assert [(c.kind, c.symbol) for c in queued] == [
        (CommandKind.HUMAN_BUY, "AMD"),
        (CommandKind.HUMAN_SELL, "NVDA"),
    ]
    reply = live_bot.transport.replies[0]
    assert "HUMAN BUY AMD" in reply and "approve" in reply


def test_buy_with_no_live_engine_queues_nothing(live_bot, live_homes):
    (live_homes[1].home / "status.json").write_text(json.dumps({"mode": "paper"}))
    live_bot.handle(message("/buy AMD"))
    assert all(pending(t.home) == [] for t in live_homes)
    assert "No live engine" in live_bot.transport.replies[0]


def _publish(home: Path, as_of: datetime, text: str = "💵 LIVE — snapshot") -> None:
    (home / "live.json").write_text(
        json.dumps({"message": text, "live": {"as_of": as_of.isoformat()}})
    )


def test_live_reads_the_published_snapshot(live_bot, live_homes):
    at = MONDAY
    _publish(live_homes[1].home, at)
    assert live_bot._live(now=at).startswith("💵 LIVE — snapshot")


def test_live_flags_a_stale_snapshot_in_session(live_bot, live_homes):
    _publish(live_homes[1].home, MONDAY)
    text = live_bot._live(now=MONDAY + timedelta(minutes=40))
    assert text.startswith("⚠️ STALE")


def test_live_before_any_snapshot_says_so(live_bot):
    assert "no live snapshot yet" in live_bot._live(now=MONDAY)

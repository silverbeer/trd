"""Green dots in the human brief, `trd engine human dots` and /dots (SB-2302)."""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from trd.cli.app import app
from trd.db.connection import connect
from trd.engine import REGISTRY as STRATEGIES
from trd.notify.bot import CommandBot, EngineTarget
from trd.notify.messages import green_dots_message, human_brief_message
from trd.notify.privacy import guard
from trd.services import EngineService
from trd.services.human import HumanService
from trd.services.human_brief import (
    DOT_FLUSH_SHARE,
    MIN_BREADTH_NAMES,
    GreenDots,
    HumanBriefService,
)

from .conftest import FakeProvider
from .test_bot import ME, FakeTransport, message
from .test_engine import ctx, downtrend, make_bars, seed, uptrend
from .test_engine_live import _filled_position, _live
from .test_engine_outbox import _no_telegram
from .test_green_dot import _dip_then_turn
from .test_human_brief import END, FALLING, make

__all__ = ["_no_telegram"]

D = Decimal
runner = CliRunner()
AFTER_CLOSE = datetime(END.year, END.month, END.day, 17, 0)
MORNING = datetime(END.year, END.month, END.day, 10, 0)


def _dotted() -> list[float]:
    """An uptrend with a dip whose LAST bar is the green dot's bar."""
    closes = _dip_then_turn(uptrend(240))
    bars = make_bars(closes)
    for i in range(len(closes) - 10, len(closes)):
        if STRATEGIES["green_dot"].evaluate(ctx(bars[: i + 1])) is not None:
            return closes[: i + 1]
    raise AssertionError("the synthetic dip never produced a dot")


def _home(conn, provider: FakeProvider, engine: EngineService, sleeve: bool = True) -> None:
    dot = _dotted()
    flat = downtrend(len(dot))
    for symbol, closes in {"DOT": dot, "HELD": dot, "DOWN": flat}.items():
        provider.add_symbol(symbol, price=str(closes[-1]))
        seed(conn, symbol, make(closes))
    seed(conn, "SPY", make(FALLING))
    seed(conn, "^VIX", make([30.0] * len(FALLING)))
    _live(engine, ["DOT", "HELD", "DOWN"])
    if sleeve:
        HumanService(conn, provider).set(MORNING, slots=2, capital=D("10000"))


@pytest.fixture
def engine(conn, provider: FakeProvider) -> EngineService:
    return EngineService(conn, provider)


def test_dots_list_the_names_whose_rule_fired_with_a_slot_plan(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    dots = HumanBriefService(engine).green_dots(END, now=AFTER_CLOSE)
    assert dots.as_of == END and not dots.provisional
    assert (dots.fired, dots.screened) == (2, 3)
    assert {d.symbol for d in dots.dots} == {"DOT", "HELD"}
    dot = next(d for d in dots.dots if d.symbol == "DOT")
    assert dot.stop_price < dot.close < dot.target_price
    assert dot.quantity is not None and abs(dot.quantity * dot.close - D("5000")) < D("0.01")
    assert dot.risk is not None and dot.risk > 0
    assert dot.above_200_pct > 0
    assert "green dot" in dot.reason
    assert dot.owner is None


def test_a_held_name_is_listed_last_and_marked(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    _filled_position(engine, conn, "HELD")
    dots = HumanBriefService(engine).green_dots(END, now=AFTER_CLOSE)
    assert [(d.symbol, d.owner) for d in dots.dots] == [
        ("DOT", None),
        ("HELD", "held by the engine"),
    ]


def test_the_sleeves_percent_exits_set_the_levels(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    HumanService(conn, provider).set(MORNING, stop_pct=D("3"), target_pct=D("3"))
    dot = HumanBriefService(engine).green_dots(END, now=AFTER_CLOSE).dots[0]
    assert dot.stop_price == (dot.close * D("0.97")).quantize(D("0.01"))
    assert dot.target_price == (dot.close * D("1.03")).quantize(D("0.01"))


def test_a_dot_on_a_session_still_trading_is_provisional(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    assert HumanBriefService(engine).green_dots(END, now=MORNING).provisional


def test_dots_on_a_fifth_of_the_names_is_a_flush() -> None:
    n = MIN_BREADTH_NAMES
    assert GreenDots(fired=int(n * DOT_FLUSH_SHARE), screened=n).flush
    assert not GreenDots(fired=int(n * DOT_FLUSH_SHARE) - 1, screened=n).flush
    # Too few names to call it market-wide.
    assert not GreenDots(fired=5, screened=n - 1).flush


def test_the_brief_carries_the_dots_and_its_message_shows_them(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    brief = HumanBriefService(engine).brief(END)
    assert {d.symbol for d in brief.dots.dots} == {"DOT", "HELD"}
    text = human_brief_message(brief)
    assert "Green dots" in text and "<b>DOT</b>" in text
    guard(text)


def test_the_dots_message_says_provisional_and_flush() -> None:
    text = green_dots_message(GreenDots(provisional=True, fired=10, screened=30))
    assert "Provisional" in text
    assert "market-wide" in text
    assert "None fired." in text


def test_cli_dots_json_is_the_whole_model(cli_env, monkeypatch) -> None:
    import os

    conn = connect(Path(os.environ["TRD_HOME"]) / "trd.duckdb")
    try:
        _home(conn, cli_env, EngineService(conn, cli_env))
    finally:
        conn.close()
    result = runner.invoke(app, ["engine", "human", "dots", "--date", END.isoformat(), "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert set(body) == {"message", "sent", "dots"}
    assert body["sent"] is False
    assert {d["symbol"] for d in body["dots"]["dots"]} == {"DOT", "HELD"}
    human = runner.invoke(app, ["engine", "human", "dots", "--date", END.isoformat()])
    assert human.exit_code == 0 and "Green dots" in human.output


def _live_bot(tmp_path: Path) -> tuple[CommandBot, FakeTransport, Path]:
    home = tmp_path / "live"
    home.mkdir()
    (home / "status.json").write_text(json.dumps({"mode": "live"}))
    state = tmp_path / "state"
    state.mkdir()
    transport = FakeTransport()
    bot = CommandBot(
        transport=transport,
        engines=[EngineTarget("live", home)],
        allowed_user_ids={ME},
        state_dir=state,
    )
    return bot, transport, home


def test_bot_dots_reads_the_snapshot_as_plain_text(tmp_path: Path) -> None:
    bot, transport, home = _live_bot(tmp_path)
    snapshot = green_dots_message(GreenDots(fired=0, screened=12))
    (home / "dots.json").write_text(json.dumps({"message": snapshot, "sent": False}))
    bot.handle(message("/dots"))
    reply = transport.sent[-1][1]
    assert "Green dots" in reply and "<b>" not in reply and "&amp;" not in reply


def test_bot_dots_without_a_snapshot_says_so(tmp_path: Path) -> None:
    bot, transport, _ = _live_bot(tmp_path)
    bot.handle(message("/dots"))
    assert "no green dots published yet" in transport.sent[-1][1]

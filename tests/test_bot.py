"""The Telegram command bot: parsing, authorization, the queue, and the drain.

No network: the bot talks to a Transport, and the tests hand it a fake one. That
is the same seam MarketDataProvider uses, and for the same reason.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pytest

from trd.errors import (
    NotifyError,
    NotTradableError,
    ProviderError,
    RateLimitedError,
    SymbolNotFoundError,
)
from trd.models import DailyBar, InstrumentInfo
from trd.notify.bot import (
    BotConfigError,
    CommandBot,
    EngineTarget,
    ParseError,
    allowed_users_from_env,
    engines_from_env,
    format_status,
    parse,
)
from trd.repos import EnginePositionRepo, InstrumentRepo
from trd.services import EngineService
from trd.services.commands import (
    MAX_RATE_LIMITED_ATTEMPTS,
    CommandQueueService,
    QueuedCommand,
    enqueue,
    pending,
)

from .conftest import FakeProvider, mid_session


class FakeTransport:
    """Records what was sent, replays what was queued. Never touches a socket."""

    def __init__(self, batches: list[list[dict[str, Any]]] | None = None) -> None:
        self.batches = batches or []
        self.sent: list[tuple[str, str]] = []
        self.offsets: list[int] = []
        self.menu: list[tuple[str, str]] = []
        self.fail_send = False
        self.answers: list[tuple[str, str | None]] = []
        self.settled: list[tuple[str, str, str]] = []
        self.reactions: list[tuple[str, int, str | None]] = []

    def get_updates(self, offset: int, timeout: int) -> list[dict[str, Any]]:
        self.offsets.append(offset)
        return self.batches.pop(0) if self.batches else []

    def send(self, chat_id: str, text: str) -> None:
        if self.fail_send:
            raise NotifyError("nope")
        self.sent.append((chat_id, text))

    def set_commands(self, commands: list[tuple[str, str]]) -> None:
        self.menu = list(commands)

    def answer_press(self, press_ref: str, text: str | None = None) -> None:
        self.answers.append((press_ref, text))

    def settle_buttons(self, chat_id: str, message_ref: str, label: str) -> None:
        self.settled.append((chat_id, message_ref, label))

    def react(self, chat_id: str, message_id: int, emoji: str | None) -> None:
        if self.fail_send:
            raise NotifyError("nope")
        self.reactions.append((chat_id, message_id, emoji))

    # convenience for assertions
    @property
    def replies(self) -> list[str]:
        return [text for _, text in self.sent]


ME = 4242
OTHER = 9999


def message(text: str, update_id: int = 1, user_id: int = ME, chat_type: str = "private"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": user_id, "is_bot": False, "username": "silverbeer"},
            "chat": {"id": user_id, "type": chat_type},
            "text": text,
        },
    }


@pytest.fixture
def homes(tmp_path: Path) -> list[EngineTarget]:
    targets = [
        EngineTarget("swing", tmp_path / "swing"),
        EngineTarget("day", tmp_path / "day"),
    ]
    for target in targets:
        target.home.mkdir()
    return targets


@pytest.fixture
def bot(homes: list[EngineTarget], tmp_path: Path) -> CommandBot:
    state = tmp_path / "state"
    state.mkdir()
    return CommandBot(
        transport=FakeTransport(),
        engines=homes,
        allowed_user_ids={ME},
        state_dir=state,
    )


# ------------------------------------------------------------------ parsing


def test_add_with_no_engines_named_targets_every_engine(homes):
    command = parse("/add PLTR", homes)
    assert command.kind == "add"
    assert command.symbol == "PLTR"
    assert [e.name for e in command.engines] == ["swing", "day"]


def test_add_can_name_both_engines_explicitly(homes):
    command = parse("/add pltr day swing", homes)
    assert command.symbol == "PLTR"
    assert [e.name for e in command.engines] == ["day", "swing"]


def test_naming_the_same_engine_twice_queues_it_once(homes):
    command = parse("/add PLTR day day", homes)
    assert [e.name for e in command.engines] == ["day"]


def test_unknown_engine_is_rejected_at_parse_time(homes):
    with pytest.raises(ParseError, match="Unknown engine"):
        parse("/add PLTR crypto", homes)


def test_group_style_command_suffix_is_stripped(homes):
    assert parse("/status@trd_engine_bot", homes).kind == "status"


def test_read_commands_work_without_a_slash(homes):
    assert parse("status", homes).kind == "status"
    assert parse("report day", homes).kind == "report"


def test_positions_is_an_alias_for_book(homes):
    assert parse("/positions", homes).kind == "book"


def test_add_without_a_symbol_says_what_to_type(homes):
    with pytest.raises(ParseError, match="needs a symbol"):
        parse("/add", homes)


@pytest.mark.parametrize("bad", ["/add 123", "/add ../../etc/passwd", "/add DROP TABLE"])
def test_symbols_that_are_not_symbols_are_refused(bad, homes):
    with pytest.raises(ParseError):
        parse(bad, homes)


def test_dotted_and_dashed_symbols_are_accepted(homes):
    assert parse("/add BRK.B", homes).symbol == "BRK.B"
    assert parse("/add BTC-USD", homes).symbol == "BTC-USD"


def test_unknown_verb_points_at_help(homes):
    with pytest.raises(ParseError, match="Try /help"):
        parse("/liquidate everything", homes)


# ------------------------------------------------------------ authorization


def test_a_stranger_gets_no_reply_and_nothing_queued(bot, homes):
    bot.handle(message("/add PLTR", user_id=OTHER))
    assert bot.transport.replies == []  # silence, not a refusal
    assert pending(homes[0].home) == []


def test_a_channel_post_is_ignored_even_from_an_allowed_user(bot, homes):
    # The fills channel is one-way. A channel post carries no reliable sender,
    # so there would be nobody to authorize.
    bot.handle(message("/add PLTR", chat_type="channel"))
    assert bot.transport.replies == []
    assert pending(homes[0].home) == []


def test_a_message_with_no_sender_id_is_ignored(bot):
    update = message("/status")
    del update["message"]["from"]["id"]
    bot.handle(update)
    assert bot.transport.replies == []


def test_a_matching_username_does_not_grant_access(bot):
    # Usernames are changeable and re-registerable; only the numeric id counts.
    update = message("/status", user_id=OTHER)
    update["message"]["from"]["username"] = "silverbeer"
    bot.handle(update)
    assert bot.transport.replies == []


def test_the_owner_is_answered(bot):
    bot.handle(message("/help"))
    assert "trd engine bot" in bot.transport.replies[0]


def test_a_bot_with_no_allowlist_refuses_to_start(homes, tmp_path):
    with pytest.raises(BotConfigError, match="unrestricted"):
        CommandBot(FakeTransport(), homes, allowed_user_ids=set(), state_dir=tmp_path)


def test_a_bot_with_no_engines_refuses_to_start(tmp_path):
    with pytest.raises(BotConfigError, match="No engines"):
        CommandBot(FakeTransport(), [], allowed_user_ids={ME}, state_dir=tmp_path)


# -------------------------------------------------------------------- queue


def test_add_queues_one_file_per_named_engine(bot, homes):
    bot.handle(message("/add PLTR day swing", update_id=7))
    for target in homes:
        queued = pending(target.home)
        assert [(c.symbol, c.kind, c.user_id) for c in queued] == [("PLTR", "add", ME)]
    assert "queued" in bot.transport.replies[0]
    assert "day" in bot.transport.replies[0] and "swing" in bot.transport.replies[0]


def test_naming_one_engine_leaves_the_other_alone(bot, homes):
    bot.handle(message("/add PLTR day"))
    assert pending(homes[0].home) == []  # swing
    assert len(pending(homes[1].home)) == 1  # day


def test_queue_replays_in_the_order_the_commands_were_typed(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    # Deliberately out of order, and across the digit-width boundary that a
    # naive lexical sort gets wrong.
    for update_id, symbol in [(11, "CCC"), (2, "AAA"), (100, "DDD"), (9, "BBB")]:
        enqueue(home, update_id=update_id, kind="add", symbol=symbol, user_id=ME)
    assert [c.symbol for c in pending(home)] == ["AAA", "BBB", "CCC", "DDD"]


def test_an_unreadable_queue_file_is_retired_not_retried(tmp_path):
    home = tmp_path / "engine"
    (home / "commands").mkdir(parents=True)
    (home / "commands" / "00000000000000000001.json").write_text("{not json")
    assert pending(home) == []
    # Retired, so it cannot block everything queued behind it on every scan.
    assert not (home / "commands" / "00000000000000000001.json").exists()
    assert (home / "commands" / "done" / "00000000000000000001.json").exists()


def test_a_partly_written_queue_file_is_never_read(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    enqueue(home, update_id=1, kind="add", symbol="AAA", user_id=ME)
    # The write goes through .tmp and renames, so a scan globbing *.json during
    # a write cannot see a half-written document.
    assert list((home / "commands").glob("*.tmp")) == []


# ------------------------------------------------------------------ offset


def test_the_offset_advances_past_handled_updates(bot):
    bot.transport.batches = [[message("/help", update_id=42)]]
    bot.poll_once(timeout=0)
    assert bot.offset() == 43


def test_the_offset_survives_a_restart(homes, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    first = CommandBot(FakeTransport([[message("/help", update_id=7)]]), homes, {ME}, state)
    first.poll_once(timeout=0)

    transport = FakeTransport()
    second = CommandBot(transport, homes, {ME}, state)
    assert second.offset() == 8
    second.poll_once(timeout=0)
    assert transport.offsets == [8]  # asks Telegram only for what is new


def test_a_command_that_blows_up_is_still_acked(bot, monkeypatch):
    """A poison pill must not be redelivered forever — that takes the whole
    channel down, not just the one message."""

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(bot, "run", boom)
    bot.transport.batches = [[message("/status", update_id=5)]]
    with pytest.raises(RuntimeError):
        bot.poll_once(timeout=0)
    assert bot.offset() == 6


def test_a_failed_reply_does_not_lose_the_queued_command(bot, homes):
    bot.transport.fail_send = True
    bot.handle(message("/add PLTR"))
    assert bot.transport.replies == []
    # The queue is the durable record; the chat is not.
    assert len(pending(homes[0].home)) == 1


# ------------------------------------------------------------------- reads


STATUS_JSON = """
{"build": "0.1.9", "account": "TEST-ACCT-AGENT", "timeframe": "1d", "universe": ["AAA", "BBB"],
 "open_positions": 2, "max_positions": 5, "closed_trades": 11,
 "realized": "120.50", "unrealized": "-30.25", "net_pnl": "90.25",
 "committed": "2000.00", "risk_at_stop": "180.00",
 "bars_total": 5200, "bars_last": "2026-08-04", "last_scan": "2026-08-04T15:55:00",
 "warmup_bars": 200, "bar_unit": "day", "short_history": [["CCC", 12]]}
"""


def test_status_reads_the_published_snapshot_not_the_database(bot, homes):
    (homes[0].home / "status.json").write_text(STATUS_JSON)
    bot.handle(message("/status swing"))
    reply = bot.transport.replies[0]
    assert "TEST-ACCT-AGENT" in reply
    assert "realized +120.50" in reply
    assert "NET +90.25" in reply  # all three, never the total alone
    assert "at risk +180.00" in reply
    assert "CCC(12)" in reply  # warns about names that cannot trade yet


def test_status_separates_warming_up_from_not_tradable():
    """SB-1433: six young names breakout already trades read as dead before."""
    rules = {"active": ["breakout"], "short": {"momentum": 201, "pullback": 201}}
    payload = {
        "short_history": [["CBRS", 113], ["XE", 127], ["ZZZ", 9]],
        "short_detail": [
            {"symbol": "CBRS", "bars": 113, **rules},
            {"symbol": "XE", "bars": 127, **rules},
            {"symbol": "ZZZ", "bars": 9, "active": [], "short": {"breakout": 51}},
        ],
    }
    lines = format_status(payload).splitlines()
    assert "⚠ below warm-up, not tradable yet: ZZZ(9)" in lines
    assert "⏳ CBRS(113), XE(127): breakout active · momentum, pullback need 201" in lines


def test_status_before_the_first_scan_says_so(bot):
    bot.handle(message("/status"))
    assert "no snapshot yet" in bot.transport.replies[0]


def test_a_corrupt_snapshot_does_not_crash_the_bot(bot, homes):
    (homes[0].home / "status.json").write_text("{truncated")
    bot.handle(message("/status swing"))
    assert "unreadable" in bot.transport.replies[0]


def test_status_with_no_engine_named_covers_both(bot, homes):
    for target in homes:
        (target.home / "status.json").write_text(STATUS_JSON)
    bot.handle(message("/status"))
    reply = bot.transport.replies[0]
    assert "[swing]" in reply and "[day]" in reply


def test_a_refused_config_is_surfaced_in_status():
    text = format_status({"config_refused": "A day engine on 1d bars.", "universe": []})
    assert "⚠" in text and "refuse" in text


def test_a_halted_engine_says_so_before_anything_else():
    """Positions and P&L look normal on a halted engine; only the halt line says
    it is placing nothing."""
    text = format_status(
        {
            "universe": [],
            "mode": "live",
            "halted": True,
            "halted_by": "max_loss",
            "halted_at": "2026-10-22T11:05:00.123",
            "halt_reason": "loss -21.00 reached max-loss 20.00",
            "open_intents": 1,
            "awaiting_approval": 1,
            "cash_settled": "64.5",
            "stuck_intents": 2,
        }
    )
    first = text.splitlines()[0]
    assert first.startswith("⛔ HALTED (max_loss, since 2026-10-22 11:05)")
    assert "max-loss 20.00" in first
    assert "💵 LIVE · open intents 1 · awaiting approval 1 · settled cash 64.50" in text
    assert "2 stuck intent(s)" in text


def test_a_paper_engine_status_has_no_live_lines():
    text = format_status({"universe": [], "mode": "paper", "halted": False})
    assert "HALTED" not in text and "LIVE" not in text


def test_report_leads_with_expectancy(bot, homes):
    (homes[0].home / "report.json").write_text(
        '[{"strategy": "pullback", "trades": 9, "win_rate": 55.5, "expectancy_r": 0.42}]'
    )
    bot.handle(message("/report swing"))
    reply = bot.transport.replies[0]
    assert reply.index("expectancy") < reply.index("% win")
    assert "+0.42R" in reply


def test_report_with_no_closed_trades_says_so(bot, homes):
    (homes[0].home / "report.json").write_text("[]")
    bot.handle(message("/report swing"))
    assert "no closed trades" in bot.transport.replies[0]


def test_report_counts_trades_closed_by_hand(bot, homes):
    """status.json counts every closed trade; report.json only the strategies'
    own. The difference is manual closes (SB-1741) — not 'no closed trades'."""
    swing, day = homes
    (swing.home / "report.json").write_text("[]")
    (swing.home / "status.json").write_text('{"closed_trades": 2}')
    (day.home / "report.json").write_text(
        '[{"strategy": "pullback", "trades": 3, "win_rate": 66.7, "expectancy_r": 0.2}]'
    )
    (day.home / "status.json").write_text('{"closed_trades": 4}')

    bot.handle(message("/report"))

    reply = bot.transport.replies[0]
    assert "[swing] 2 trade(s) closed by hand — excluded from the scorecard" in reply
    assert "no closed trades" not in reply
    assert "  1 trade(s) closed by hand" in reply  # day: 4 closed, 3 scored


def test_book_sends_the_published_text(bot, homes):
    (homes[0].home / "status.txt").write_text("trd engine — last scan ...\nAAA 10 @ 100")
    bot.handle(message("/book swing"))
    assert "AAA 10 @ 100" in bot.transport.replies[0]


def test_a_long_reply_is_chunked_rather_than_dropped(bot, homes):
    (homes[0].home / "status.txt").write_text("x" * 9000)
    bot.handle(message("/book swing"))
    assert len(bot.transport.sent) == 3
    assert all(len(text) <= 4096 for _, text in bot.transport.sent)


# --------------------------------------------------------------------- env


def test_engines_parse_from_one_env_string():
    targets = engines_from_env({"TRD_BOT_ENGINES": "swing=/a/b, day=/c/d"})
    assert targets == [EngineTarget("swing", Path("/a/b")), EngineTarget("day", Path("/c/d"))]


def test_a_malformed_engine_entry_is_a_startup_error():
    with pytest.raises(BotConfigError, match="name=/path"):
        engines_from_env({"TRD_BOT_ENGINES": "swing"})


def test_a_username_in_the_allowlist_is_rejected():
    with pytest.raises(BotConfigError, match="numeric"):
        allowed_users_from_env({"TRD_BOT_ALLOWED_USER_IDS": "silverbeer"})


def test_allowlist_accepts_commas_or_spaces():
    assert allowed_users_from_env({"TRD_BOT_ALLOWED_USER_IDS": "1, 2 3"}) == {1, 2, 3}


# ------------------------------------------------------- applying the queue


def bars(n: int, base: float = 100.0) -> list[DailyBar]:
    # Ending today, not at a fixed date: backfill_symbol pulls a window measured
    # back from today, so a series anchored in the past lands only partly inside
    # it and the depth these tests assert on would drift with the calendar.
    start = date.today() - timedelta(days=n - 1)
    return [
        DailyBar(
            date=start + timedelta(days=i),
            open=Decimal(str(base + i)),
            high=Decimal(str(base + i + 1)),
            low=Decimal(str(base + i - 1)),
            close=Decimal(str(base + i)),
            volume=1_000_000,
        )
        for i in range(n)
    ]


@pytest.fixture
def queue_env(conn: duckdb.DuckDBPyConnection, provider: FakeProvider, tmp_path: Path):
    provider.add_symbol("AAA", price="100")
    provider.add_bars("AAA", bars(300))
    engine = EngineService(conn, provider)
    engine.init(symbols=["AAA"])
    home = tmp_path / "engine"
    home.mkdir()
    return CommandQueueService(conn, provider), engine, home, provider


def test_applying_an_add_puts_the_symbol_in_the_universe(queue_env):
    service, engine, home, provider = queue_env
    provider.add_symbol("PLTR", price="50")
    provider.add_bars("PLTR", bars(300, base=40))

    enqueue(home, update_id=1, kind="add", symbol="PLTR", user_id=ME)
    applied = service.drain(home)

    assert [a.ok for a in applied] == [True]
    assert "ready to trade" in applied[0].message
    assert "PLTR" in [i.symbol for i in engine.universe()]


def test_a_thin_symbol_is_added_but_reported_as_not_tradable(queue_env):
    """Bar depth is the whole point of confirming an add. A name with 12 bars is
    in the universe and invisible to every rule — silence there reads as a broken
    engine rather than one that is warming up."""
    service, engine, home, provider = queue_env
    provider.add_symbol("THIN", price="10")
    provider.add_bars("THIN", bars(12, base=10))

    enqueue(home, update_id=1, kind="add", symbol="THIN", user_id=ME)
    applied = service.drain(home)

    assert applied[0].ok
    assert "not tradable yet" in applied[0].message.lower()
    assert "THIN" in [i.symbol for i in engine.universe()]


def test_adding_a_symbol_already_in_the_universe_is_not_an_error(queue_env):
    service, _engine, home, _provider = queue_env
    enqueue(home, update_id=1, kind="add", symbol="AAA", user_id=ME)
    applied = service.drain(home)
    assert applied[0].ok
    assert "already" in applied[0].message


def test_an_unknown_symbol_fails_the_command_without_stopping_the_queue(queue_env):
    service, engine, home, provider = queue_env
    provider.add_symbol("GOOD", price="20")
    provider.add_bars("GOOD", bars(300, base=20))

    enqueue(home, update_id=1, kind="add", symbol="NOTREAL", user_id=ME)
    enqueue(home, update_id=2, kind="add", symbol="GOOD", user_id=ME)
    applied = service.drain(home)

    assert [a.ok for a in applied] == [False, True]
    assert "GOOD" in [i.symbol for i in engine.universe()]


def test_removing_a_symbol_leaves_an_open_position_running(queue_env, conn):
    """Dropping a name stops new entries. The trade already on keeps its stop,
    its target and its exit rules — the engine closes it, not the chat."""
    service, engine, home, _provider = queue_env
    # Opened through the repo rather than by waiting for a strategy to fire: what
    # is under test is what removal does to a held name, not which rule bought it.
    account = engine.account()
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    EnginePositionRepo(conn).open(
        account_id=account.id,
        instrument_id=instrument.id,
        signal_id=None,
        strategy="momentum",
        opened_at=datetime.now(),
        entry_price=Decimal("100"),
        quantity=Decimal("10"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        last_bar_date=date.today(),
    )

    enqueue(home, update_id=1, kind="rm", symbol="AAA", user_id=ME)
    applied = service.drain(home)

    assert applied[0].ok
    assert "open position stays" in applied[0].message
    assert "AAA" not in [i.symbol for i in engine.universe()]
    assert "AAA" in {row.instrument.symbol for row in engine.position_rows(open_only=True)}


def test_removing_a_symbol_that_is_not_there_reports_the_failure(queue_env):
    service, _engine, home, _provider = queue_env
    enqueue(home, update_id=1, kind="rm", symbol="ZZZ", user_id=ME)
    applied = service.drain(home)
    assert applied[0].ok is False
    assert "not on watchlist" in applied[0].message


def test_a_drained_command_is_not_applied_twice(queue_env):
    """Telegram retains unacked updates for 24h, so a redelivery is normal.
    Applying one twice is not."""
    service, _engine, home, provider = queue_env
    provider.add_symbol("PLTR", price="50")
    provider.add_bars("PLTR", bars(300, base=40))

    enqueue(home, update_id=1, kind="add", symbol="PLTR", user_id=ME)
    assert len(service.drain(home)) == 1

    enqueue(home, update_id=1, kind="add", symbol="PLTR", user_id=ME)  # redelivered
    assert service.drain(home) == []


def test_a_rate_limited_add_stays_queued_and_says_so_once(queue_env, monkeypatch):
    """Four engines drain in the same minute and ask Yahoo about the same new
    name; the request too many gets a 429. That is "later", not "no" — the
    command stays queued and only its first deferral is worth a message."""
    service, engine, home, provider = queue_env
    provider.add_symbol("SKHY", price="50")
    provider.add_bars("SKHY", bars(300, base=40))
    real = provider.get_info
    limited = {"on": True}

    def get_info(symbol: str):
        if limited["on"]:
            raise RateLimitedError(f"Info fetch failed for {symbol}: Too Many Requests")
        return real(symbol)

    monkeypatch.setattr(provider, "get_info", get_info)
    enqueue(home, update_id=7, kind="add", symbol="SKHY", user_id=ME)

    first = service.drain(home)
    assert [(a.ok, a.deferred, a.announce) for a in first] == [(False, True, True)]
    assert "Still queued" in first[0].message
    assert [c.attempts for c in pending(home)] == [1]

    second = service.drain(home)
    assert [(a.deferred, a.announce) for a in second] == [(True, False)]
    assert "SKHY" not in [i.symbol for i in engine.universe()]

    limited["on"] = False
    third = service.drain(home)
    assert [a.ok for a in third] == [True]
    assert "SKHY" in [i.symbol for i in engine.universe()]
    assert pending(home) == []


def test_a_rate_limit_that_never_lifts_is_reported_failed(queue_env, monkeypatch):
    service, _, home, provider = queue_env

    def get_info(symbol: str):
        raise RateLimitedError(f"Info fetch failed for {symbol}: Too Many Requests")

    monkeypatch.setattr(provider, "get_info", get_info)
    enqueue(home, update_id=8, kind="add", symbol="SKHY", user_id=ME)
    results = [service.drain(home)[0] for _ in range(MAX_RATE_LIMITED_ATTEMPTS)]

    assert all(r.deferred for r in results[:-1])
    assert not results[-1].deferred and results[-1].announce
    assert "gave up" in results[-1].message
    assert pending(home) == []


def test_the_provider_keeps_a_429_distinct() -> None:
    from yfinance.exceptions import YFRateLimitError

    from trd.providers.yf import _failed

    assert isinstance(_failed("Info fetch", "SKHY", YFRateLimitError()), RateLimitedError)
    assert isinstance(_failed("Info fetch", "X", Exception("Too Many Requests")), RateLimitedError)
    plain = _failed("Info fetch", "X", Exception("connection reset"))
    assert isinstance(plain, ProviderError) and not isinstance(plain, RateLimitedError)


def test_an_empty_queue_drains_to_nothing(queue_env):
    service, _engine, home, _provider = queue_env
    assert service.drain(home) == []


def test_queued_commands_round_trip_through_json(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    path = enqueue(home, update_id=5, kind="add", symbol="pltr", user_id=ME)
    loaded = QueuedCommand.model_validate_json(path.read_text())
    assert loaded.symbol == "PLTR"  # normalized on the way in
    assert loaded.user_id == ME


# ------------------------------------------------- SB-796: the same path from the CLI


def test_the_cli_add_uses_the_same_path_as_the_queue(queue_env):
    """`trd engine add` calls the very method the bot's /add drains, so chat and
    terminal cannot drift. Two implementations of "add a name to the universe"
    would, and the one that drifts is the one nobody runs interactively."""
    service, engine, _home, provider = queue_env
    provider.add_symbol("VRT", price="120")
    provider.add_bars("VRT", bars(300, base=100))

    message = service.add("VRT")

    assert "ready to trade" in message
    assert "VRT" in [i.symbol for i in engine.universe()]


def test_the_cli_add_reports_a_name_that_is_not_tradable_yet(queue_env):
    """The reason this is a command and not `watch add` plus a sync: depth
    against the engine's warmup is the answer the caller actually needs."""
    service, engine, _home, provider = queue_env
    provider.add_symbol("THIN", price="10")
    provider.add_bars("THIN", bars(12, base=10))

    message = service.add("THIN")

    assert "not tradable yet" in message.lower()
    assert "THIN" in [i.symbol for i in engine.universe()]


def test_the_cli_rm_leaves_an_open_position_alone(queue_env):
    """Dropping a name stops new entries. The trade already on keeps its stop,
    its target and its exit rules, and closes on the rules that opened it."""
    service, engine, _home, _provider = queue_env
    engine.scan(at=mid_session(), paper=True)
    account = engine.account()
    held = {i.symbol for _, i in engine.positions.list_open(account.id)}

    message = service.remove("AAA")

    assert "removed AAA" in message
    assert "AAA" not in [i.symbol for i in engine.universe()]
    if "AAA" in held:
        assert "open position stays" in message
        still = {i.symbol for _, i in engine.positions.list_open(account.id)}
        assert "AAA" in still


def test_an_index_cannot_be_added_to_an_engine_universe(queue_env):
    """SB-804. ^VIX has real OHLC and an 8% daily range, and `pullback` and
    `macd_cross` read no volume — so an index in the universe is a paper position
    in something with no shares, stopped at 2 x the ATR of a mean-reverting
    index, folded into the scorecard beside real trades."""
    service, engine, _home, provider = queue_env
    provider.add_symbol("^VIX", price="15.91", tradable=False)
    provider.add_bars("^VIX", bars(300, base=15))

    with pytest.raises(NotTradableError) as caught:
        service.add("^VIX")

    assert "no shares to own" in str(caught.value)
    assert "^VIX" not in [i.symbol for i in engine.universe()]


def test_an_index_already_in_a_universe_is_skipped_not_fatal(queue_env):
    """A universe assembled before the refusal existed still has one in it, and a
    scan is not the place to start failing."""
    service, engine, _home, provider = queue_env
    provider.add_symbol("^VIX", price="15.91", tradable=False)
    provider.add_bars("^VIX", bars(300, base=15))
    # Straight past `add`, the way an older database would already look.
    service.watchlists.add("^VIX", engine.config().watchlist)

    assert "^VIX" not in [i.symbol for i in engine.universe()]
    engine.scan(at=mid_session(), paper=True)  # must not raise


# ------------------------------------- SB-806: the three silences that cost a setup


def test_a_failed_reply_says_so_in_the_log(bot, capsys):
    """A reply that will not send must not stop the bot — the command already
    succeeded and the queue is the durable record. It must not vanish either:
    silence there is indistinguishable from a message that never arrived, which
    is what turned a bot setup into an afternoon of reading offset counters."""
    bot.transport.fail_send = True

    bot.handle(message("status"))

    logged = capsys.readouterr().out
    assert "reply to chat" in logged
    assert "nope" in logged  # the transport's reason, carried through


def test_a_group_message_from_the_owner_is_named_in_the_log(bot, capsys):
    """The most likely first-use mistake, and it looks exactly like a dead bot."""
    bot.handle(message("status", chat_type="group"))

    logged = capsys.readouterr().out
    assert "ignored a group message from an authorized user" in logged
    assert "private chat" in logged
    assert bot.transport.replies == []  # still dropped, not answered


def test_a_group_message_from_a_stranger_logs_nothing(bot, capsys):
    """A refusal — or a log line anyone can fill — tells a scanner the bot is live
    and worth working on."""
    bot.handle(message("status", user_id=OTHER, chat_type="group"))

    assert capsys.readouterr().out == ""
    assert bot.transport.replies == []


def test_two_engines_sharing_one_home_refuse_to_start(tmp_path: Path):
    """From inside the bot this is indistinguishable from a correct setup — both
    homes report "ok" — and what it actually does is lose writes: a two-engine
    /add names both queue files by update_id, so one overwrites the other.

    Shipped exactly that way on 2026-08-21 via a sed bug in the deploy script.
    """
    home = tmp_path / "shared"
    home.mkdir()
    with pytest.raises(BotConfigError) as caught:
        CommandBot(
            transport=FakeTransport(),
            engines=[
                EngineTarget("swing", home),
                # The same directory by a different spelling — resolve() is what
                # makes these one home rather than two.
                EngineTarget("day", home / ".." / "shared"),
            ],
            allowed_user_ids={ME},
            state_dir=home,
        )
    detail = str(caught.value)
    assert "swing and day" in detail
    assert "loses commands" in detail


# ---------------------------------- SB-837: a typo should come back in seconds


def _verifier(known: dict[str, str]):
    """Stands in for the provider: resolves a ticker to a name, or fails the way
    the real one does."""

    def verify(symbol: str) -> InstrumentInfo:
        if symbol not in known:
            raise SymbolNotFoundError(f"Symbol {symbol} not found")
        return InstrumentInfo(symbol=symbol, name=known[symbol])

    return verify


def _bot_with(homes, tmp_path, verify):
    state = tmp_path / "state2"
    state.mkdir(exist_ok=True)
    return CommandBot(
        transport=FakeTransport(),
        engines=homes,
        allowed_user_ids={ME},
        state_dir=state,
        verify_symbol=verify,
    )


def test_an_unknown_symbol_is_refused_and_nothing_is_queued(homes, tmp_path):
    """`/add FISERV` used to answer "queued" and be corrected by the engine at
    09:30 the next morning — sixteen hours after the ticker left your head."""
    bot = _bot_with(homes, tmp_path, _verifier({"INTC": "Intel Corporation"}))

    bot.handle(message("/add FISERV"))

    assert "no such symbol" in bot.transport.replies[0]
    assert "try again" in bot.transport.replies[0]
    for engine in homes:
        assert pending(engine.home) == []  # nothing written anywhere


def test_a_known_symbol_is_queued_and_named(homes, tmp_path):
    bot = _bot_with(homes, tmp_path, _verifier({"INTC": "Intel Corporation"}))

    bot.handle(message("/add INTC"))

    reply = bot.transport.replies[0]
    assert "queued: add INTC (Intel Corporation)" in reply
    assert [c.symbol for c in pending(homes[0].home)] == ["INTC"]
    # Every engine's queue carries the profile, so no drain asks again (SB-1510).
    for engine in homes:
        [queued] = pending(engine.home)
        assert queued.info is not None and queued.info.name == "Intel Corporation"


def test_a_provider_outage_still_queues_and_says_so(homes, tmp_path, capsys):
    """Could not ask is not the same as an answer of no. A network blip must not
    block a legitimate add."""

    def unreachable(symbol: str) -> InstrumentInfo:
        raise ProviderError("Info fetch failed for INTC: connection reset")

    bot = _bot_with(homes, tmp_path, unreachable)
    bot.handle(message("/add INTC"))

    assert "queued: add INTC" in bot.transport.replies[0]
    assert [c.symbol for c in pending(homes[0].home)] == ["INTC"]
    assert "could not verify INTC" in capsys.readouterr().out


def test_a_removal_is_never_verified(homes, tmp_path):
    """Dropping a delisted name is exactly when the provider will not resolve it,
    and refusing there would trap the name in the universe."""
    bot = _bot_with(homes, tmp_path, _verifier({}))  # nothing resolves

    bot.handle(message("/rm DELISTED"))

    assert "queued: remove DELISTED" in bot.transport.replies[0]
    assert [c.symbol for c in pending(homes[0].home)] == ["DELISTED"]


def test_the_timing_sentence_matches_the_clock():
    from trd.notify.bot import _when_applied

    session = datetime(2026, 8, 26, 11, 0)  # Wednesday, mid-session
    evening = datetime(2026, 8, 25, 17, 23)  # when /add FISERV was actually sent
    weekend = datetime(2026, 8, 22, 11, 0)  # Saturday

    assert "next scan" in _when_applied(session)
    assert "next session open" in _when_applied(evening)
    assert "next session open" in _when_applied(weekend)

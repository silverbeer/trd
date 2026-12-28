import json
from datetime import datetime
from decimal import Decimal

import httpx
import pytest

from tests.conftest import capture_telegram
from trd.errors import NotifyError
from trd.notify import close_message, open_message, scan_messages
from trd.notify.telegram import (
    TelegramNotifier,
    alert_notifier_from_env,
    from_env,
    label_from_env,
)
from trd.services.engine import ScanFill, ScanResult, ScanSignal, scan_events


def _result(**overrides) -> ScanResult:
    base = ScanResult(
        run_id=7,
        at=datetime(2026, 7, 28, 10, 30),
        paper=True,
        scanned=10,
        open_positions=1,
        capacity=4,
    )
    return base.model_copy(update=overrides)


OPEN_FILL = ScanFill(
    symbol="GOOGL",
    strategy="pullback",
    quantity=Decimal("3"),
    price=Decimal("326.56"),
    reason="RSI bottomed at 31 and has turned up to 37",
)
CLOSE_FILL = ScanFill(
    symbol="GOOGL",
    strategy="pullback",
    quantity=Decimal("3"),
    price=Decimal("300.00"),
    reason="hit the stop at 303.90 — thesis broke",
    rule="stop",
    pnl=Decimal("-79.68"),
    r_multiple=Decimal("-1.05"),
    entry_price=Decimal("326.56"),
    opened_at=datetime(2026, 7, 28, 9, 45),
    closed_at=datetime(2026, 7, 28, 11, 59),
    stop_price=Decimal("303.90"),
    target_price=Decimal("371.88"),
    risk_per_share=Decimal("22.66"),
    planned_1r=Decimal("67.98"),
    setup="RSI bottomed at 31 and has turned up to 37",
    trigger_price=Decimal("303.90"),
)
# An exit with no level to slip against — the case the Execution section drops.
INDICATOR_FILL = CLOSE_FILL.model_copy(
    update={
        "rule": "indicator",
        "reason": "closed below the 20-session average",
        "trigger_price": None,
    }
)


# ------------------------------------------------------------------- ndjson


def test_scan_events_are_one_flat_dict_each():
    events = scan_events(_result(opened=[OPEN_FILL], closed=[CLOSE_FILL]))
    kinds = [e["ev"] for e in events]
    assert kinds == ["close", "open", "scan"]  # closes first, summary last
    for event in events:
        # Every event must survive a JSON round trip — it is a log line.
        assert json.loads(json.dumps(event)) == event


def test_scan_event_summary_counts_everything():
    result = _result(opened=[OPEN_FILL], closed=[CLOSE_FILL], skipped=["AAA: no history"])
    summary = scan_events(result)[-1]
    assert summary["ev"] == "scan"
    assert summary["run_id"] == 7
    assert summary["opened"] == 1
    assert summary["closed"] == 1
    assert summary["skipped"] == 1
    assert summary["open_positions"] == 1


def test_scan_event_numbers_are_numeric_not_strings():
    """Grafana has to be able to graph these without a parse step."""
    event = scan_events(_result(closed=[CLOSE_FILL]))[0]
    assert isinstance(event["price"], float)
    assert isinstance(event["pnl"], float)
    assert isinstance(event["r_multiple"], float)
    assert event["pnl"] == pytest.approx(-79.68)


def test_a_quiet_scan_still_emits_its_summary():
    events = scan_events(_result())
    assert [e["ev"] for e in events] == ["scan"]


# ----------------------------------------------------------------- messages


def test_open_message_names_the_trade_and_the_why():
    text = open_message(OPEN_FILL)
    # 🛒, never green: green means money made (SB-2336).
    assert text.startswith("🛒 BUY GOOGL · $979.68")
    assert "3 sh @ 326.56" in text
    # The registry's display name, not the dict key it is stored under.
    assert "Pullback" in text
    assert "pullback" not in text
    # Labelled, so "why is this on" is answered rather than implied.
    assert "📈 Why: RSI bottomed" in text


def test_a_close_answers_both_why_questions_separately():
    """They have different answers and a reader wants one or the other: what put
    this trade on, and what took it off."""
    text = close_message(CLOSE_FILL)
    assert "📈 Bought · Pullback: RSI bottomed at 31" in text
    assert "📤 Sold · Stop Loss: hit the stop at 303.90" in text
    # Ordered bought-then-sold, matching the trade.
    assert text.index("📈 Bought") < text.index("📤 Sold")


def test_close_message_leads_with_the_outcome():
    """ "SELL" is true of every exit and says nothing. The outcome is what a reader
    is scanning for."""
    text = close_message(CLOSE_FILL)
    head, story = text.splitlines()[:2]
    # Red or green, and by how much, in the first line (SB-2336):
    # dollars, return on the entry (300 / 326.56 - 1 = -8.1%), R.
    assert head == "🔴 GOOGL -$79.68 · -8.1% · -1.05R"
    assert story == "STOPPED OUT · held 2h 14m · 326.56 → 300.00"


def test_close_message_carries_the_whole_trade():
    text = close_message(CLOSE_FILL)
    assert "Entry: 326.56" in text
    assert "Exit: 300.00" in text
    assert "held 2h 14m" in text
    assert "Plan: stop 303.90 · target 371.88" in text
    assert "Risk: 22.66/share · 1R 67.98" in text
    assert "RSI bottomed" in text


def test_planned_1r_and_realized_r_are_not_conflated():
    """One is what was put at risk, the other what came back in those units.
    Reading them as the same number is how a losing rule looks fine."""
    text = close_message(CLOSE_FILL)
    assert "1R 67.98" in text  # planned, in dollars
    assert "· -1.05R" in text.splitlines()[0]  # realized, in R
    assert "1R -1.05" not in text


def test_a_stop_out_separates_the_trigger_from_the_fill():
    """The stop said 303.90 and the trade left at 300.00. A message that shows one
    number cannot tell you the rule worked and the execution did not."""
    text = close_message(CLOSE_FILL)
    assert "Level: 303.90" in text
    assert "Fill: 300.00" in text
    assert "Slippage: -3.90/share (-11.70)" in text


def test_an_exit_with_no_level_has_no_execution_section():
    """An indicator exit names no price, so there is nothing to have slipped
    against. Printing dashes there reads as broken rather than inapplicable."""
    text = close_message(INDICATOR_FILL)
    assert "Execution" not in text
    assert "Slippage" not in text
    assert "THESIS BROKEN" in text


def test_an_entry_states_what_it_risks_before_it_risks_it():
    fill = OPEN_FILL.model_copy(
        update={
            "stop_price": Decimal("303.90"),
            "target_price": Decimal("371.88"),
            "risk_per_share": Decimal("22.66"),
            "planned_1r": Decimal("67.98"),
        }
    )
    text = open_message(fill)
    assert "BUY GOOGL" in text
    # As distances from the price, so "how far to the stop" is read, not worked out.
    assert "🛑 Stop 303.90 (-6.9%) · 🎯 Target 371.88 (+13.9%)" in text
    assert "Risk 22.66/share · 1R 67.98" in text


def test_a_fill_with_no_lifecycle_still_renders():
    """Older stored results, and any fill built without a position behind it."""
    bare = ScanFill(
        symbol="AAA",
        strategy="momentum",
        quantity=Decimal("1"),
        price=Decimal("10"),
        reason="x",
        rule="time",
    )
    text = close_message(bare)
    # No P&L known: white, not a colour that claims a result.
    assert text.splitlines()[:2] == ["⚪ AAA", "TIME EXIT"]
    assert "—" not in text  # no dash-padded rows


def test_only_fills_are_pushed():
    """Signals the engine declined stay in the log — pushing them would train you
    to ignore the channel."""
    seen_but_declined = ScanSignal(
        symbol="AAPL", strategy="momentum", score=0.5, reason="x", price=Decimal("100")
    )
    assert scan_messages(_result(signals=[seen_but_declined])) == []


def test_closes_are_reported_before_opens():
    messages = scan_messages(_result(opened=[OPEN_FILL], closed=[CLOSE_FILL]))
    assert len(messages) == 2
    assert messages[0].startswith("🔴")  # the loss closed
    assert messages[1].startswith("🛒")


# -------------------------------------------------------------- engine label


def test_messages_name_the_engine_that_sent_them():
    """Two engines share one chat and MSFT sits in both universes — without the
    label a fill can't say whether it will be held overnight."""
    messages = scan_messages(_result(opened=[OPEN_FILL], closed=[CLOSE_FILL]), label="trd-day")
    assert all(m.startswith("[trd-day] ") for m in messages)
    assert "BUY GOOGL" in messages[1]  # the label prefixes, it doesn't replace


def test_label_falls_back_to_the_rule_set():
    """A flat_at_minute is what makes an engine a day engine; everything else
    carries overnight. So the label is right with no configuration at all."""
    assert label_from_env({"flat_at_minute": 1555.0}, env={}) == "day"
    assert label_from_env({"flat_at_minute": 0.0}, env={}) == "swing"
    assert label_from_env(None, env={}) == "swing"


def test_explicit_label_wins_over_the_fallback():
    env = {"TRD_ENGINE_LABEL": "trd-day"}
    assert label_from_env({"flat_at_minute": 0.0}, env=env) == "trd-day"
    assert label_from_env({}, env={"TRD_ENGINE_LABEL": "  "}) == "swing"  # blank is unset


# ----------------------------------------------------------------- telegram


def test_from_env_returns_none_when_unconfigured():
    assert from_env({}) is None
    assert from_env({"TELEGRAM_BOT_TOKEN": "abc"}) is None  # chat id missing
    assert from_env({"TELEGRAM_CHAT_ID": "123"}) is None  # token missing
    assert from_env({"TELEGRAM_BOT_TOKEN": "  ", "TELEGRAM_CHAT_ID": "123"}) is None


def test_from_env_builds_a_notifier_when_both_are_set():
    notifier = from_env({"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "-100"})
    assert isinstance(notifier, TelegramNotifier)
    assert notifier.chat_id == "-100"


def test_send_posts_json_to_the_bot_api(monkeypatch):
    """No network: the sb-notify Telegram sink's request is captured (SB-2324)."""
    sent: list[dict] = []
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("trd.notify.telegram._TRANSPORT", httpx.MockTransport(handler))
    TelegramNotifier("tok", "-100").send("hello 50% (x) — ok")

    assert urls == ["https://api.telegram.org/bottok/sendMessage"]
    assert sent[0]["chat_id"] == "-100"
    assert sent[0]["text"] == "hello 50% (x) — ok"
    assert "parse_mode" not in sent[0]  # plain text — reasons contain % and —
    assert sent[0]["disable_web_page_preview"] is True


def test_html_send_uses_telegram_html(monkeypatch):
    sent = capture_telegram(monkeypatch, [])
    TelegramNotifier("tok", "-100").send("<b>LIVE</b> worth $1", html=True)
    assert sent[0]["parse_mode"] == "HTML"
    assert sent[0]["text"] == "<b>LIVE</b> worth $1"


def test_network_failure_raises_notify_error(monkeypatch):
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr("trd.notify.telegram._TRANSPORT", httpx.MockTransport(boom))
    with pytest.raises(NotifyError, match="Telegram rejected the message"):
        TelegramNotifier("tok", "-100").send("hello")


def test_http_error_never_leaks_the_token(monkeypatch):
    monkeypatch.setattr(
        "trd.notify.telegram._TRANSPORT",
        httpx.MockTransport(lambda request: httpx.Response(401, json={"ok": False})),
    )
    with pytest.raises(NotifyError) as exc:
        TelegramNotifier("supersecrettoken", "-100").send("hello")
    assert "supersecrettoken" not in str(exc.value)
    assert "401" in str(exc.value)


def test_routed_send_hands_sb_notify_an_event(monkeypatch):
    """TRD_NOTIFY_CONFIG set: an sb-notify event, routed by kind and audience."""
    from sb_notify import NotifyResult, NotifyStatus

    seen = {}

    def fake_notify(event, config, dedupe):
        seen.update(event=event, config=config, dedupe=dedupe)
        return NotifyResult(NotifyStatus.DELIVERED)

    monkeypatch.setattr("trd.notify.telegram.notify", fake_notify)
    env = {
        "TELEGRAM_BOT_TOKEN": "tok",
        "TRD_LIVE_ALERT_CHAT_ID": "42",
        "TRD_NOTIFY_CONFIG": "/etc/trd/notify.toml",
    }
    notifier = alert_notifier_from_env(env=env, kind="trd.approval")
    assert notifier is not None
    notifier.send("<b>Approve</b> NFLX", html=True)

    event = seen["event"]
    assert seen["config"] == "/etc/trd/notify.toml" and seen["dedupe"] is False
    assert (event.source, event.kind, event.title) == ("trd", "trd.approval", "Approve NFLX")
    assert dict(event.tags) == {"audience": "private"}
    assert event.message == "<b>Approve</b> NFLX" and event.message_format == "html"


@pytest.mark.parametrize(
    ("status", "error"),
    [
        ("unrouted", "no route in TRD_NOTIFY_CONFIG for kind trd.message"),
        ("failed", "sb-notify could not send: telegram send failed"),
    ],
)
def test_routed_send_that_delivers_nothing_raises(monkeypatch, status, error):
    from sb_notify import NotifyResult, NotifyStatus, SinkOutcome

    outcome = SinkOutcome("tg", "telegram", False, 1, error="telegram send failed: HTTP 500")
    result = NotifyResult(NotifyStatus(status), (outcome,) if status == "failed" else ())
    monkeypatch.setattr("trd.notify.telegram.notify", lambda *a, **k: result)
    env = {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "-1", "TRD_NOTIFY_CONFIG": "x.toml"}
    with pytest.raises(NotifyError, match=error):
        notifier = from_env(env)
        assert notifier is not None
        notifier.send("hello")


@pytest.mark.parametrize("status", ["held", "suppressed"])
def test_routed_held_or_suppressed_is_not_an_error(monkeypatch, status):
    from sb_notify import NotifyResult, NotifyStatus

    monkeypatch.setattr(
        "trd.notify.telegram.notify", lambda *a, **k: NotifyResult(NotifyStatus(status))
    )
    env = {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "-1", "TRD_NOTIFY_CONFIG": "x.toml"}
    notifier = from_env(env)
    assert notifier is not None
    notifier.send("hello")


def test_a_reply_is_never_routed(monkeypatch):
    """A bot reply goes back to whoever typed, whatever the routing file says."""
    monkeypatch.setattr("trd.notify.telegram.notify", lambda *a, **k: pytest.fail("routed"))
    monkeypatch.setenv("TRD_NOTIFY_CONFIG", "x.toml")
    sent = capture_telegram(monkeypatch, [])
    TelegramNotifier("tok", "7", audience="private", kind="trd.reply", routed=False).send("ok")
    assert sent[0]["chat_id"] == "7"


def test_title_is_the_first_plain_line():
    from trd.notify.telegram import title_of

    assert title_of("\n  <b>LIVE</b>  worth\nmore", html=True) == "LIVE worth"
    assert title_of("x" * 300).endswith("…") and len(title_of("x" * 300)) == 120
    assert title_of("   ") == "trd"


def test_a_multi_day_hold_shows_both_dates():
    """A swing trade's "when" is the part that lets you go and look at the chart.
    "Held: 8d 23h" gives the span and not the sessions."""
    swing = CLOSE_FILL.model_copy(
        update={
            "opened_at": datetime(2026, 8, 11, 10, 0),
            "closed_at": datetime(2026, 8, 20, 9, 31),
        }
    )
    text = close_message(swing)
    assert "Entry: 326.56 · Aug 11, 10:00" in text
    assert "Exit: 300.00 · Aug 20, 09:31" in text
    assert "held 8d 23h" in text


def test_a_same_session_trade_does_not_repeat_the_date():
    """Noise on a day trade, and its absence is what makes a multi-day hold
    visible at a glance."""
    text = close_message(CLOSE_FILL)  # opened and closed 2026-07-28
    assert "Entry: 326.56 · Jul 28, 09:45" in text
    assert "Exit: 300.00 · 11:59" in text
    assert text.count("Jul 28") == 1


def test_a_fill_with_no_timestamps_still_shows_its_prices():
    bare = CLOSE_FILL.model_copy(update={"opened_at": None, "closed_at": None})
    text = close_message(bare)
    assert "Entry: 326.56" in text
    assert "Exit: 300.00" in text
    assert "Held" not in text


def test_the_example_routing_file_keeps_private_messages_private():
    """deploy/notify.example.toml: private to the alert chat only, the rest to
    the channel. A shared channel receiving a call to action on real money is
    the failure this guards."""
    from pathlib import Path

    from sb_notify import Event, load_config

    config = load_config(Path(__file__).parents[1] / "deploy" / "notify.example.toml")

    def sinks(audience: str, kind: str = "trd.approval") -> tuple[str, ...]:
        tags = {"audience": audience}
        return config.resolve(Event(source="trd", title="t", kind=kind, tags=tags))

    assert sinks("private") == ("telegram-private",)
    assert sinks("private", "trd.prep") == ("telegram-private",)
    assert sinks("channel", "trd.fill") == ("telegram-channel",)


def test_a_win_is_green_with_its_dollars_percent_and_r():
    """SB-2336: the first line says green or red and by how much."""
    win = CLOSE_FILL.model_copy(
        update={
            "rule": "target",
            "price": Decimal("371.88"),
            "pnl": Decimal("135.96"),
            "r_multiple": Decimal("2.00"),
            "trigger_price": None,
        }
    )
    head, story = close_message(win, "swing").splitlines()[:2]
    assert head == "[swing] 🟢 GOOGL +$135.96 · +13.9% · +2.00R"
    assert story.startswith("TARGET HIT · held 2h 14m")


def test_a_flat_exit_is_white():
    flat = CLOSE_FILL.model_copy(update={"price": Decimal("326.56"), "pnl": Decimal("0")})
    assert close_message(flat).startswith("⚪ GOOGL +$0.00 · +0.0%")

"""The Sunday brief's green dots: overnight vs the open, near dots (SB-2329)."""

from datetime import date, datetime
from decimal import Decimal

from typer.testing import CliRunner

from trd.engine import REGISTRY as STRATEGIES
from trd.engine.strategies import NEAR_DOT_GAP, green_dot_setup
from trd.notify.messages import weekend_dots_message
from trd.notify.privacy import guard
from trd.services.human_brief import (
    GreenDot,
    GreenDots,
    HumanBriefService,
    NearDot,
    SleeveState,
    WeekendDots,
    overnight_fit,
)

from .test_engine import ctx, make_bars, uptrend
from .test_green_dot import _dip_then_turn
from .test_green_dots import AFTER_CLOSE, _home, engine
from .test_human_brief import END
from .test_sunday_prep import prep_provider

__all__ = ["engine", "prep_provider"]

D = Decimal


# ------------------------------------------------------------ overnight fit


def test_one_slot_buys_whole_shares_at_the_after_hours_limit() -> None:
    fit = overnight_fit(D("10.00"), D("31.00"))
    assert fit.limit == D("10.05")  # the quote plus 0.5%, rounded up to the cent
    assert fit.shares == 3
    assert fit.cost == D("30.15")


def test_a_share_dearer_than_a_slot_buys_nothing() -> None:
    fit = overnight_fit(D("90.39"), D("31.00"))
    assert fit.shares == 0
    assert fit.cost == fit.limit == D("90.85")


# ------------------------------------------------------------ near dots


def test_a_near_dot_is_one_cross_short_of_the_dot() -> None:
    # The dip bottoms at bar 245 (fast 5.0, slow 7.8, still falling); a small
    # uptick turns the fast line up without crossing the slow.
    closes = _dip_then_turn(uptrend(240))[:246]
    falling = make_bars(closes)
    assert green_dot_setup(ctx(falling)) is None  # below the slow, but not rising
    rising = make_bars([*closes, closes[-1] * 1.004])
    hit = green_dot_setup(ctx(rising))
    assert hit is not None
    price, sma200, fast, slow = hit
    assert fast <= slow and slow - fast <= NEAR_DOT_GAP and price > sma200
    assert STRATEGIES["green_dot"].evaluate(ctx(rising)) is None  # not a dot yet


def test_the_bar_that_fires_is_not_a_near_dot() -> None:
    closes = _dip_then_turn(uptrend(240))[:247]
    bars = make_bars(closes)
    assert STRATEGIES["green_dot"].evaluate(ctx(bars)) is not None
    assert green_dot_setup(ctx(bars)) is None


# ------------------------------------------------------------ service


def test_weekend_dots_price_each_dot_for_tonight_and_the_open(conn, provider, engine) -> None:
    _home(conn, provider, engine)
    w = HumanBriefService(engine).weekend_dots(END, now=AFTER_CLOSE)
    assert w.dots.fired == 2
    assert w.sleeve.configured and w.sleeve.size == D("5000")
    assert w.session_opens is not None and w.overnight_opens is not None
    assert w.overnight_opens.hour == 20
    assert w.overnight_opens.date() < w.session_opens.date()
    dot = next(d for d in w.dots.dots if d.symbol == "DOT")
    fit = w.overnight["DOT"]
    assert fit.shares == int(D("5000") // fit.limit) and fit.shares > 0
    assert dot.quantity is not None  # Monday: fractional, a whole slot
    assert w.under_slot_count >= 2


def test_without_a_sleeve_nothing_is_priced(conn, provider, engine) -> None:
    _home(conn, provider, engine, sleeve=False)
    w = HumanBriefService(engine).weekend_dots(END, now=AFTER_CLOSE)
    assert not w.sleeve.configured
    assert w.overnight == {} and w.under_slot_count == 0


# ------------------------------------------------------------ message


def _weekend(**kwargs) -> WeekendDots:
    dot = GreenDot(
        symbol="ACME",
        close=D("20.00"),
        above_200_pct=D("8.0"),
        reason="r",
        score=0.6,
        stop_price=D("19.40"),
        target_price=D("20.60"),
        quantity=D("1.55"),
        risk=D("0.93"),
    )
    near = NearDot(
        symbol="BIGCO", close=D("90.39"), above_200_pct=D("5"), fast=17.0, slow=18.1, gap=1.1
    )
    base = {
        "dots": GreenDots(as_of=date(2026, 12, 24), dots=[dot], fired=1, screened=200),
        "near": [near],
        "near_found": 1,
        "sleeve": SleeveState(
            configured=True, slots=5, used=4, size=D("31.00"), buying_power=D("31.50")
        ),
        "overnight_opens": datetime(2026, 12, 27, 20, 0),
        "session_opens": datetime(2026, 12, 28, 9, 30),
        "overnight": {
            "ACME": overnight_fit(D("20.00"), D("31.00")),
            "BIGCO": overnight_fit(D("90.39"), D("31.00")),
        },
        "under_slot": ["ACME"],
        "under_slot_count": 1,
    }
    base.update(kwargs)
    return WeekendDots(**base)


def test_the_message_splits_overnight_and_the_open() -> None:
    text = weekend_dots_message(_weekend())
    assert text.startswith("<b>🎯 Green dots · your picks</b>")
    assert "🌙 <b>Overnight · Sun 8 PM ET</b>" in text
    assert "Whole shares only" in text
    assert "• <b>ACME</b> 🌙 1 sh @ ≤$20.10 = $20.10 ✅" in text
    assert "☀️ <b>Monday open · 9:30 AM ET</b>" in text
    assert "Fractional shares" in text
    assert "🟢 <b>ACME</b> 20.00" in text and "1.55 sh" in text
    assert "👀 <b>Near dots</b>" in text and "<b>BIGCO</b>" in text
    assert "🌙 1 sh $90.85 ✗ over a slot" in text
    assert text.count("<hr>") == 5
    assert "No free slot" not in text
    guard(text)


def test_a_full_sleeve_says_no_buy_can_happen() -> None:
    sleeve = SleeveState(configured=True, slots=5, used=5, size=D("31.00"), buying_power=D("0.84"))
    text = weekend_dots_message(_weekend(sleeve=sleeve))
    assert "⛔ <b>No free slot</b>" in text
    assert "5/5 used · 0 free" in text


def test_nothing_affordable_overnight_says_so() -> None:
    text = weekend_dots_message(_weekend(overnight={}, dots=GreenDots(fired=0, screened=200)))
    assert "Nothing on the list fits a slot as a whole share tonight." in text
    assert "No dots." in text


def test_cli_sends_the_brief_then_the_dots_to_telegram_and_slack(
    cli_env, prep_provider, monkeypatch, tmp_path
) -> None:
    """Both messages go to the private chat and, by the owner's choice, to Slack;
    the dots carry the buttons on Telegram and none on Slack."""
    import json

    import httpx

    import trd.cli.app as cli
    from trd.cli.app import app

    monkeypatch.setattr(cli, "YFinanceProvider", lambda: prep_provider)
    monkeypatch.setattr(cli, "_weekend_dots", lambda home, ref: _weekend())
    monkeypatch.setenv("TRD_PRIVATE_TERMS", str(tmp_path / "absent.txt"))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TRD_BOT_ALLOWED_USER_IDS", "4242")
    monkeypatch.setenv("TRD_SLACK_CHANNEL_WEBHOOK", "https://hooks.slack.com/services/T0/B0/abc")
    sent: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.host, json.loads(request.content)))
        if request.url.host == "hooks.slack.com":
            return httpx.Response(200, text="ok")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("trd.notify.telegram._TRANSPORT", httpx.MockTransport(handler))
    result = CliRunner().invoke(
        app,
        ["sunday-prep", "--date", "2026-06-14", "--notify", "--dots-home", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    hosts = [host for host, _ in sent]
    assert hosts == ["api.telegram.org", "hooks.slack.com", "api.telegram.org", "hooks.slack.com"]
    telegram_dots = sent[2][1]
    assert telegram_dots["chat_id"] == "4242"
    assert "reply_markup" in telegram_dots  # [🟢 Dots] [💵 Live]
    slack_dots = sent[3][1]
    assert slack_dots["blocks"][0]["type"] == "header"
    assert all(b["type"] != "actions" for b in slack_dots["blocks"])

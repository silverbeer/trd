"""The nightly close message (SB-2340): the market read and the review digest."""

from datetime import date, datetime
from decimal import Decimal as D

from tests.test_human_brief import END, make
from tests.test_review import pack
from trd.notify.messages import close_digest_message, market_read_lines
from trd.services.human_brief import MarketState, Series, StateSignal
from trd.services.market_read import (
    DOWNTREND,
    PULLBACK,
    RECOVERING,
    UPTREND,
    MarketRead,
    breadth_of,
    market_read,
    trend_of,
    vix_mood,
)
from trd.services.review import Finding, ReviewResult


def test_the_four_trend_states_come_from_the_two_averages() -> None:
    assert trend_of(110, 105, 100) == UPTREND
    assert trend_of(103, 105, 100) == PULLBACK
    assert trend_of(99, 105, 100) == DOWNTREND
    assert trend_of(99, 95, 100) == DOWNTREND
    assert trend_of(97, 95, 96) == RECOVERING
    assert trend_of(100, None, 100) is None


def test_vix_and_breadth_bands() -> None:
    assert [vix_mood(D(v)) for v in ("12", "15", "19.9", "20", "30")] == [
        "calm",
        "normal",
        "normal",
        "nervous",
        "fearful",
    ]
    assert [breadth_of(D(v)) for v in ("60", "59", "40", "39")] == [
        "broad",
        "mixed",
        "mixed",
        "narrow",
    ]


def _state(off_high: str | None, on: tuple[str, ...] = ()) -> MarketState:
    signals = [
        StateSignal(key=k, name=k, meaning="", on=k in on, detail="")
        for k in ("VIX rolls over", "higher low", "breadth thrust")
    ]
    return MarketState(spy_off_high_pct=D(off_high) if off_high else None, signals=signals)


def test_a_rising_market_reads_as_an_uptrend_with_broad_breadth() -> None:
    spy = Series(make([100 + i * 0.1 for i in range(260)]))
    vix = Series(make([20.0] * 250 + [18, 17, 16, 15, 14, 13, 12, 12, 12, 12]))
    up = Series(make([50 + i * 0.1 for i in range(80)]))
    down = Series(make([80 - i * 0.1 for i in range(80)]))
    read = market_read(spy, vix, [up, up, up, down], _state("-0.5"))

    assert read.as_of == END
    assert read.trend == UPTREND
    assert read.spy_vs_50_pct is not None and read.spy_vs_50_pct > 0
    assert read.vix == D("12") and read.vix_mood == "calm"
    assert read.vix_change == D("-2")  # 12 now, 14 five sessions back
    assert read.names == 4
    assert read.above_50_pct == D(75) and read.up_today_pct == D(75)
    assert read.breadth == "broad"
    assert not read.pulled_back


def test_a_name_without_todays_bar_is_not_counted_as_flat() -> None:
    spy = Series(make([100.0] * 260))
    fresh = Series(make([50 + i * 0.1 for i in range(80)]))
    stale = Series(make([50 + i * 0.1 for i in range(80)], end=date(2026, 1, 2)))
    read = market_read(spy, None, [fresh, stale], _state(None))
    assert read.names == 1
    assert read.vix is None and read.vix_mood is None


def test_a_pulled_back_market_names_the_bounce_signals_that_are_on() -> None:
    spy = Series(make([100.0] * 200 + [100 - i * 0.2 for i in range(60)]))
    read = market_read(spy, None, [], _state("-11.4", on=("higher low",)))
    assert read.trend == DOWNTREND
    assert read.pulled_back
    assert read.bounce_on == ["higher low"] and read.bounce_known == 3
    lines = market_read_lines(read)
    assert lines[0].startswith("🔴 S&P 500 DOWNTREND")
    assert "11.4% off the high" in lines[1]
    assert lines[-1] == "🔎 Bounce signals 1 of 3 on: higher low"


def test_no_spy_bars_says_so_instead_of_inventing_a_trend() -> None:
    assert market_read(None, None, [], MarketState()) == MarketRead()
    assert market_read_lines(MarketRead()) == ["📊 Market: no S&P 500 bars stored"]


def _finding(n: int, headline: str) -> Finding:
    return Finding(
        key=f"k.{n}",
        engine="swing",
        scope="rule",
        subject="trail",
        headline=headline,
        detail="",
        n=n,
        window_days=30,
    )


def _result(*findings: Finding) -> ReviewResult:
    return ReviewResult(
        on=date(2026, 9, 3),
        generated_at=datetime(2026, 9, 3, 16, 31),
        build="t",
        findings=list(findings),
    )


def test_the_digest_leads_with_the_market_and_stays_short() -> None:
    spy = Series(make([100 + i * 0.1 for i in range(260)]))
    read = market_read(spy, None, [], _state("-0.5"))
    packs = [pack(engine="swing"), pack(engine="live")]
    text = close_digest_message(_result(), packs, None, read)
    lines = text.splitlines()

    assert lines[0] == "📊 Close · Thu Sep 3"
    assert lines[2].startswith("🟢 S&P 500 UPTREND")
    assert "swing no closes · live no closes" in text
    assert "Nothing conclusive in the review today." in text
    assert lines[-1] == "More: trd engine review"
    assert len(lines) <= 12


def test_the_digest_names_a_finding_never_a_hypothesis() -> None:
    packs = [pack()]
    small = _finding(8, "small sample")
    real = _finding(40, "exits hand back the move")
    text = close_digest_message(_result(small, real), packs)
    assert "⚠ exits hand back the move (n=40)" in text
    assert "small sample" not in text
    assert "S&P 500" not in text  # no market read passed, no market lines

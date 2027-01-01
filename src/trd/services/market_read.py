"""The market at the close, in a few lines (SB-2340).

A description, never a forecast. Every label here is a fixed threshold on a
number the message also prints, so a reader can check the word against the
figure: "UPTREND" means the S&P 500 closed above a 50-day average that sits
above the 200-day, and nothing more. The bounce signals come from the human
brief's own `market_state`, so the two messages can never disagree about them.

Pure: it reads `Series` the caller loaded (stored daily bars, no network).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from trd.services.human_brief import MarketState, Series

FAST_SMA = 50
SLOW_SMA = 200
VIX_CHANGE_SESSIONS = 5

# VIX bands, in index points. The usual reading of the index: under 15 the
# market is calm, 15-20 ordinary, 20-30 nervous, 30 and over fearful.
VIX_CALM = Decimal(15)
VIX_NORMAL = Decimal(20)
VIX_FEAR = Decimal(30)

# Breadth: the share of the universe above its own 50-day. Over 60% most names
# are carrying the index; under 40% a few are.
BREADTH_BROAD = Decimal(60)
BREADTH_NARROW = Decimal(40)

# Off its high by this much or more, the S&P 500 is pulled back, and the bounce
# signals are worth a line: they are about turns after a drop, and in a market
# at its high every one of them reads 'off' and says nothing.
PULLBACK_PCT = Decimal(-5)

UPTREND = "UPTREND"
PULLBACK = "PULLBACK"
RECOVERING = "RECOVERING"
DOWNTREND = "DOWNTREND"

TREND_MEANING = {
    UPTREND: "above a rising trend: 50-day over the 200-day",
    PULLBACK: "dipped under its 50-day, still above the 200-day",
    RECOVERING: "back over its 50-day, the 50-day still under the 200-day",
    DOWNTREND: "under its 200-day",
}


class MarketRead(BaseModel):
    as_of: date | None = None
    spy_close: Decimal | None = None
    spy_day_pct: Decimal | None = None
    spy_vs_50_pct: Decimal | None = None
    spy_vs_200_pct: Decimal | None = None
    spy_off_high_pct: Decimal | None = None
    trend: str | None = None
    vix: Decimal | None = None
    vix_change: Decimal | None = None  # points over VIX_CHANGE_SESSIONS sessions
    vix_mood: str | None = None
    names: int = 0  # universe names with a bar on as_of
    above_50_pct: Decimal | None = None
    up_today_pct: Decimal | None = None
    breadth: str | None = None
    pulled_back: bool = False
    bounce_on: list[str] = []
    bounce_known: int = 0


def _pct(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(round(value * 100, 2)))


def _sma(closes: Sequence[float], period: int) -> float | None:
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period


def trend_of(close: float, sma50: float | None, sma200: float | None) -> str | None:
    """The four states, from where the close sits against the two averages."""
    if sma50 is None or sma200 is None:
        return None
    if close < sma200:
        return DOWNTREND
    if close < sma50:
        return PULLBACK
    return UPTREND if sma50 >= sma200 else RECOVERING


def vix_mood(vix: Decimal) -> str:
    if vix < VIX_CALM:
        return "calm"
    if vix < VIX_NORMAL:
        return "normal"
    if vix < VIX_FEAR:
        return "nervous"
    return "fearful"


def breadth_of(above_50_pct: Decimal) -> str:
    if above_50_pct >= BREADTH_BROAD:
        return "broad"
    if above_50_pct < BREADTH_NARROW:
        return "narrow"
    return "mixed"


def market_read(
    spy: Series | None,
    vix: Series | None,
    names: Sequence[Series],
    state: MarketState,
) -> MarketRead:
    """The read on SPY's newest stored session. Names are counted only when
    they have a bar on that same session, so a stale name never reads as flat."""
    if spy is None or len(spy) < 2:
        return MarketRead()
    closes = spy.close
    i = len(closes) - 1
    as_of = spy.bars[i].date
    sma50 = _sma(closes, FAST_SMA)
    sma200 = _sma(closes, SLOW_SMA)
    read = MarketRead(
        as_of=as_of,
        spy_close=spy.bars[i].close,
        spy_day_pct=_pct(closes[i] / closes[i - 1] - 1) if closes[i - 1] > 0 else None,
        spy_vs_50_pct=_pct(closes[i] / sma50 - 1) if sma50 else None,
        spy_vs_200_pct=_pct(closes[i] / sma200 - 1) if sma200 else None,
        spy_off_high_pct=state.spy_off_high_pct,
        trend=trend_of(closes[i], sma50, sma200),
    )

    if vix is not None and len(vix):
        level = vix.bars[-1].close
        read.vix = level
        read.vix_mood = vix_mood(level)
        if len(vix) > VIX_CHANGE_SESSIONS:
            read.vix_change = level - vix.bars[-1 - VIX_CHANGE_SESSIONS].close

    above = up = counted = 0
    for s in names:
        if not len(s) or s.bars[-1].date != as_of or len(s) < 2:
            continue
        sma = _sma(s.close, FAST_SMA)
        if sma is None:
            continue
        counted += 1
        above += s.close[-1] > sma
        up += s.close[-1] > s.close[-2]
    if counted:
        read.names = counted
        read.above_50_pct = Decimal(str(round(above / counted * 100)))
        read.up_today_pct = Decimal(str(round(up / counted * 100)))
        read.breadth = breadth_of(read.above_50_pct)

    off = state.spy_off_high_pct
    read.pulled_back = off is not None and off <= PULLBACK_PCT
    read.bounce_on = [s.name for s in state.signals if s.on]
    read.bounce_known = state.known_count
    return read

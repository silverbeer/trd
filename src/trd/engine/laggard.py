"""The laggard exit (SB-2192): sell a holding far behind SPY on a hot day.

SB-2191's study (`trd engine laggard`) measured it on the swing engine (10y,
1,391 trades held through a hot session). Selling on a hot day alone costs
money, and a small lag means nothing. But a holding 4+ points behind SPY on a
hot session did better sold at that close: +2.85% ±0.95, n=28, both halves
positive.

A hot session is the market temperature's own (`trd.engine.temperature`):
SPY up at least HOT_SPY_PCT, at least HOT_BREADTH_PCT of the universe up, and
no VIX spike. Those are module constants there. The study, the backtest and
the scan read the same ones, so "hot" means one thing.

This module is the arithmetic only: the decision, and the hot-session map the
backtest and the study build from daily bars. The live scan reads the hot read
it already records every pass (`ScanResult.temperature`). Nothing here knows
about a position's strategy or its owner: callers keep human and let-run
positions out.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from itertools import pairwise

from trd.engine.exits import LAGGARD_EXIT_RULE, ExitDecision
from trd.engine.regime import TREND_SYMBOL, VIX_SYMBOL
from trd.engine.temperature import (
    HOT_BREADTH_PCT,
    HOT_SPY_PCT,
    MIN_BREADTH_NAMES,
    VIX_SPIKE_PCT,
)
from trd.models import DailyBar

# The study measured at the close. A live scan runs every ten minutes from the
# open, and a name 4 points behind at 10:00 is a different number from one 4
# points behind at the bell. So the live scan only asks in the last N minutes
# before the session's close (13:00 on a half-day).
WINDOW_MINUTES = 30
# A one-session move past this is a split stored unadjusted, or a collapse:
# not a day's move to compare with SPY's.
MAX_DAY_MOVE_PCT = Decimal(50)


def gap_param(params: Mapping[str, float]) -> Decimal:
    """`laggard_gap` from an exit-params bag: 0 = off."""
    return Decimal(str(params.get("laggard_gap", 0.0)))


def day_pct(close: Decimal, prev_close: Decimal | None) -> Decimal | None:
    """Close against the previous close, percent. None when either side is
    missing or the move is past MAX_DAY_MOVE_PCT."""
    if prev_close is None or prev_close <= 0 or close <= 0:
        return None
    move = (close / prev_close - 1) * 100
    return move if abs(move) <= MAX_DAY_MOVE_PCT else None


def laggard_exit(
    move_pct: Decimal | None, spy_pct: Decimal | None, gap: Decimal
) -> ExitDecision | None:
    """Sell when the holding's day move is `gap` points or more behind SPY's.

    The caller has already decided the session is hot, the engine is daily, the
    position was not opened this session, and (live) the clock is inside the
    window. Off at a gap of 0.
    """
    if gap <= 0 or move_pct is None or spy_pct is None:
        return None
    behind = move_pct - spy_pct
    if behind > -gap:
        return None
    return ExitDecision(
        rule=LAGGARD_EXIT_RULE,
        reason=(
            f"hot market: {move_pct:+.1f}% on the day while SPY is {spy_pct:+.1f}% — "
            f"{-behind:.1f} pts behind (limit {gap.normalize():f})"
        ),
    )


def day_moves(bars: Sequence[DailyBar]) -> dict[date, Decimal]:
    """Each session's close-to-close move, percent, keyed by its date."""
    out: dict[date, Decimal] = {}
    for prev, today in pairwise(bars):
        if (move := day_pct(today.close, prev.close)) is not None:
            out[today.date] = move
    return out


def hot_sessions(
    spy: Mapping[date, Decimal],
    universe: Mapping[str, Mapping[date, Decimal]],
    vix: Mapping[date, Decimal] | None = None,
) -> dict[date, Decimal]:
    """The hot sessions, each with SPY's move that day.

    Breadth is the share of the universe up on the day, over the names with a
    move that day, and needs MIN_BREADTH_NAMES of them. SPY and VIX are never
    in the universe they are measured against.
    """
    out: dict[date, Decimal] = {}
    for day, spy_pct in spy.items():
        if spy_pct < HOT_SPY_PCT:
            continue
        moves = [
            m[day]
            for symbol, m in universe.items()
            if symbol not in (TREND_SYMBOL, VIX_SYMBOL) and day in m
        ]
        if len(moves) < MIN_BREADTH_NAMES:
            continue
        breadth = Decimal(sum(1 for m in moves if m > 0)) / Decimal(len(moves)) * 100
        if breadth < HOT_BREADTH_PCT:
            continue
        if vix is not None and vix.get(day, Decimal(0)) >= VIX_SPIKE_PCT:
            continue
        out[day] = spy_pct
    return out


__all__ = [
    "MAX_DAY_MOVE_PCT",
    "WINDOW_MINUTES",
    "day_moves",
    "day_pct",
    "gap_param",
    "hot_sessions",
    "laggard_exit",
]

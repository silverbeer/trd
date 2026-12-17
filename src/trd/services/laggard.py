"""Laggard: does lagging the market on a hot day predict a holding's next move? (SB-2191)

On a hot day (the S&P up big and most of the universe green), a holding that
fades while everything rallies looks like a name the market has stopped
wanting. Before any exit rule acts on that look, this measures it.

The engine's own config is replayed (the same `BacktestService.run` every
backtest uses). For every trade held through at least one hot session, the
FIRST such session is taken: one observation per trade, so a long hold cannot
vote many times. On that session:

- day move: the holding's close against its previous close, and SPY's the same
- gap: holding minus SPY, in percentage points
- hold: what keeping it did, from that close to the trade's real exit price
- sell edge: what selling at that close would have changed, i.e. minus hold,
  minus a round-trip cost

Two questions, both asked at each gap threshold G:

1. Laggards (gap at or below -G): is the mean sell edge above zero, past
   2 SE, with both halves of the history on the same side?
2. Laggards against keepers (gap above -G): do laggards' holds do worse? This
   separates "lagging means something" from "selling on any hot day helps".
   A positive sell edge with no gap to the keepers means the hot day is the
   signal, not the lag.

A hot session uses the same thresholds as the live market temperature
(`trd.engine.temperature`): SPY up at least HOT_SPY_PCT, at least
HOT_BREADTH_PCT of the universe up, and VIX not jumping VIX_SPIKE_PCT or more.
They are module constants there, and this study reuses them rather than tune
its own.

Read-only, no network: a replay and stored daily bars. Daily engines only. On
an intraday engine a trade rarely lives through a whole session, so there is
no "held through a hot day" to measure.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from itertools import pairwise

import duckdb
from pydantic import BaseModel, computed_field

from trd.engine.bars import DAILY
from trd.engine.regime import TREND_SYMBOL, VIX_SYMBOL
from trd.engine.temperature import (
    HOT_BREADTH_PCT,
    HOT_SPY_PCT,
    MIN_BREADTH_NAMES,
    VIX_SPIKE_PCT,
)
from trd.errors import TrdError
from trd.models import DailyBar
from trd.repos import InstrumentRepo, PriceRepo
from trd.repos.engine import EngineConfigRepo
from trd.services.backtest import BacktestService, BacktestTrade

# Gap thresholds, in percentage points behind SPY on the day.
DEFAULT_GAPS = (Decimal(1), Decimal(2), Decimal(3), Decimal(5))
# Selling, then the cash sitting idle, costs one leg of spread and slippage.
# Commission-free, so this is deliberately pessimistic for liquid names.
SELL_COST_PCT = Decimal("0.05")
HYPOTHESIS_BELOW = 20
SIGNIFICANT_SE = 2.0
# A one-session move past this is a split stored unadjusted, or a collapse:
# not a day's move to compare with SPY's. Same bound as the human brief.
MAX_DAY_MOVE_PCT = Decimal(50)

CAVEATS = [
    "Replayed trades, not live fills: the exits are the backtest's, and the backtest's"
    " intrabar fills are kinder than a live scan's.",
    "Selling happens at the hot session's close. A live rule would see the move"
    " intraday, at a different price.",
    "One observation per trade (its first hot session). A later hot session in the same"
    " trade is not measured.",
    "A sale frees a slot. What the freed cash would have bought is not counted: the"
    " edge is selling against holding, nothing more.",
]


def _day_pct(today: DailyBar, prev: DailyBar) -> Decimal | None:
    if prev.close <= 0:
        return None
    move = (today.close / prev.close - 1) * 100
    return move if abs(move) <= MAX_DAY_MOVE_PCT else None


def day_moves(bars: Sequence[DailyBar]) -> dict[date, Decimal]:
    """Each session's close-to-close move, percent, keyed by its date."""
    out: dict[date, Decimal] = {}
    for prev, today in pairwise(bars):
        if (move := _day_pct(today, prev)) is not None:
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


class LaggardRow(BaseModel):
    """One trade's first hot session: how it moved against SPY and what holding did."""

    symbol: str
    strategy: str
    session: date
    exit_date: date
    exit_rule: str
    day_pct: Decimal
    spy_pct: Decimal
    gap_pts: Decimal
    close: Decimal
    exit_price: Decimal
    # From that session's close to the trade's real exit.
    hold_pct: Decimal


class LagStat(BaseModel):
    """Mean sell edge (minus hold, minus cost), with its standard error."""

    label: str
    n: int
    mean_pct: float | None = None
    se_pct: float | None = None
    median_pct: float | None = None
    # Sales that beat holding.
    wins: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def significant(self) -> bool:
        if self.mean_pct is None or not self.se_pct:
            return False
        return abs(self.mean_pct) > SIGNIFICANT_SE * self.se_pct

    @computed_field  # type: ignore[prop-decorator]
    @property
    def hypothesis(self) -> bool:
        return self.n < HYPOTHESIS_BELOW


class LagSlice(BaseModel):
    """Every number for one gap threshold."""

    gap_pts: Decimal
    laggards: LagStat
    halves: list[LagStat]
    keepers_n: int
    laggard_hold_pct: float | None = None
    keeper_hold_pct: float | None = None
    # Laggards' hold minus keepers' hold, with the unpaired SE. Negative =
    # laggards did worse after the hot day.
    diff_pct: float | None = None
    diff_se_pct: float | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def diff_significant(self) -> bool:
        if self.diff_pct is None or not self.diff_se_pct:
            return False
        return abs(self.diff_pct) > SIGNIFICANT_SE * self.diff_se_pct

    @computed_field  # type: ignore[prop-decorator]
    @property
    def significant(self) -> bool:
        """The sell edge is past 2 SE AND both halves point the same way."""
        mean = self.laggards.mean_pct
        if not self.laggards.significant or mean is None or len(self.halves) != 2:
            return False
        return all(h.mean_pct is not None and (h.mean_pct > 0) == (mean > 0) for h in self.halves)


class LaggardReport(BaseModel):
    start: date
    end: date
    timeframe: str
    trades: int
    hot_sessions: int
    cost_pct: Decimal
    # Selling on ANY hot session the trade was held through: the baseline every
    # laggard slice has to beat.
    any_hot: LagStat
    slices: list[LagSlice]
    rows: list[LaggardRow]
    caveats: list[str] = CAVEATS


# --------------------------------------------------------------- the arithmetic


def _series_stats(values: list[float]) -> tuple[float | None, float | None]:
    n = len(values)
    if not n:
        return None, None
    mean = sum(values) / n
    if n < 2:
        return mean, None
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
    return mean, sd / math.sqrt(n)


def lag_stat(label: str, rows: Sequence[LaggardRow], cost_pct: Decimal) -> LagStat:
    edges = [float(-r.hold_pct - cost_pct) for r in rows]
    if not edges:
        return LagStat(label=label, n=0)
    mean, se = _series_stats(edges)
    return LagStat(
        label=label,
        n=len(edges),
        mean_pct=mean,
        se_pct=se,
        median_pct=statistics.median(edges),
        wins=sum(1 for e in edges if e > 0),
    )


def lag_slice(gap: Decimal, rows: Sequence[LaggardRow], cost_pct: Decimal) -> LagSlice:
    ordered = sorted(rows, key=lambda r: r.session)
    laggards = [r for r in ordered if r.gap_pts <= -gap]
    keepers = [r for r in ordered if r.gap_pts > -gap]
    half = len(laggards) // 2
    halves = (
        [
            lag_stat("first half", laggards[:half], cost_pct),
            lag_stat("second half", laggards[half:], cost_pct),
        ]
        if half
        else []
    )
    lag_mean, lag_se = _series_stats([float(r.hold_pct) for r in laggards])
    keep_mean, keep_se = _series_stats([float(r.hold_pct) for r in keepers])
    diff = diff_se = None
    if lag_mean is not None and keep_mean is not None:
        diff = lag_mean - keep_mean
        if lag_se is not None and keep_se is not None:
            diff_se = math.sqrt(lag_se**2 + keep_se**2)
    return LagSlice(
        gap_pts=gap,
        laggards=lag_stat(f"{gap} pts behind", laggards, cost_pct),
        halves=halves,
        keepers_n=len(keepers),
        laggard_hold_pct=lag_mean,
        keeper_hold_pct=keep_mean,
        diff_pct=diff,
        diff_se_pct=diff_se,
    )


def first_hot_rows(
    trades: Sequence[BacktestTrade],
    bars: Mapping[str, Sequence[DailyBar]],
    hot: Mapping[date, Decimal],
) -> list[LaggardRow]:
    """Each trade's first hot session held through: after the entry day, before
    the exit day. Entry day is out (the entry fills at its close), and so is
    the exit day (the trade had already left)."""
    rows: list[LaggardRow] = []
    for trade in trades:
        series = bars.get(trade.symbol) or []
        entry, exit_ = trade.entry_at.date(), trade.exit_at.date()
        for prev, today in pairwise(series):
            if not (entry < today.date < exit_) or today.date not in hot:
                continue
            day_pct = _day_pct(today, prev)
            if day_pct is None or today.close <= 0:
                continue
            spy_pct = hot[today.date]
            rows.append(
                LaggardRow(
                    symbol=trade.symbol,
                    strategy=trade.strategy,
                    session=today.date,
                    exit_date=exit_,
                    exit_rule=trade.rule,
                    day_pct=day_pct,
                    spy_pct=spy_pct,
                    gap_pts=day_pct - spy_pct,
                    close=today.close,
                    exit_price=trade.exit_price,
                    hold_pct=(trade.exit_price / today.close - 1) * 100,
                )
            )
            break
    return rows


def measure_laggards(
    trades: Sequence[BacktestTrade],
    bars: Mapping[str, Sequence[DailyBar]],
    spy: Sequence[DailyBar],
    vix: Sequence[DailyBar] | None,
    start: date,
    end: date,
    timeframe: str = DAILY,
    cost_pct: Decimal = SELL_COST_PCT,
    gaps: Sequence[Decimal] = DEFAULT_GAPS,
) -> LaggardReport:
    """The whole study over replayed trades and their daily bars. Pure."""
    universe = {symbol: day_moves(series) for symbol, series in bars.items()}
    hot = hot_sessions(day_moves(spy), universe, day_moves(vix) if vix else None)
    hot = {d: v for d, v in hot.items() if start <= d <= end}
    rows = first_hot_rows(trades, bars, hot)
    return LaggardReport(
        start=start,
        end=end,
        timeframe=timeframe,
        trades=len(trades),
        hot_sessions=len(hot),
        cost_pct=cost_pct,
        any_hot=lag_stat("any hot session", rows, cost_pct),
        slices=[lag_slice(g, rows, cost_pct) for g in sorted(gaps)],
        rows=rows,
    )


class LaggardService:
    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn
        self.configs = EngineConfigRepo(conn)
        self.instruments = InstrumentRepo(conn)
        self.prices = PriceRepo(conn)

    def _bars(self, symbol: str) -> list[DailyBar]:
        found = self.instruments.get_by_symbol(symbol)
        return self.prices.daily_bars(found.id) if found is not None else []

    def report(
        self,
        years: int | None = None,
        start: date | None = None,
        end: date | None = None,
        cost_pct: Decimal = SELL_COST_PCT,
        gaps: Sequence[Decimal] = DEFAULT_GAPS,
    ) -> LaggardReport:
        config = self.configs.get()
        if config is None:
            raise TrdError("No engine configured. Run 'trd engine init' first.")
        if config.timeframe != DAILY:
            raise TrdError(
                f"The laggard study needs a daily engine; this one runs on {config.timeframe} "
                "bars, where a trade rarely lives through a whole session."
            )
        if cost_pct < 0:
            raise TrdError("--cost cannot be negative.")
        if not gaps or any(g <= 0 for g in gaps):
            raise TrdError("--gap thresholds must be positive points.")
        result = BacktestService(self.conn).run(years=years, start=start, end=end)
        spy = self._bars(TREND_SYMBOL)
        if not spy:
            raise TrdError(f"No {TREND_SYMBOL} bars stored: run 'trd sync' first.")
        bars = {symbol: self._bars(symbol) for symbol in result.symbols}
        return measure_laggards(
            result.trades,
            bars,
            spy,
            self._bars(VIX_SYMBOL) or None,
            start=result.start,
            end=result.end,
            timeframe=config.timeframe,
            cost_pct=cost_pct,
            gaps=gaps,
        )


__all__ = [
    "DEFAULT_GAPS",
    "SELL_COST_PCT",
    "LagSlice",
    "LagStat",
    "LaggardReport",
    "LaggardRow",
    "LaggardService",
    "day_moves",
    "first_hot_rows",
    "hot_sessions",
    "lag_slice",
    "lag_stat",
    "measure_laggards",
]

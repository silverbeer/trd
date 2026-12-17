"""The hot-day laggard study (SB-2191): pure arithmetic over replayed trades."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from trd.models import DailyBar
from trd.services.backtest import BacktestTrade
from trd.services.laggard import (
    day_moves,
    first_hot_rows,
    hot_sessions,
    lag_slice,
    lag_stat,
    measure_laggards,
)

START = date(2026, 3, 2)


def _series(closes: list[str], start: date = START) -> list[DailyBar]:
    return [
        DailyBar(
            date=start + timedelta(days=i),
            open=D(c),
            high=D(c),
            low=D(c),
            close=D(c),
        )
        for i, c in enumerate(closes)
    ]


def _trade(symbol: str, entry: date, exit_: date, exit_price: str) -> BacktestTrade:
    return BacktestTrade(
        symbol=symbol,
        strategy="pullback",
        entry_at=datetime.combine(entry, datetime.min.time()),
        entry_price=D(100),
        quantity=D(1),
        entry_reason="test",
        exit_at=datetime.combine(exit_, datetime.min.time()),
        exit_price=D(exit_price),
        rule="stop_loss",
        exit_reason="test",
        pnl=D(0),
    )


def _universe(day_up: int, day_down: int, on: int, length: int = 5) -> dict[str, list[DailyBar]]:
    """day_up names rise and day_down names fall on session index `on`; flat otherwise."""
    out = {}
    for i in range(day_up + day_down):
        closes = ["100"] * length
        closes[on] = "102" if i < day_up else "98"
        closes[on + 1 :] = [closes[on]] * (length - on - 1)
        out[f"N{i}"] = _series(closes)
    return out


def test_day_moves_skip_a_split_sized_jump():
    moves = day_moves(_series(["100", "101", "40", "41"]))
    assert moves[START + timedelta(days=1)] == D(1)
    assert START + timedelta(days=2) not in moves  # -60%: a split, not a day


def test_a_hot_session_needs_spy_breadth_and_no_vix_spike():
    spy = day_moves(_series(["100", "101.5", "100.2", "101.5"]))
    universe = {s: day_moves(b) for s, b in _universe(8, 2, on=1).items()}
    hot = hot_sessions(spy, universe)
    assert list(hot) == [START + timedelta(days=1)]  # day 3: SPY up but breadth flat

    # Breadth below the line: same SPY, half the names down.
    weak = {s: day_moves(b) for s, b in _universe(5, 5, on=1).items()}
    assert hot_sessions(spy, weak) == {}

    # VIX jumping 10%+ caps it, as the live temperature does.
    vix = day_moves(_series(["20", "23", "23", "23"]))
    assert hot_sessions(spy, universe, vix) == {}


def test_spy_and_vix_never_count_in_breadth():
    spy = day_moves(_series(["100", "101.5"]))
    universe = {"SPY": spy, "^VIX": spy}
    assert hot_sessions(spy, universe) == {}  # no universe names = no breadth read


def test_first_hot_row_is_the_first_session_held_through():
    hot_day = START + timedelta(days=2)
    later_hot = START + timedelta(days=4)
    hot = {hot_day: D("1.5"), later_hot: D("1.5")}
    bars = {"LAG": _series(["100", "100", "99", "98", "97", "96", "95"])}
    rows = first_hot_rows([_trade("LAG", START, START + timedelta(days=6), "95")], bars, hot)
    assert len(rows) == 1
    row = rows[0]
    assert row.session == hot_day
    assert row.day_pct == D(-1)
    assert row.gap_pts == D("-2.5")
    # From the hot close (99) to the exit (95).
    assert row.hold_pct.quantize(D("0.01")) == D("-4.04")


def test_entry_and_exit_days_are_not_held_through():
    entry, exit_ = START + timedelta(days=1), START + timedelta(days=3)
    bars = {"X": _series(["100", "101", "102", "103", "104"])}
    hot = {entry: D(2), exit_: D(2)}
    assert first_hot_rows([_trade("X", entry, exit_, "103")], bars, hot) == []


def _rows(spec: list[tuple[str, str]]):
    """(gap, hold) pairs → rows on successive sessions."""
    hot = {}
    trades = []
    bars = {}
    for i, (gap, hold) in enumerate(spec):
        symbol = f"S{i}"
        day = START + timedelta(days=1)
        hot_pct = D(2)
        day_pct = hot_pct + D(gap)
        prev = D(100)
        close = prev * (1 + day_pct / 100)
        exit_price = close * (1 + D(hold) / 100)
        bars[symbol] = [
            DailyBar(date=START, open=prev, high=prev, low=prev, close=prev),
            DailyBar(date=day, open=close, high=close, low=close, close=close),
        ]
        hot[day] = hot_pct
        trades.append(_trade(symbol, START - timedelta(days=i + 1), day + timedelta(days=5), "0"))
        trades[-1] = trades[-1].model_copy(update={"exit_price": exit_price})
    return first_hot_rows(trades, bars, hot)


def test_sell_edge_is_minus_hold_minus_cost():
    rows = _rows([("-3", "-2"), ("-4", "-4"), ("-5", "0")])
    stat = lag_stat("x", rows, D("0.05"))
    assert stat.n == 3
    assert stat.mean_pct == pytest.approx(2 - 0.05)
    assert stat.median_pct == pytest.approx(2 - 0.05)
    assert stat.wins == 2  # the flat hold loses the cost
    assert stat.hypothesis


def test_a_slice_splits_laggards_from_keepers():
    rows = _rows([("-3", "-2"), ("-4", "-4"), ("0", "1"), ("1", "3")])
    s = lag_slice(D(2), rows, D(0))
    assert s.laggards.n == 2
    assert s.keepers_n == 2
    assert s.laggard_hold_pct == pytest.approx(-3)
    assert s.keeper_hold_pct == pytest.approx(2)
    assert s.diff_pct == pytest.approx(-5)
    assert s.diff_se_pct is not None
    assert len(s.halves) == 2


def test_significant_needs_both_halves_on_the_same_side():
    # Twenty laggards whose holds all lose 2-3%: the sale wins every time.
    agree = _rows([("-3", f"-{2 + (i % 2)}") for i in range(20)])
    s = lag_slice(D(1), agree, D(0))
    assert s.laggards.significant
    assert s.significant

    # Same mean, but the first half loses on the sale and the second wins big.
    split = _rows([("-3", "1")] * 10 + [("-3", "-8")] * 10)
    s = lag_slice(D(1), split, D(0))
    assert s.halves[0].mean_pct is not None and s.halves[0].mean_pct < 0
    assert not s.significant


def test_measure_laggards_end_to_end():
    universe = _universe(9, 1, on=2, length=8)
    # N9 is the laggard: it falls on the hot day while nine names rise.
    spy = _series(["100", "100", "101.6", "101.6", "101.6", "101.6", "101.6", "101.6"])
    trades = [
        _trade("N9", START, START + timedelta(days=6), "96.04"),
        _trade("N0", START, START + timedelta(days=6), "104.04"),
    ]
    report = measure_laggards(
        trades, universe, spy, None, START, START + timedelta(days=7), cost_pct=D(0)
    )
    assert report.hot_sessions == 1
    assert report.any_hot.n == 2
    by_gap = {s.gap_pts: s for s in report.slices}
    lag = by_gap[D(3)]
    assert lag.laggards.n == 1
    assert lag.keepers_n == 1
    assert lag.laggards.mean_pct == pytest.approx(2)  # 98 → 96.04 avoided
    assert lag.diff_pct == pytest.approx(-4)  # laggard -2% vs keeper +2%

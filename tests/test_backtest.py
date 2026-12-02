"""Backtest harness tests.

The harness is a driver around rules that are tested elsewhere, so these tests
aim at the driving: fill mechanics (gaps, intrabar touches, pessimistic
ordering), date alignment across unequal histories, the earnings blackout, the
day-mode refusal — and above all lookahead, the failure mode that looks like
success.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import Any, ClassVar

import duckdb
import pytest

from trd.engine import DEFAULT_EXIT_PARAMS, regime
from trd.errors import TrdError
from trd.models import Bar, DailyBar, StrategyStat
from trd.repos import InstrumentRepo, PriceRepo
from trd.services import BacktestService, EngineService
from trd.services.backtest import BacktestResult, FillMode, simulate
from trd.services.engine import plan_entry
from trd.timeframes import DAILY

from .conftest import FakeProvider
from .test_engine import make_bars

# ----------------------------------------------------------------- helpers


def bar(
    day: date, open_: float, high: float, low: float, close: float, volume: int = 1_000_000
) -> DailyBar:
    return DailyBar(
        date=day,
        open=Decimal(str(open_)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=volume,
    )


def breakout_series() -> list[DailyBar]:
    """60 flat bars then a close above the 20-day high on 3x volume — the
    canonical breakout entry, firing on the last bar."""
    closes = [100.0] * 60 + [101.0]
    volumes = [1_000_000] * 60 + [3_000_000]
    return make_bars(closes, volumes=volumes)


def run(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    *,
    strategies: list[str] | None = None,
    position_size: Decimal = Decimal("1000"),
    max_positions: int = 2,
    exit_params: dict[str, float] | None = None,
    **extra: Any,
) -> BacktestResult:
    # An intraday run needs a daily series for the trend filter, the way
    # BacktestService loads one — 200 sessions of 5-minute bars is more history
    # than exists. Derived from each symbol's own opening level so the two series
    # describe one instrument.
    if extra.get("timeframe", DAILY) != DAILY and "daily_by_symbol" not in extra:
        from tests.test_engine import trend_daily
        from trd.engine.bars import BarSource

        stamper = BarSource.stamper(extra["timeframe"])
        extra["daily_by_symbol"] = {
            symbol: trend_daily(float(bars[0].close), last_session=stamper.session(bars[0]))
            for symbol, bars in bars_by_symbol.items()
        }
    return simulate(
        bars_by_symbol,
        strategies=strategies or ["breakout"],
        position_size=position_size,
        max_positions=max_positions,
        exit_params=exit_params or dict(DEFAULT_EXIT_PARAMS),
        **extra,
    )


def entry_levels(series: list[DailyBar]) -> tuple[Decimal, Decimal, Decimal]:
    """(entry, stop, target) for a fill on the last bar — via the same
    plan_entry the harness itself uses."""
    plan, skip = plan_entry(series, Decimal("1000"), dict(DEFAULT_EXIT_PARAMS))
    assert plan is not None, skip
    return series[-1].close, plan.stop_price, plan.target_price


# ------------------------------------------------------------- fill mechanics


def test_entry_fills_at_the_signal_bars_close():
    series = breakout_series()
    result = run({"AAA": series})
    assert result.open_at_end == 1
    assert not result.trades  # nothing has exited yet


def test_intrabar_stop_touch_fills_exactly_at_the_stop():
    series = breakout_series()
    _entry, stop, _target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 101.0, 101.5, float(stop) - 0.5, 100.9)]

    result = run({"AAA": series})
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.rule == "stop"
    assert trade.exit_price == stop
    assert trade.r_multiple == Decimal(-1)


def test_gap_through_stop_fills_at_the_open_not_the_stop():
    """The earnings-gap case: the open is already through the level, so the
    fill is the open and the trade loses more than the 1R it claimed."""
    series = breakout_series()
    _entry, stop, _target = entry_levels(series)
    gap_open = float(stop) - 5
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, gap_open, gap_open + 1, gap_open - 1, gap_open + 0.5)]

    result = run({"AAA": series})
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.rule == "stop"
    assert trade.exit_price == Decimal(str(gap_open))
    assert trade.r_multiple is not None and trade.r_multiple < Decimal(-1)


def test_target_touch_fills_exactly_at_the_target():
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 102.0, float(target) + 1, 101.5, 103.0)]

    result = run({"AAA": series})
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.rule == "target"
    assert trade.exit_price == target
    assert trade.r_multiple == Decimal(2)


def test_stop_wins_when_one_bar_touches_both_levels():
    """OHLC cannot say which traded first, so the harness assumes the worst —
    the same capital-protection-first order the live rules run in."""
    series = breakout_series()
    _entry, stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 101.0, float(target) + 1, float(stop) - 1, 101.0)]

    result = run({"AAA": series})
    assert len(result.trades) == 1
    assert result.trades[0].rule == "stop"
    assert result.trades[0].r_multiple == Decimal(-1)


def test_close_mode_misses_the_intrabar_wick():
    """A wick through the stop that closes back above it: intrabar stops out,
    close-only rides through. The two modes must actually differ."""
    series = breakout_series()
    _entry, stop, _target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    wick = [*series, bar(next_day, 101.0, 101.5, float(stop) - 0.5, 100.9)]

    intrabar = run({"AAA": wick}, fill=FillMode.INTRABAR)
    close = run({"AAA": wick}, fill=FillMode.CLOSE)
    assert len(intrabar.trades) == 1
    assert not close.trades
    assert close.open_at_end == 1


# ---------------------------------------------------------------- lookahead


def test_no_lookahead_prefix_runs_are_identical():
    """The trap this whole harness exists to avoid: altering the future must
    not change any decision already made."""
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    prefix_end = series[-1].date
    day = prefix_end
    future = []
    for i, close in enumerate((102.0, 103.0, float(target) + 1, 104.0), start=1):
        day_i = prefix_end + timedelta(days=i)
        future.append(bar(day_i, close - 0.5, close + 0.5, close - 1, close))

    full = run({"AAA": [*series, *future]})
    prefix_only = run({"AAA": series})

    def entries(result):
        return [
            (t.symbol, t.strategy, t.entry_date, t.entry_price)
            for t in result.trades
            if t.entry_date <= day
        ]

    # The prefix run has an open, un-exited position; the full run closed it.
    # The *entries* made inside the prefix must match exactly either way.
    assert len(full.trades) == 1
    assert full.trades[0].entry_date <= day
    assert prefix_only.open_at_end == 1
    assert entries(full)[0][2] == day

    # Now rewrite the future entirely: crash instead of rally. The entry taken
    # at the prefix boundary must be unchanged in date, price, and size.
    crash = [bar(prefix_end + timedelta(days=i), 60.0, 61.0, 59.0, 60.0) for i in range(1, 5)]
    crashed = run({"AAA": [*series, *crash]})
    assert crashed.trades[0].entry_date == full.trades[0].entry_date
    assert crashed.trades[0].entry_price == full.trades[0].entry_price
    assert crashed.trades[0].quantity == full.trades[0].quantity


# ------------------------------------------------------- live/backtest parity


def test_an_exit_cannot_be_followed_by_a_same_bar_entry():
    """The harness runs exits before entries to free capacity. The freed symbol
    must not become a candidate on the bar that closed it — the live scanner
    refuses that, and a backtest that allows it books round trips the engine
    would never take, inflating the trade count and dragging expectancy toward
    zero.
    """
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    # One bar wearing both hats: its high takes the target out intrabar, and its
    # close clears the 20-day high on 3x volume, so the breakout rule fires for
    # the very name the target just closed.
    both = bar(
        next_day,
        float(target) - 1,
        float(target) + 1,
        float(target) - 1.5,
        float(target) + 0.5,
        volume=3_000_000,
    )
    result = run({"AAA": [*series, both]})

    assert len(result.trades) == 1
    assert result.trades[0].rule == "target"
    assert result.open_at_end == 0, "re-bought the name the exit had just closed"
    # Passed over, not silently dropped — the signal still fired.
    assert result.reentry_blocked == 1


# ------------------------------------------------------- alignment and limits


def shifted_breakout(start: date) -> list[DailyBar]:
    """A breakout series whose dates start where the caller says, so two
    symbols with different history depths can fire on the same calendar day."""
    closes = [100.0] * 60 + [101.0]
    volumes = [1_000_000] * 60 + [3_000_000]
    out = []
    for i, close in enumerate(closes):
        out.append(
            bar(
                start + timedelta(days=i),
                close,
                close * 1.005,
                close * 0.995,
                close,
                volume=volumes[i],
            )
        )
    return out


def test_max_positions_holds_across_unequal_histories():
    """Two symbols, different history depths, breaking out on the same calendar
    date. A per-symbol index walk would misalign the days; the date walk keeps
    the position limit honest."""
    long_start = date(2024, 1, 1)
    short_start = date(2024, 1, 21)
    # 20 extra bars of history, then the same breakout re-dated so it lands on
    # the same calendar day as the short symbol's.
    long_series = [
        bar(long_start + timedelta(days=i), 100.0, 100.5, 99.5, 100.0) for i in range(20)
    ] + [
        b.model_copy(update={"date": long_start + timedelta(days=20 + i)})
        for i, b in enumerate(shifted_breakout(short_start))
    ]
    short_series = shifted_breakout(short_start)
    assert long_series[-1].date == short_series[-1].date

    result = run({"AAA": long_series, "BBB": short_series}, max_positions=1)
    assert result.open_at_end == 1

    both = run({"AAA": long_series, "BBB": short_series}, max_positions=2)
    assert both.open_at_end == 2


def test_one_position_per_symbol():
    """A second signal in a name already held is not a second position."""
    series = breakout_series()
    last = series[-1]
    # Another new 20-day high on heavy volume the very next day.
    next_day = last.date + timedelta(days=1)
    series = [*series, bar(next_day, 101.5, 102.5, 101.2, 102.4, volume=3_000_000)]
    result = run({"AAA": series}, max_positions=5)
    assert result.open_at_end == 1


# ------------------------------------------------------------------ blackout


def test_earnings_blackout_blocks_the_entry():
    series = breakout_series()
    signal_day = series[-1].date
    earnings = {"AAA": [signal_day + timedelta(days=2)]}

    blocked = run({"AAA": series}, earnings_by_symbol=earnings, earnings_blackout_days=3)
    assert blocked.open_at_end == 0
    assert blocked.blackout_blocked == 1

    taken = run({"AAA": series}, earnings_by_symbol=earnings, earnings_blackout_days=0)
    assert taken.open_at_end == 1


# ------------------------------------------------------------------ refusals


def test_day_mode_is_refused_on_daily_bars():
    """Still refused where it is meaningless: daily bars carry no clock, so a
    session-close engine would backtest as a swing engine or take nothing."""
    params = dict(DEFAULT_EXIT_PARAMS, flat_at_minute=1555.0)
    with pytest.raises(TrdError, match="intraday clock"):
        run({"AAA": breakout_series()}, exit_params=params)


def test_unknown_strategy_is_refused():
    with pytest.raises(TrdError, match="Unknown strategies"):
        run({"AAA": breakout_series()}, strategies=["moon_phase"])


def test_empty_history_is_refused():
    with pytest.raises(TrdError, match="No price history"):
        run({})


# ----------------------------------------------------------- output contract


def test_stats_use_the_live_scorecard_shape_and_books_balance():
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 102.0, float(target) + 1, 101.5, 103.0)]

    result = run({"AAA": series})
    assert len(result.stats) == 1
    stat = result.stats[0]
    assert isinstance(stat, StrategyStat)
    assert stat.strategy == "breakout"
    assert stat.trades == 1 and stat.wins == 1
    assert stat.expectancy_r == Decimal(2)

    # Flat at the end, so ending equity is exactly start + realized P&L.
    assert result.open_at_end == 0
    assert result.end_value == result.start_value + result.trades[0].pnl
    assert result.caveat  # the number is an upper bound; the result must say so


def test_equity_curve_and_drawdown_sanity():
    series = breakout_series()
    _entry, stop, _target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 101.0, 101.5, float(stop) - 0.5, 100.9)]

    result = run({"AAA": series})
    dates = [p.date for p in result.equity]
    assert dates == sorted(dates)
    assert len(dates) == len(set(dates))
    assert result.max_drawdown_pct < 0  # the stop-out dented the curve
    assert result.end_value < result.start_value


def test_start_gates_trading_but_not_warmup():
    """Bars before `start` feed the indicators; the report and the equity curve
    begin where trading may. A breakout before the gate is not taken."""
    series = breakout_series()
    signal_day = series[-1].date
    late = signal_day + timedelta(days=5)
    quiet = [bar(signal_day + timedelta(days=i), 101.0, 101.4, 100.6, 101.0) for i in range(1, 10)]
    result = run({"AAA": [*series, *quiet]}, start=late)
    assert result.start == late
    assert result.equity[0].date >= late
    assert result.open_at_end == 0  # the pre-gate breakout was never taken


def test_warmup_shortfall_is_named_not_silent():
    short = {"AAA": make_bars([100.0] * 30)}
    result = run(short)
    assert result.skipped and "trd sync" in result.skipped[0]


def test_a_young_name_is_replayed_by_the_rules_it_clears():
    """SB-1433: 61 bars clears breakout (51) and not momentum (201). The walk
    gates per rule, so breakout still trades it — and the line says so instead
    of reading as a name dropped from the run."""
    result = run({"AAA": breakout_series()}, strategies=["breakout", "momentum"])
    assert result.open_at_end == 1
    assert result.skipped == [
        "AAA: only 61 bars — momentum needs 201; replayed by breakout only "
        "(run 'trd sync --years 10')"
    ]


def test_a_name_no_rule_clears_says_so():
    result = run({"AAA": make_bars([100.0] * 30)}, strategies=["breakout", "momentum"])
    assert "not replayed — no rule clears it" in result.skipped[0]
    assert "breakout needs 51" in result.skipped[0]


def test_young_slice_takes_entries_only_in_a_listings_first_sessions():
    """SB-1434: breakout fires on session 61 (60 before it). Inside a 61-session
    slice it is taken; a 60-session slice has already closed on the name."""
    series = breakout_series()
    horizon = series[0].date - timedelta(days=30)
    inside = run({"AAA": series}, young_sessions=61, young_after=horizon)
    assert inside.open_at_end == 1
    assert inside.young_names == [("AAA", series[0].date)]
    outside = run({"AAA": series}, young_sessions=60, young_after=horizon)
    assert outside.open_at_end == 0


def test_young_slice_leaves_out_a_name_that_predates_the_history():
    """Its first bar is the backfill horizon, not a listing: its first sessions
    are an arbitrary stretch of an old chart."""
    series = breakout_series()
    result = run({"AAA": series}, young_sessions=200, young_after=series[0].date)
    assert result.open_at_end == 0
    assert result.young_names == []


def test_windows_slice_trades_by_exit_date():
    """The drift detector: one simulation, regraded over trailing windows. A
    2019 trade shows up in the full column but not the 3y/1y ones."""
    era1 = shifted_breakout(date(2019, 6, 1))
    _e1, _s1, target1 = entry_levels(era1)
    era1 = [*era1, bar(era1[-1].date + timedelta(days=1), 102.0, float(target1) + 1, 101.5, 103.0)]

    flat2 = [
        bar(date(2023, 1, 1) + timedelta(days=i), 200.0, 201.0, 199.0, 200.0) for i in range(60)
    ]
    breakout2 = bar(flat2[-1].date + timedelta(days=1), 200.0, 202.5, 199.5, 202.0, 3_000_000)
    prefix2 = [*era1, *flat2, breakout2]
    _e2, _s2, target2 = entry_levels(prefix2)
    exit2 = bar(breakout2.date + timedelta(days=1), 203.0, float(target2) + 1, 202.5, 205.0)
    series = [*prefix2, exit2]

    result = run({"AAA": series})
    assert len(result.trades) == 2

    by_key = {w.key: w for w in result.windows}
    # 5y would reach back before the run's own start, so it is dropped rather
    # than rendered as a duplicate of the full column.
    assert list(by_key) == ["full", "3y", "1y", "6m", "ytd"]

    def breakout_trades(window):
        stat = next((s for s in window.stats if s.strategy == "breakout"), None)
        return stat.trades if stat else 0

    assert breakout_trades(by_key["full"]) == 2
    assert breakout_trades(by_key["3y"]) == 1  # the 2019 exit has aged out
    assert breakout_trades(by_key["1y"]) == 1
    assert breakout_trades(by_key["ytd"]) == 1


def test_windows_older_than_the_run_are_dropped():
    """A two-month run gets a full column only — trailing windows that would
    just repeat it are not rendered as fake variety."""
    result = run({"AAA": breakout_series()})
    assert [w.key for w in result.windows] == ["full"]


# ----------------------------------------------------------- service loading


def test_service_runs_from_a_configured_engine(conn: duckdb.DuckDBPyConnection):
    provider = FakeProvider()
    provider.add_symbol("AAPL", price="101.00")
    engine = EngineService(conn, provider)
    engine.init(symbols=["AAPL"], strategies=["breakout"])

    instrument = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert instrument is not None
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    series = [*series, bar(next_day, 102.0, float(target) + 1, 101.5, 103.0)]
    PriceRepo(conn).upsert_daily(instrument.id, series)

    result = BacktestService(conn).run()
    assert len(result.trades) == 1
    assert result.trades[0].rule == "target"


def test_service_loads_spy_for_rotation_and_says_when_it_cannot(
    conn: duckdb.DuckDBPyConnection,
):
    """Rotation's market check fails closed rather than refusing the run, so a
    missing SPY has to be said out loud — otherwise 'never rotates' reads as a
    measurement (SB-1938)."""
    provider = FakeProvider()
    provider.add_symbol("AAPL", price="101.00")
    EngineService(conn, provider).init(symbols=["AAPL"], strategies=["breakout"])
    instrument = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert instrument is not None
    PriceRepo(conn).upsert_daily(instrument.id, breakout_series())

    service = BacktestService(conn)
    missing = service.run(params_override={"rotate_min_score": 0.5})
    assert any(line.startswith("rotation: no SPY bars") for line in missing.skipped)
    unchecked = service.run(params_override={"rotate_min_score": 0.5, "rotate_regime_sma": 0})
    assert not any(line.startswith("rotation:") for line in unchecked.skipped)
    off = service.run()
    assert not any(line.startswith("rotation:") for line in off.skipped)

    provider.add_symbol("SPY", price="400.00")
    spy = InstrumentRepo(conn).get_by_symbol("SPY")
    if spy is None:
        EngineService(conn, provider).ensure_regime_instruments()
        spy = InstrumentRepo(conn).get_by_symbol("SPY")
    assert spy is not None
    PriceRepo(conn).upsert_daily(spy.id, breakout_series())
    found = service.run(params_override={"rotate_min_score": 0.5})
    assert not any(line.startswith("rotation:") for line in found.skipped)


def test_service_refuses_without_an_engine(conn: duckdb.DuckDBPyConnection):
    with pytest.raises(TrdError, match="engine init"):
        BacktestService(conn).run()


def test_service_symbols_override_requires_known_symbols(
    conn: duckdb.DuckDBPyConnection,
):
    provider = FakeProvider()
    provider.add_symbol("AAPL", price="101.00")
    EngineService(conn, provider).init(symbols=["AAPL"], strategies=["breakout"])
    with pytest.raises(TrdError, match="Unknown symbol"):
        BacktestService(conn).run(symbols=["ZZZT"])


def test_a_name_with_no_bars_is_skipped_not_fatal(conn: duckdb.DuckDBPyConnection):
    """SB-1340: NO and SLA sit in the day universe with no 5-minute bars, and one
    of them used to abort the whole run. The live scan skips such a name every
    pass; the replay does the same and says so."""
    provider = FakeProvider()
    provider.add_symbol("AAPL", price="101.00")
    provider.add_symbol("MSFT", price="101.00")
    EngineService(conn, provider).init(symbols=["AAPL", "MSFT"], strategies=["breakout"])
    instrument = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert instrument is not None
    series = breakout_series()
    _entry, _stop, target = entry_levels(series)
    next_day = series[-1].date + timedelta(days=1)
    PriceRepo(conn).upsert_daily(
        instrument.id, [*series, bar(next_day, 102.0, float(target) + 1, 101.5, 103.0)]
    )

    result = BacktestService(conn).run()
    assert len(result.trades) == 1
    assert result.symbols == ["AAPL"]
    assert any(s.startswith("MSFT: no 1d bars") for s in result.skipped)


def test_a_universe_with_no_bars_anywhere_still_refuses(conn: duckdb.DuckDBPyConnection):
    """Skipping one empty name is reporting; skipping all of them would be a
    backtest of nothing that reads as a flat strategy."""
    provider = FakeProvider()
    provider.add_symbol("AAPL", price="101.00")
    EngineService(conn, provider).init(symbols=["AAPL"], strategies=["breakout"])
    with pytest.raises(TrdError, match="any name in the universe"):
        BacktestService(conn).run()


def test_the_cli_backtest_never_needs_write_access(cli_env: FakeProvider, tmp_path):
    """A replay writes nothing, so it opens read-only — the connection a live
    scan's writer lock does not have to fight. Proved by making the file
    unwritable: a writable open would fail there."""
    import json
    import os
    import stat

    from typer.testing import CliRunner

    from trd.cli.app import app
    from trd.db.connection import connect

    home = tmp_path / "engine"
    home.mkdir()
    db = home / "trd.duckdb"
    conn = connect(db)
    cli_env.add_symbol("AAPL", price="101.00")
    EngineService(conn, cli_env).init(symbols=["AAPL"], strategies=["breakout"])
    instrument = InstrumentRepo(conn).get_by_symbol("AAPL")
    assert instrument is not None
    PriceRepo(conn).upsert_daily(instrument.id, breakout_series())
    conn.close()
    db.chmod(stat.S_IRUSR)

    os.environ["TRD_HOME"] = str(home)
    try:
        result = CliRunner().invoke(app, ["engine", "backtest", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["symbols"] == ["AAPL"]
    finally:
        os.environ.pop("TRD_HOME", None)
        db.chmod(stat.S_IRUSR | stat.S_IWUSR)


# ------------------------------------------------------------------ day mode


def _intraday_series(n: int = 1700):
    """A rising 5-minute series long enough to clear the warmup and still span
    several sessions, so the bell is crossed more than once.

    The length is set by the warmup, which is now denominated in sessions: a
    20-session trigger lookback is 1,561 five-minute bars, where the old 200-bar
    reading needed 800 and quietly meant 2.6 sessions.
    """
    from tests.test_engine import make_intraday_bars, uptrend

    return make_intraday_bars(uptrend(n=n, drift=0.0004, wobble=0.6))


def _slow_intraday_series(n: int = 1700):
    """The same shape, drifting slowly enough that a trade is still open at 15:55.

    `_intraday_series` climbs 0.4% a bar — over the 78 bars of a session that is
    +31%, so a 2R target roughly 4% above entry is reached within the hour and
    nothing ever survives to the bell. That was fine while the indicator exit was
    chopping trades every few bars; once exit lookbacks became session-scaled
    (SB-600) the target became the only rule fast enough to fire, and a test about
    the bell stopped exercising the bell.
    """
    from tests.test_engine import make_intraday_bars, uptrend

    return make_intraday_bars(uptrend(n=n, drift=0.0002, wobble=0.6))


def _day_params(**overrides):
    return dict(DEFAULT_EXIT_PARAMS, flat_at_minute=1555.0, **overrides)


def test_a_day_mode_backtest_runs_on_intraday_bars():
    """The refusal in services/backtest.py existed because daily bars have no
    clock. On a 5-minute series `now` is the bar's own instant, so the rules run
    exactly as they do live."""
    result = run(
        {"AAA": _intraday_series()},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    assert result.trades, "a day-mode backtest that takes no trades proves nothing"


def test_day_mode_flattens_at_the_bell():
    """The point of day mode: nothing is carried overnight."""
    result = run(
        {"AAA": _slow_intraday_series()},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    assert "session_close" in {t.rule for t in result.trades}
    for trade in result.trades:
        assert trade.entry_date == trade.exit_date  # in and out inside one session


def test_day_mode_takes_no_entry_inside_the_cutoff():
    """Same rule the live scanner runs: a fill at 15:50 is flattened at 15:55,
    paying the spread twice for five minutes of exposure."""
    result = run(
        {"AAA": _intraday_series()},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    assert result.trades
    # Flat at 15:55 with a 30-minute cutoff — nothing opens at or after 15:25.
    assert all(trade.entry_at.time() < dtime(15, 25) for trade in result.trades)


def test_day_mode_trades_carry_their_instant():
    """Two trades in one name on one session are only distinguishable by clock."""
    result = run(
        {"AAA": _intraday_series()},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    trade = result.trades[0]
    assert trade.entry_at.time() != dtime(0, 0)
    assert trade.exit_at > trade.entry_at
    assert trade.entry_date == trade.entry_at.date()  # the old field still reads


def test_equity_curve_has_one_point_per_session():
    """An intraday run holds thousands of bars; the curve is still a daily line."""
    series = _intraday_series()
    result = run(
        {"AAA": series},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    sessions = {bar.ts.date() for bar in series}
    assert len(result.equity) <= len(sessions)
    assert len({point.date for point in result.equity}) == len(result.equity)


def test_trade_json_keeps_both_the_date_and_the_instant():
    """entry_date/exit_date are part of the --json contract. As plain properties
    they would vanish from the document without a single test failing."""
    import json

    result = run(
        {"AAA": _intraday_series()},
        strategies=["momentum"],
        exit_params=_day_params(),
        timeframe="5m",
    )
    trade = json.loads(result.model_dump_json())["trades"][0]
    assert trade["entry_date"] == trade["entry_at"][:10]
    assert trade["exit_date"] == trade["exit_at"][:10]


def test_the_entry_budget_caps_entries_per_session():
    """The backtest has to honour the budget too, or a replay describes an engine
    that is not the one running. Three names break out on the same bar and two
    slots are free, but only one entry a session is allowed."""
    series = {sym: breakout_series() for sym in ("AAA", "BBB", "CCC")}
    unlimited = run(series, max_positions=3)
    budgeted = run(series, max_positions=3, max_entries_per_day=1)

    assert unlimited.open_at_end == 3
    assert budgeted.open_at_end == 1


def test_the_budget_resets_each_session():
    """Per session, not per run: with one entry a day, names that all qualify get
    taken across consecutive sessions rather than only ever one in total."""
    base = breakout_series()
    last = base[-1]
    # Hold the breakout condition for two more bars so the later sessions still
    # have a signal to act on.
    extended = [
        *base,
        bar(last.date + timedelta(days=1), 101.0, 101.5, 100.5, 101.2, volume=3_000_000),
        bar(last.date + timedelta(days=2), 101.2, 102.0, 101.0, 101.8, volume=3_000_000),
    ]
    series = {sym: extended for sym in ("AAA", "BBB", "CCC")}
    budgeted = run(series, max_positions=3, max_entries_per_day=1)

    opened = [(t.symbol, t.entry_date) for t in budgeted.trades]
    total_entries = budgeted.open_at_end + len(budgeted.trades)
    # More than one entry overall proves the budget refilled; the per-session
    # count proves it never refilled *within* a session.
    assert total_entries > 1, opened
    per_session: dict[object, int] = {}
    for _symbol, entry_date in opened:
        per_session[entry_date] = per_session.get(entry_date, 0) + 1
    assert all(count <= 1 for count in per_session.values()), per_session


def test_the_default_fill_is_the_one_the_live_engine_gets() -> None:
    """A daily engine's stop fires near its level while the bar forms; an
    intraday engine honours a stop at the next scan, five minutes on. Measured:
    live day stops average -1.34R, the close replay -1.32R, intrabar -1.02R."""
    from trd.services.backtest import FillMode, default_fill

    assert default_fill("1d") == FillMode.INTRABAR
    assert default_fill("5m") == FillMode.CLOSE
    assert default_fill("1h") == FillMode.CLOSE


def test_the_cli_young_slice_finds_the_listing_and_overrides_rules(cli_env: FakeProvider, tmp_path):
    """SB-1434 end to end: the horizon is the first stored bar anywhere, so the
    name synced from 2019 is history and the one starting 2024 is a listing."""
    import json
    import os

    from typer.testing import CliRunner

    from trd.cli.app import app
    from trd.db.connection import connect

    home = tmp_path / "engine"
    home.mkdir()
    conn = connect(home / "trd.duckdb")
    cli_env.add_symbol("OLD", price="101.00")
    cli_env.add_symbol("NEW", price="101.00")
    EngineService(conn, cli_env).init(symbols=["OLD", "NEW"], strategies=["momentum"])
    for symbol, series in [("OLD", shifted_breakout(date(2019, 1, 1))), ("NEW", breakout_series())]:
        instrument = InstrumentRepo(conn).get_by_symbol(symbol)
        assert instrument is not None
        PriceRepo(conn).upsert_daily(instrument.id, series)
    conn.close()

    os.environ["TRD_HOME"] = str(home)
    try:
        args = ["engine", "backtest", "--young", "200", "--strategies", "breakout", "--json"]
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["strategies"] == ["breakout"]
        assert out["young_sessions"] == 200
        assert [name for name, _first in out["young_names"]] == ["NEW"]
        assert out["open_at_end"] == 1  # NEW's breakout; OLD's is outside the slice
    finally:
        os.environ.pop("TRD_HOME", None)


# ------------------------------------------------------------- rotation (SB-1539)


class _Scripted:
    """Fires wherever a bar carries a marker volume. Lets a test say exactly
    which day each name signals, which no real rule can be made to do. The
    marker sets the score: 7 is a strong signal, 8 a middling one."""

    key = "scripted"
    MARK = 7
    SCORES: ClassVar[dict[int, float]] = {7: 0.9, 8: 0.5}

    def warmup_bars(self, timeframe: str = DAILY) -> int:
        return 15

    def warmup_daily(self, timeframe: str = DAILY) -> int:
        return 0

    def evaluate(self, ctx):
        from trd.engine.base import StrategySignal

        score = self.SCORES.get(ctx.bars[-1].volume or 0)
        if score is not None:
            return StrategySignal(strategy="scripted", score=score, reason="scripted")
        return None


# COLD after its entry: choppy up to a high on day 21, then slipping back. On
# day 22 it is green by +0.4 (0.1R with a 2 x ATR stop), off its high. Choppy
# so RSI never runs hot enough for the blow-off exit to take it first.
_COLD_SLIPPING = [99.8, 100.1, 99.9, 100.3, 100.1, 100.6, 100.4] + [100.4] * 7
# The SB-1539 fixture: a new high every day, so it is still growing on day 22.
_COLD_GROWING = [100.0 + 0.1 * k for k in range(1, 15)]


def _rotation_book(
    tail: list[float] = _COLD_SLIPPING, cold_signal: int = 15
) -> dict[str, list[DailyBar]]:
    start = date(2024, 1, 1)
    # COLD: flat, signals on `cold_signal` at a middling 0.5, then `tail`.
    cold = [
        bar(start + timedelta(days=i), c, c + 1, c - 1, c, 8 if i == cold_signal else 1_000)
        for i, c in enumerate([100.0] * (cold_signal + 1) + tail)
    ]
    # HOT: flat at 50, signals on day 22 at 0.9 — the book (one slot) is full then.
    hot = [
        bar(start + timedelta(days=i), 50.0, 51.0, 49.0, 50.0, 7 if i == 22 else 1_000)
        for i in range(30)
    ]
    return {"COLD": cold, "HOT": hot}


def _spy(rising: bool = True, n: int = 150, last: date = date(2024, 1, 30)) -> list[DailyBar]:
    """SPY ending on `last`: a steady climb sits above its 100-day, a slide below."""
    step = 1.0 if rising else -1.0
    return [
        bar(last - timedelta(days=n - 1 - i), c, c, c, c)
        for i, c in enumerate(400.0 + step * k for k in range(n))
    ]


def _rotate(
    book: Mapping[str, Sequence[Bar]] | None = None,
    spy: list[DailyBar] | None = None,
    timeframe: str = DAILY,
    **params: float,
) -> BacktestResult:
    exit_params = {**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5, **params}
    extra: dict[str, Any] = {"timeframe": timeframe}
    if spy is not None:
        extra["regime_bars"] = {"SPY": spy}
    return run(
        book if book is not None else _rotation_book(),
        strategies=["scripted"],
        max_positions=1,
        exit_params=exit_params,
        **extra,
    )


def test_rotation_swaps_the_coldest_holding_for_a_strong_blocked_signal(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    off = run(_rotation_book(), strategies=["scripted"], max_positions=1)
    assert off.rotations == 0
    # Without it COLD runs on to its time exit and HOT, blocked on day 22, is never taken.
    assert [(t.symbol, t.rule) for t in off.trades] == [("COLD", "time")]
    assert off.open_at_end == 0

    on = _rotate(spy=_spy())
    assert on.rotations == 1
    (swap,) = on.trades
    assert swap.symbol == "COLD" and swap.rule == "rotate"
    assert swap.exit_at.date() == date(2024, 1, 23)  # day 22, the HOT signal's bar
    assert swap.exit_price == Decimal("100.4")
    assert "for HOT" in swap.exit_reason
    assert on.open_at_end == 1


def test_rotation_waits_for_the_score(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    # The signal scores 0.9: a 0.95 bar is never met.
    assert _rotate(spy=_spy(), rotate_min_score=0.95).rotations == 0


def test_rotation_never_sells_a_holding_still_making_new_highs(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    assert _rotate(_rotation_book(_COLD_GROWING), spy=_spy()).rotations == 0


def test_rotation_leaves_a_holding_above_max_r(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    # COLD is green on day 22: a cap at 0.05R keeps it.
    assert _rotate(spy=_spy(), rotate_max_r=0.05).rotations == 0


def test_rotation_sells_a_losing_holding_inside_the_indicator_grace(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    # Bought on day 20, two sessions old and red on day 22. The old rule waited
    # out the indicator exit's grace; this one only asks it was not bought today.
    tail = [99.5, 99.2] + [99.2] * 7
    (swap,) = _rotate(_rotation_book(tail, cold_signal=20), spy=_spy()).trades
    assert swap.rule == "rotate" and swap.exit_price == Decimal("99.2")


def test_rotation_needs_the_candidate_to_beat_the_holdings_entry_score(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    # 0.9 against COLD's 0.5 entry: a 0.4 margin. Asking 0.5 keeps COLD.
    assert _rotate(spy=_spy(), rotate_margin=0.5).rotations == 0
    assert _rotate(spy=_spy(), rotate_margin=0.4).rotations == 1


def test_rotation_needs_a_green_market_and_fails_closed(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    assert _rotate(spy=_spy(rising=False)).rotations == 0
    assert _rotate().rotations == 0  # no SPY bars at all
    assert _rotate(spy=_spy(n=50)).rotations == 0  # too short for a 100-day
    # Switched off, the market is not consulted.
    assert _rotate(rotate_regime_sma=0).rotations == 1


def _intraday_rotation_book(cold_signal: int, hot_signal: int) -> dict[str, list[Bar]]:
    """Two 5-minute sessions (156 bars; the second opens at bar 78). COLD
    signals at `cold_signal` at a middling score, climbs 0.5 over five bars and
    slips back 0.2; HOT signals at `hot_signal`, strongly."""
    from tests.test_engine import make_intraday_bars

    n = 156
    cold = [100.0] * (cold_signal + 1)
    cold += [100.1, 100.2, 100.3, 100.4, 100.5]
    cold += [100.3] * (n - len(cold))
    cold_vol = [8 if i == cold_signal else 1_000 for i in range(n)]
    hot_vol = [7 if i == hot_signal else 1_000 for i in range(n)]
    return {
        "COLD": list(make_intraday_bars(cold, volumes=cold_vol)),
        "HOT": list(make_intraday_bars([50.0] * n, volumes=hot_vol)),
    }


SECOND_SESSION = 78  # 09:30 on the second session; +6 = 10:00, +12 = 10:30


def test_rotation_waits_rotate_after_minutes_into_the_session(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    spy = _spy(last=date(2024, 9, 12))
    at_ten = _intraday_rotation_book(20, SECOND_SESSION + 6)
    assert _rotate(at_ten, spy=spy, timeframe="5m").rotations == 0
    assert _rotate(at_ten, spy=spy, timeframe="5m", rotate_after_minutes=0).rotations == 1
    at_half_past = _intraday_rotation_book(20, SECOND_SESSION + 12)
    assert _rotate(at_half_past, spy=spy, timeframe="5m").rotations == 1


def test_rotation_never_sells_a_position_opened_this_session(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    spy = _spy(last=date(2024, 9, 12))
    today = _intraday_rotation_book(SECOND_SESSION + 1, SECOND_SESSION + 18)
    assert _rotate(today, spy=spy, timeframe="5m").rotations == 0
    yesterday = _intraday_rotation_book(SECOND_SESSION - 30, SECOND_SESSION + 18)
    assert _rotate(yesterday, spy=spy, timeframe="5m").rotations == 1


def _spy_turning(on: date, up: bool, n: int = 150) -> list[DailyBar]:
    """SPY that sits one side of its 100-day through the session before `on`
    and jumps to the other side ON `on`: which side the rotation sees says
    whether it read that day's bar."""
    base = _spy(rising=not up, n=n, last=on - timedelta(days=1))
    return [*base, bar(on, 0, 0, 0, 1_000.0 if up else 1.0)]


def test_rotation_market_check_daily_reads_the_close_it_decides_at(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    swap_day = date(2024, 1, 23)  # day 22, HOT's signal bar
    # A daily walk decides at the close, so the swap day's own SPY bar counts.
    assert _rotate(spy=_spy_turning(swap_day, up=True)).rotations == 1
    assert _rotate(spy=_spy_turning(swap_day, up=False)).rotations == 0
    # A bar dated after the swap day is never read.
    assert _rotate(spy=_spy_turning(swap_day + timedelta(days=1), up=True)).rotations == 0


def test_rotation_market_check_intraday_never_reads_todays_daily_bar(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    book = _intraday_rotation_book(20, SECOND_SESSION + 12)  # swap at 10:30 on 09-13
    today, yesterday = date(2024, 9, 13), date(2024, 9, 12)
    # Today's daily bar is not written at 10:30: a jump in it must not count,
    # either way. Only settled sessions decide.
    assert _rotate(book, spy=_spy_turning(today, up=True), timeframe="5m").rotations == 0
    assert _rotate(book, spy=_spy_turning(today, up=False), timeframe="5m").rotations == 1
    # The same jump one session earlier is settled, and does count.
    assert _rotate(book, spy=_spy_turning(yesterday, up=True), timeframe="5m").rotations == 1


def _gated(book: Mapping[str, Sequence[Bar]], spy: list[DailyBar], timeframe: str = DAILY) -> int:
    """Entries taken with the regime entry gate on SPY's 100-day."""
    params = {**DEFAULT_EXIT_PARAMS, "regime_sma": 100.0, "regime_vix_max": 0.0}
    result = run(
        book,
        strategies=["scripted"],
        max_positions=1,
        exit_params=params,
        timeframe=timeframe,
        regime_bars={"SPY": spy},
    )
    return _entries(result)


def test_regime_gate_intraday_reads_yesterdays_close_not_todays(monkeypatch):
    """SB-1942: a 09:35 scan has yesterday's settled close, never the 16:00 one.
    The intraday walk's entry gate must decide off the same, either way."""
    from tests.test_engine import make_intraday_bars
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    vols = [7 if i == SECOND_SESSION + 1 else 1_000 for i in range(156)]  # 09:35, 09-13
    book = {"HOT": list(make_intraday_bars([50.0] * 156, volumes=vols))}
    today, yesterday = date(2024, 9, 13), date(2024, 9, 12)
    # Yesterday under the 100-day, today's close jumps above it: still blocked.
    assert _gated(book, _spy_turning(today, up=True), timeframe="5m") == 0
    # Yesterday above, today's close crashes under: the entry goes through.
    assert _gated(book, _spy_turning(today, up=False), timeframe="5m") == 1
    # The same jump one session earlier is settled, and does count.
    assert _gated(book, _spy_turning(yesterday, up=True), timeframe="5m") == 1
    assert _gated(book, _spy_turning(yesterday, up=False), timeframe="5m") == 0


def test_regime_gate_daily_reads_the_close_it_decides_at(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    book = _pyramid_book(signal_days=(15,))
    signal_day = date(2024, 1, 16)  # day 15
    # A daily walk decides at the close, so the signal day's own SPY bar counts.
    assert _gated(book, _spy_turning(signal_day, up=True)) == 1
    assert _gated(book, _spy_turning(signal_day, up=False)) == 0


def _vix(level: float, last: date = date(2024, 1, 30), n: int = 60) -> list[DailyBar]:
    return [bar(last - timedelta(days=n - 1 - i), level, level, level, level) for i in range(n)]


def _rotate_vix(vix: list[DailyBar] | None, **params: float) -> BacktestResult:
    regime_bars: dict[str, list[DailyBar]] = {"SPY": _spy()}
    if vix is not None:
        regime_bars["^VIX"] = vix
    return run(
        _rotation_book(),
        strategies=["scripted"],
        max_positions=1,
        exit_params={
            **DEFAULT_EXIT_PARAMS,
            "rotate_min_score": 0.5,
            "regime_vix_max": 30.0,
            **params,
        },
        regime_bars=regime_bars,
    )


def test_rotation_with_a_vix_ceiling_fails_closed_on_missing_vix(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    # The entry gate steps aside on missing VIX (COLD is still bought); the
    # rotation licence does not.
    missing = _rotate_vix(None)
    assert missing.rotations == 0 and [t.symbol for t in missing.trades] == ["COLD"]
    assert _rotate_vix(_vix(15.0)).rotations == 1
    # rotate_regime_sma=0 drops only the SPY half: the VIX ceiling still
    # binds, and still fails closed (SB-1938 review).
    assert _rotate_vix(None, rotate_regime_sma=0).rotations == 0
    assert _rotate_vix(_vix(15.0), rotate_regime_sma=0).rotations == 1
    assert _rotate_vix(_vix(42.0), rotate_regime_sma=0).rotations == 0
    # No ceiling and no trend period: nothing to consult.
    assert _rotate_vix(None, rotate_regime_sma=0, regime_vix_max=0).rotations == 1


def test_rotation_vix_ceiling_survives_no_regime_via_rotate_vix_max(monkeypatch):
    """--no-regime zeroes regime_vix_max for the entry gate; simulate is handed
    the ceiling separately so the rotation rule does not change with it."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())

    def go(vix: list[DailyBar]) -> BacktestResult:
        return run(
            _rotation_book(),
            strategies=["scripted"],
            max_positions=1,
            exit_params={**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5, "regime_vix_max": 0.0},
            regime_bars={"SPY": _spy(), "^VIX": vix},
            rotate_vix_max=30.0,
        )

    assert go(_vix(42.0)).rotations == 0
    assert go(_vix(15.0)).rotations == 1


def _rotation_home(
    conn: duckdb.DuckDBPyConnection, exit_params: dict[str, float], vix: float | None = None
) -> None:
    """An engine on the rotation book, SPY rising, its config's exit_params
    stored exactly as given — as an older home's would be, never merged with
    the keys added since."""
    provider = FakeProvider()
    for symbol in ("COLD", "HOT", "SPY", "^VIX"):
        provider.add_symbol(symbol, price="100.00")
    engine = EngineService(conn, provider)
    engine.init(symbols=["COLD", "HOT"], strategies=["scripted"], max_positions=1)
    engine.ensure_regime_instruments()
    series: dict[str, list[DailyBar]] = {**_rotation_book(), "SPY": _spy()}
    if vix is not None:
        series["^VIX"] = _vix(vix)
    for symbol, bars in series.items():
        instrument = InstrumentRepo(conn).get_by_symbol(symbol)
        assert instrument is not None
        PriceRepo(conn).upsert_daily(instrument.id, bars)
    conn.execute("UPDATE engine_config SET exit_params = ?", [json.dumps(exit_params)])


def test_service_rotation_reads_defaults_a_stored_config_lacks(
    conn: duckdb.DuckDBPyConnection, monkeypatch
):
    """A home created before the rotate_* keys stores none of them. The service
    and simulate must resolve them the same way, or the service skips loading
    SPY while simulate demands a 100-day trend from it, and nothing rotates."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    old = {k: v for k, v in DEFAULT_EXIT_PARAMS.items() if not k.startswith("rotate_")}
    _rotation_home(conn, old)
    result = BacktestService(conn).run(params_override={"rotate_min_score": 0.5})
    assert not any(line.startswith("rotation:") for line in result.skipped)
    assert result.rotations == 1


def test_service_no_regime_keeps_the_rotation_vix_ceiling(
    conn: duckdb.DuckDBPyConnection, monkeypatch
):
    """--no-regime switches the ENTRY gate off. The rotation's VIX ceiling is
    its own rule, so VIX is still loaded for it and still read."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    _rotation_home(conn, {**DEFAULT_EXIT_PARAMS, "regime_vix_max": 30.0}, vix=42.0)
    service = BacktestService(conn)
    spiked = service.run(regime_filter=False, params_override={"rotate_min_score": 0.5})
    assert spiked.rotations == 0
    assert [t.symbol for t in spiked.trades] == ["COLD"]  # the entry gate stayed off

    calm = {**DEFAULT_EXIT_PARAMS, "regime_vix_max": 30.0}
    conn.execute("UPDATE engine_config SET exit_params = ?", [json.dumps(calm)])
    vix = InstrumentRepo(conn).get_by_symbol("^VIX")
    assert vix is not None
    PriceRepo(conn).upsert_daily(vix.id, _vix(15.0))
    calmed = service.run(regime_filter=False, params_override={"rotate_min_score": 0.5})
    assert calmed.rotations == 1


def test_rotation_only_sells_for_a_candidate_that_can_be_bought(monkeypatch):
    """The sale is justified by the strongest candidate. When that one cannot
    be sized (no ATR: a zero-range series), nothing is sold, and a weaker
    signal on the same bar does not get a slot through the back door."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    book = _rotation_book()
    start = date(2024, 1, 1)
    # HOT: zero-range bars, so ATR is 0 and plan_entry refuses it.
    book["HOT"] = [
        bar(start + timedelta(days=i), 50.0, 50.0, 50.0, 50.0, 7 if i == 22 else 1_000)
        for i in range(30)
    ]
    # WARM: an ordinary middling signal on the same bar.
    book["WARM"] = [
        bar(start + timedelta(days=i), 20.0, 21.0, 19.0, 20.0, 8 if i == 22 else 1_000)
        for i in range(30)
    ]
    result = _rotate(book, spy=_spy())
    assert result.rotations == 0
    assert [(t.symbol, t.rule) for t in result.trades] == [("COLD", "time")]
    assert result.open_at_end == 0


def test_rotation_never_sells_the_name_it_would_buy(monkeypatch):
    """With pyramiding on, the strongest candidate can be the coldest holding's
    own name. Selling it would put it in just_closed and leave the slot empty."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    book = _rotation_book()
    del book["HOT"]
    cold = book["COLD"]
    cold[22] = cold[22].model_copy(update={"volume": 7})
    result = _rotate(book, spy=_spy(), max_per_symbol=2)
    assert result.rotations == 0
    assert all(t.rule != "rotate" for t in result.trades)


def test_rotation_with_settlement_needs_the_replacement_to_be_payable(monkeypatch):
    """T+1: the rotated sale's proceeds are pending. Without a bridge to front
    them the replacement could not be bought, so nothing is sold; with one, the
    swap happens and the slot is refilled at once."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())

    def go(bridge: Decimal) -> BacktestResult:
        return run(
            _rotation_book(),
            strategies=["scripted"],
            max_positions=1,
            exit_params={**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5},
            regime_bars={"SPY": _spy()},
            capital=Decimal("1000"),
            settlement=True,
            bridge=bridge,
        )

    blocked = go(Decimal(0))
    assert blocked.rotations == 0
    assert blocked.cash_blocked == 0
    assert [(t.symbol, t.rule) for t in blocked.trades] == [("COLD", "time")]

    bridged = go(Decimal("2000"))
    assert bridged.rotations == 1
    assert bridged.cash_blocked == 0
    assert [(t.symbol, t.rule) for t in bridged.trades] == [("COLD", "rotate")]
    assert bridged.open_at_end == 1  # HOT, bought with the bridged proceeds


def test_rotation_market_check_runs_once_a_session(monkeypatch):
    """Intraday, a full book weighs a rotation on every bar; the SPY/VIX read
    is per session, so it is computed once a session, not once a bar."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    calls: list[int] = []
    real = regime.is_green

    def counting(*args: Any, **kwargs: Any) -> bool:
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(regime, "is_green", counting)
    book = _intraday_rotation_book(20, SECOND_SESSION + 12)
    # HOT signals on ten bars of the second session; a falling SPY keeps the
    # market red, so every one of them weighs a swap and none happens.
    from tests.test_engine import make_intraday_bars

    burst = range(SECOND_SESSION + 1, SECOND_SESSION + 11)
    vols = [7 if i in burst else 1_000 for i in range(156)]
    book["HOT"] = list(make_intraday_bars([50.0] * 156, volumes=vols))
    spy = _spy(rising=False, last=date(2024, 9, 12))
    result = _rotate(book, spy=spy, timeframe="5m", rotate_after_minutes=0)
    assert result.rotations == 0
    assert len(calls) == 1


def _two_cold_intraday_book(hot_signals: tuple[int, int]) -> dict[str, list[Bar]]:
    """Three 5-minute sessions. COLD1 and COLD2 are bought in the first, at a
    middling score, and slip off their highs; HOT1 and HOT2 signal strongly at
    `hot_signals`."""
    from tests.test_engine import make_intraday_bars

    n = 234

    def cold(signal: int) -> list[Bar]:
        closes = [100.0] * (signal + 1) + [100.1, 100.2, 100.3, 100.4, 100.5]
        closes += [100.3] * (n - len(closes))
        vols = [8 if i == signal else 1_000 for i in range(n)]
        return list(make_intraday_bars(closes, volumes=vols))

    def hot(signal: int) -> list[Bar]:
        vols = [7 if i == signal else 1_000 for i in range(n)]
        return list(make_intraday_bars([50.0] * n, volumes=vols))

    return {
        "COLD1": cold(20),
        "COLD2": cold(25),
        "HOT1": hot(hot_signals[0]),
        "HOT2": hot(hot_signals[1]),
    }


def test_rotation_happens_at_most_once_a_session(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    spy = _spy(last=date(2024, 9, 13))

    def rotate(book: dict[str, list[Bar]]) -> BacktestResult:
        return run(
            book,
            strategies=["scripted"],
            max_positions=2,
            exit_params={**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5},
            regime_bars={"SPY": spy},
            timeframe="5m",
        )

    # Both strong signals in the second session: COLD2 is still eligible for
    # HOT2, but the session has had its swap.
    same = rotate(_two_cold_intraday_book((SECOND_SESSION + 12, SECOND_SESSION + 18)))
    assert same.rotations == 1
    # HOT2 a session later swaps too — it was the bound, not eligibility.
    later = rotate(_two_cold_intraday_book((SECOND_SESSION + 12, 2 * SECOND_SESSION + 18)))
    assert later.rotations == 2
    assert sorted(t.symbol for t in later.trades if t.rule == "rotate") == ["COLD1", "COLD2"]


# ------------------------------------------------------------ pyramiding (SB-1655)


class _ScriptedToo(_Scripted):
    key = "scripted2"


def _pyramid_book(signal_days: tuple[int, ...] = (15, 18, 21)) -> dict[str, list[DailyBar]]:
    """One flat name that signals on the given days: never near its stop or
    target, so every position it opens is still on the book at the end."""
    start = date(2024, 1, 1)
    return {
        "AMD": [
            bar(start + timedelta(days=i), 100.0, 101.0, 99.0, 100.0, 7 if i in signal_days else 1)
            for i in range(25)
        ]
    }


def _entries(result: BacktestResult) -> int:
    return len(result.trades) + result.open_at_end


def test_one_position_per_name_is_the_default(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    result = run(_pyramid_book(), strategies=["scripted"], max_positions=3)
    assert _entries(result) == 1
    assert result.max_per_symbol == 1 and result.pyramided == 0


def test_max_per_symbol_adds_to_a_held_name_up_to_the_cap(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    params = dict(DEFAULT_EXIT_PARAMS, max_per_symbol=2)
    result = run(_pyramid_book(), strategies=["scripted"], max_positions=3, exit_params=params)
    # Day 15 opens, day 18 adds, day 21 is refused: two is the cap, not three.
    assert _entries(result) == 2
    assert result.pyramided == 1
    assert result.max_per_symbol == 2


def test_a_held_name_still_needs_a_free_slot(monkeypatch):
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    params = dict(DEFAULT_EXIT_PARAMS, max_per_symbol=3)
    result = run(_pyramid_book(), strategies=["scripted"], max_positions=1, exit_params=params)
    assert _entries(result) == 1
    assert result.pyramided == 0


def test_two_rules_on_one_bar_open_one_position(monkeypatch):
    """A name gets one new entry per bar however many rules fire on it: two
    strategies agreeing is one signal, not a reason to double the size."""
    from trd.engine import REGISTRY

    monkeypatch.setitem(REGISTRY, "scripted", _Scripted())
    monkeypatch.setitem(REGISTRY, "scripted2", _ScriptedToo())
    params = dict(DEFAULT_EXIT_PARAMS, max_per_symbol=2)
    result = run(
        _pyramid_book((15,)),
        strategies=["scripted", "scripted2"],
        max_positions=3,
        exit_params=params,
    )
    assert _entries(result) == 1
    assert result.pyramided == 0

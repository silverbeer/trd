import json
import math
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import ClassVar

import duckdb
import pytest

from trd.engine import EXIT_RULES
from trd.engine import REGISTRY as STRATEGIES
from trd.engine import exits as exit_rules
from trd.engine.base import StrategyContext, StrategySignal, last_closed
from trd.errors import TrdError
from trd.models import (
    AccountType,
    DailyBar,
    EarningsDate,
    EngineMode,
    EnginePosition,
    InstrumentInfo,
    IntradayBar,
    PositionStatus,
)
from trd.repos import AccountRepo, EarningsRepo, InstrumentRepo, PriceRepo, TransactionRepo
from trd.services import EngineService
from trd.services.engine import DEFAULT_ENGINE_ACCOUNT, entry_cutoff
from trd.timeframes import DAILY

from .conftest import FakeProvider, mid_session

# ----------------------------------------------------------------- bar helpers


def make_bars(closes: list[float], volumes: Sequence[int | None] | None = None) -> list[DailyBar]:
    """Daily bars from a close series. High/low straddle the close by 0.5%."""
    start = date(2024, 1, 1)
    out: list[DailyBar] = []
    for i, close in enumerate(closes):
        value = Decimal(str(round(close, 4)))
        out.append(
            DailyBar(
                date=start + timedelta(days=i),
                open=value,
                high=Decimal(str(round(close * 1.005, 4))),
                low=Decimal(str(round(close * 0.995, 4))),
                close=value,
                volume=volumes[i] if volumes else 1_000_000,
            )
        )
    return out


def uptrend(n: int = 260, base: float = 100.0, drift: float = 0.004, wobble: float = 3.0):
    """A rising series that still has down days, so RSI lands in the mid range
    instead of pinning at 100 the way a straight line does."""
    return [base * (1 + drift * i) + wobble * math.sin(i / 3.0) for i in range(n)]


def downtrend(n: int = 260, base: float = 200.0):
    return [base * (1 - 0.002 * i) + 2 * math.sin(i / 3.0) for i in range(n)]


# ------------------------------------------------------------------ registries


def test_registries_are_populated():
    assert sorted(STRATEGIES) == [
        "breakout",
        "green_dot",
        "green_dot_bb",
        "macd_cross",
        "momentum",
        "pullback",
    ]
    assert [rule.key for rule in EXIT_RULES] == [
        "stop",
        "trail",
        # Before the target: it sells part of the position at the very level the
        # target would close all of.
        "scale_out",
        "target",
        "indicator",
        "time",
        "session_close",
    ]


def test_every_strategy_explains_itself():
    for strategy in STRATEGIES.values():
        assert strategy.description
        assert strategy.name


# ------------------------------------------------------------------ strategies


def ctx(bars: Sequence[DailyBar], timeframe: str = DAILY) -> StrategyContext:
    """A swing-engine context over one daily series.

    The trend series is the same bars minus the last one, which is what the
    scanner builds for a 1d engine: a rule is never shown the session it is
    deciding about as part of its own trend filter.
    """
    return StrategyContext(bars=bars, daily=bars[:-1], timeframe=timeframe)


def test_momentum_fires_in_an_uptrend():
    signal = STRATEGIES["momentum"].evaluate(ctx(make_bars(uptrend())))
    assert signal is not None
    assert signal.strategy == "momentum"
    assert 0 <= signal.score <= 1
    assert "200-day" in signal.reason


def test_momentum_silent_in_a_downtrend():
    assert STRATEGIES["momentum"].evaluate(ctx(make_bars(downtrend()))) is None


def test_momentum_skips_an_overbought_name():
    """A vertical line has RSI 100 — exactly the chase the rule refuses."""
    closes = [100 * (1.01**i) for i in range(260)]
    assert STRATEGIES["momentum"].evaluate(ctx(make_bars(closes))) is None


def test_breakout_needs_volume():
    closes = [100.0] * 60 + [101.0]  # a new 20-day high on ordinary volume
    quiet = make_bars(closes, volumes=[1_000_000] * 61)
    assert STRATEGIES["breakout"].evaluate(ctx(quiet)) is None

    loud = make_bars(closes, volumes=[1_000_000] * 60 + [3_000_000])
    signal = STRATEGIES["breakout"].evaluate(ctx(loud))
    assert signal is not None
    assert "average volume" in signal.reason


def test_breakout_needs_a_new_high():
    closes = [100.0] * 60 + [99.0]
    bars = make_bars(closes, volumes=[1_000_000] * 60 + [5_000_000])
    assert STRATEGIES["breakout"].evaluate(ctx(bars)) is None


def test_pullback_fires_on_a_dip_that_turns_up():
    closes = uptrend(240)
    closes += [closes[-1] * 0.93, closes[-1] * 0.88, closes[-1] * 0.86, closes[-1] * 0.90]
    signal = STRATEGIES["pullback"].evaluate(ctx(make_bars(closes)))
    assert signal is not None
    assert "turned up" in signal.reason


def test_pullback_ignores_a_dip_still_falling():
    closes = uptrend(240)
    closes += [closes[-1] * 0.93, closes[-1] * 0.88, closes[-1] * 0.84, closes[-1] * 0.80]
    assert STRATEGIES["pullback"].evaluate(ctx(make_bars(closes))) is None


def test_macd_cross_fires_on_the_flip_bar():
    """Dip then recover inside an uptrend: the histogram crosses back through zero."""
    closes = uptrend(240)
    closes += [closes[-1] * f for f in (0.95, 0.93, 0.92, 0.93, 0.96, 1.00, 1.04, 1.07)]
    bars = make_bars(closes)
    fired = [
        i
        for i in range(len(closes) - 8, len(closes))
        if STRATEGIES["macd_cross"].evaluate(ctx(bars[: i + 1])) is not None
    ]
    assert fired, "expected the MACD histogram to cross up somewhere in the recovery"


def test_strategies_return_none_below_min_bars():
    short = make_bars(uptrend(30))
    for strategy in STRATEGIES.values():
        if strategy.warmup_bars(DAILY) > len(short):
            continue
        strategy.evaluate(ctx(short))  # must not raise


# ------------------------------------------------------------------ exit rules


def _position(**overrides) -> EnginePosition:
    """Entry 100, stop 90, target 120 — one R is 10, so the numbers stay readable."""
    base = EnginePosition(
        id=1,
        account_id=1,
        instrument_id=1,
        strategy="momentum",
        opened_at=datetime(2024, 6, 1, 10, 0),
        entry_price=Decimal("100"),
        quantity=Decimal("10"),
        stop_price=Decimal("90"),
        target_price=Decimal("120"),
        atr_at_entry=Decimal("5"),
        trail_high=Decimal("100"),
        bars_held=0,
    )
    return base.model_copy(update=overrides)


PARAMS = exit_rules.DEFAULT_EXIT_PARAMS
# Any mid-session moment: the clock only matters to session_close, which is off
# unless flat_at_minute is set.
MIDDAY = datetime(2024, 9, 16, 12, 0)


def test_stop_fires_at_or_below_the_stop():
    bars = make_bars(uptrend())
    assert (
        exit_rules.StopLoss().check(_position(), bars, bars, Decimal("91"), PARAMS, MIDDAY, DAILY)
        is None
    )
    hit = exit_rules.StopLoss().check(_position(), bars, bars, Decimal("90"), PARAMS, MIDDAY, DAILY)
    assert hit is not None and hit.rule == "stop"


def test_target_fires_at_or_above_the_target():
    bars = make_bars(uptrend())
    assert (
        exit_rules.ProfitTarget().check(
            _position(), bars, bars, Decimal("119"), PARAMS, MIDDAY, DAILY
        )
        is None
    )
    hit = exit_rules.ProfitTarget().check(
        _position(), bars, bars, Decimal("120"), PARAMS, MIDDAY, DAILY
    )
    assert hit is not None and hit.rule == "target"


def test_trailing_stop_waits_until_it_beats_the_initial_stop():
    bars = make_bars(uptrend())
    # trail_high 100, ATR 5, mult 3 -> trail stop 85, below the initial 90: inactive.
    early = _position(trail_high=Decimal("100"))
    assert (
        exit_rules.TrailingStop().check(early, bars, bars, Decimal("86"), PARAMS, MIDDAY, DAILY)
        is None
    )
    # trail_high 130 -> trail stop 115, now the tighter of the two.
    late = _position(trail_high=Decimal("130"))
    assert (
        exit_rules.TrailingStop().check(late, bars, bars, Decimal("116"), PARAMS, MIDDAY, DAILY)
        is None
    )
    hit = exit_rules.TrailingStop().check(late, bars, bars, Decimal("115"), PARAMS, MIDDAY, DAILY)
    assert hit is not None and hit.rule == "trail"
    assert "gave back" in hit.reason


def test_time_exit_fires_after_max_sessions():
    bars = make_bars(uptrend())
    assert (
        exit_rules.TimeExit().check(
            _position(bars_held=9), bars, bars, Decimal("101"), PARAMS, MIDDAY, DAILY
        )
        is None
    )
    hit = exit_rules.TimeExit().check(
        _position(bars_held=10), bars, bars, Decimal("101"), PARAMS, MIDDAY, DAILY
    )
    assert hit is not None and hit.rule == "time"


def test_indicator_exit_fires_when_the_settled_close_loses_the_20_session_average():
    closes = uptrend()
    sma20 = sum(closes[-20:]) / 20
    closes[-1] = sma20 * 0.9  # the last *settled* bar closes under its average
    bars = make_bars(closes)
    hit = exit_rules.IndicatorExit().check(
        _position(bars_held=3), bars, bars, bars[-1].close, PARAMS, MIDDAY, DAILY
    )
    assert hit is not None and hit.rule == "indicator"
    assert "20-session" in hit.reason


def test_indicator_exit_ignores_a_live_price_that_has_not_closed_yet():
    """SB-784. The rule says "closed below the 20-session average" — so a quote
    that dips under it mid-session is not yet that statement.

    Live on 2026-08-19 three positions were sold between 09:31 and 09:36 on
    readings taken from six minutes of trade. The backtest never reproduced it,
    because a replay only ever holds settled bars — so the rule that validated
    over 3,603 trades was not the rule that was running."""
    bars = make_bars(uptrend())  # every settled close above its average
    sma20 = sum(float(b.close) for b in bars[-20:]) / 20
    plunging = Decimal(str(sma20 * 0.9))  # the forming bar, far below it

    assert (
        exit_rules.IndicatorExit().check(
            _position(bars_held=3), bars, bars, plunging, PARAMS, MIDDAY, DAILY
        )
        is None
    )
    # The stop is unaffected: capital protection never waits for a close.
    stopped = exit_rules.StopLoss().check(
        _position(), bars, bars, Decimal("90"), PARAMS, MIDDAY, DAILY
    )
    assert stopped is not None and stopped.rule == "stop"


def test_indicator_exit_declines_while_nothing_has_settled_yet():
    """First bar of a series: there is no close to judge, and the safe answer is
    to decline rather than to read the bar that is still moving."""
    bars = make_bars(uptrend())
    assert (
        exit_rules.IndicatorExit().check(
            _position(bars_held=3), bars, [], bars[-1].close, PARAMS, MIDDAY, DAILY
        )
        is None
    )


def test_indicator_exit_gives_a_new_entry_room_to_breathe():
    """A pullback buys below the 20-day. Without the grace period this rule would
    sell it back on the very next scan for a zero-P&L round trip."""
    bars = make_bars(uptrend())
    sma20 = sum(float(b.close) for b in bars[-20:]) / 20
    below = Decimal(str(sma20 * 0.9))
    for held in (0, 1, 2):
        assert (
            exit_rules.IndicatorExit().check(
                _position(bars_held=held), bars, bars, below, PARAMS, MIDDAY, DAILY
            )
            is None
        )


def test_the_stop_still_runs_during_the_indicator_grace_period():
    """Grace applies to indicator exits only — capital protection never pauses."""
    bars = make_bars(uptrend())
    decision = exit_rules.evaluate(
        _position(bars_held=0), bars, bars, Decimal("89"), PARAMS, MIDDAY, DAILY
    )
    assert decision is not None and decision.rule == "stop"


def test_capital_protection_runs_before_profit_taking():
    """A bar that trips both the stop and the target reports the stop."""
    bars = make_bars(uptrend())
    position = _position(stop_price=Decimal("130"), target_price=Decimal("120"))
    decision = exit_rules.evaluate(position, bars, bars, Decimal("125"), PARAMS, MIDDAY, DAILY)
    assert decision is not None and decision.rule == "stop"


# --------------------------------------------------------------------- service


def seed(conn: duckdb.DuckDBPyConnection, symbol: str, bars: list[DailyBar]) -> int:
    repo = InstrumentRepo(conn)
    instrument = repo.get_by_symbol(symbol) or repo.insert(
        InstrumentInfo(symbol=symbol, name=symbol)
    )
    PriceRepo(conn).upsert_daily(instrument.id, bars)
    return instrument.id


SESSION_MINUTES = 390  # 09:30 to 16:00


def intraday_slots(n: int, minutes: int = 5, last_session: date = date(2024, 9, 13)):
    """The last `n` bar instants on a `minutes` grid, ending at `last_session`'s
    close. Weekends skipped, because a bar grid that includes them would let a
    rule see a session the market never had."""
    slots: list[datetime] = []
    day = last_session
    per_session = SESSION_MINUTES // minutes
    while len(slots) < n:
        if day.weekday() < 5:
            start = datetime.combine(day, dtime(9, 30))
            slots = [start + timedelta(minutes=minutes * i) for i in range(per_session)] + slots
        day -= timedelta(days=1)
    return slots[-n:]


def make_intraday_bars(
    closes: list[float], minutes: int = 5, volumes: list[int] | None = None
) -> list[IntradayBar]:
    """Intraday bars from a close series, on a real session grid."""
    stamps = intraday_slots(len(closes), minutes)
    out: list[IntradayBar] = []
    for i, close in enumerate(closes):
        value = Decimal(str(round(close, 4)))
        out.append(
            IntradayBar(
                ts=stamps[i],
                open=value,
                high=Decimal(str(round(close * 1.005, 4))),
                low=Decimal(str(round(close * 0.995, 4))),
                close=value,
                volume=volumes[i] if volumes else 1_000_000,
            )
        )
    return out


def trend_daily(
    end_price: float = 100.0,
    last_session: date = date(2024, 9, 13),
    sessions: int = 260,
    rising: bool = True,
) -> list[DailyBar]:
    """A daily history arriving at `end_price`, ending before `last_session`.

    An intraday engine reads its trend filter off daily bars — 200 sessions of
    5-minute bars is 15,600 of them, more than any provider serves. The two
    series have to tell one coherent story, because they are one instrument: a
    daily history at a different price level than the intraday bars would fail
    `price > sma50 > sma200` for a reason that has nothing to do with the rule.
    So this walks steadily into the level the intraday series starts at.

    `rising=False` arrives at the same place from above — a name in a downtrend
    whose price now sits below its own averages, which is what the trend filter
    is supposed to refuse.
    """
    span = (0.55, 1.0) if rising else (1.8, 1.0)
    closes = [
        end_price * (span[0] + (span[1] - span[0]) * i / (sessions - 1)) for i in range(sessions)
    ]
    bars = make_bars(closes)
    shift = (last_session - timedelta(days=1) - bars[-1].date).days
    return [b.model_copy(update={"date": b.date + timedelta(days=shift)}) for b in bars]


def seed_intraday(
    conn: duckdb.DuckDBPyConnection,
    symbol: str,
    bars: list[IntradayBar],
    timeframe: str = "5m",
    daily: list[DailyBar] | None = None,
) -> int:
    repo = InstrumentRepo(conn)
    instrument = repo.get_by_symbol(symbol) or repo.insert(
        InstrumentInfo(symbol=symbol, name=symbol)
    )
    prices = PriceRepo(conn)
    prices.upsert_intraday(instrument.id, timeframe, bars)
    # Both series, the way `trd sync` stores them for an intraday engine: the
    # bars it trades on, and the daily history its trend filter reads. The daily
    # history leads into the intraday series' opening level so the two describe
    # the same instrument.
    if daily is None:
        daily = trend_daily(float(bars[0].close), last_session=bars[0].ts.date())
    prices.upsert_daily(instrument.id, daily)
    return instrument.id


@pytest.fixture
def engine(conn: duckdb.DuckDBPyConnection, provider: FakeProvider) -> EngineService:
    return EngineService(conn, provider)


def test_init_creates_a_simulation_account_and_universe(engine, provider):
    provider.add_symbol("AAA", price="100")
    provider.add_symbol("BBB", price="50")
    config, account, universe = engine.init(symbols=["AAA", "BBB"])
    assert account.type == AccountType.SIMULATION
    assert account.name == DEFAULT_ENGINE_ACCOUNT
    assert universe == ["AAA", "BBB"]
    assert sorted(config.strategies) == ["breakout", "macd_cross", "momentum", "pullback"]
    assert config.exit_params["target_r"] == 2.0


def test_init_refuses_a_real_account(engine, conn):
    AccountRepo(conn).create("brokerage", AccountType.REAL)
    with pytest.raises(TrdError, match="real account"):
        engine.init(account_name="brokerage", symbols=[])


def test_init_rejects_unknown_strategies(engine):
    with pytest.raises(TrdError, match="Unknown strategies"):
        engine.init(symbols=[], strategies=["moonshot"])


def test_scan_without_config_is_a_clean_error(engine):
    with pytest.raises(TrdError, match="No engine configured"):
        engine.scan(at=mid_session())


def test_scan_opens_a_position_and_records_a_txn(engine, provider, conn):
    bars = make_bars(uptrend())
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(result.opened) == 1
    fill = result.opened[0]
    assert fill.symbol == "AAA"
    assert fill.strategy == "momentum"
    assert fill.quantity > 0

    account = engine.account()
    txns = TransactionRepo(conn).list_chronological(account.id)
    assert len(txns) == 1 and txns[0].side == "buy"
    assert txns[0].quantity == fill.quantity

    positions = engine.position_rows(open_only=True)
    assert len(positions) == 1
    position = positions[0].position
    assert position.stop_price < position.entry_price < position.target_price
    # Target sits exactly 2R above entry.
    assert position.target_price - position.entry_price == position.risk_per_share * 2


def test_a_second_scan_on_the_same_bar_does_not_double_up(engine, provider, conn):
    bars = make_bars(uptrend())
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    first = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    second = engine.scan(at=datetime(2024, 9, 16, 10, 1))
    assert len(first.opened) == 1
    assert second.opened == []
    assert second.signals == []  # the signal was stored once, on the first pass
    assert len(engine.position_rows(open_only=True)) == 1
    assert len(engine.signal_rows()) == 1


def test_max_positions_caps_new_entries(engine, provider, conn):
    for symbol in ("AAA", "BBB", "CCC"):
        bars = make_bars(uptrend())
        provider.add_symbol(symbol, price=str(float(bars[-1].close)))
        seed(conn, symbol, bars)
    engine.init(
        symbols=["AAA", "BBB", "CCC"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        max_positions=2,
    )
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(result.opened) == 2
    assert len(result.signals) == 3  # all three fired; only two fit
    assert result.capacity == 0


def test_no_paper_logs_signals_without_filling(engine, provider, conn):
    bars = make_bars(uptrend())
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(paper=False, at=datetime(2024, 9, 16, 10, 0))
    assert len(result.signals) == 1
    assert result.opened == []
    assert engine.position_rows(open_only=True) == []
    assert TransactionRepo(conn).list_chronological(engine.account().id) == []


def test_scan_closes_a_position_when_the_stop_breaks(engine, provider, conn):
    bars = make_bars(uptrend())
    entry = float(bars[-1].close)
    provider.add_symbol("AAA", price=str(entry))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))
    engine.scan(at=datetime(2024, 9, 16, 10, 0))

    position = engine.position_rows(open_only=True)[0].position
    provider.add_symbol("AAA", price=str(float(position.stop_price) - 1))
    result = engine.scan(at=datetime(2024, 9, 16, 15, 0))

    assert len(result.closed) == 1
    closed = result.closed[0]
    assert closed.rule == "stop"
    assert closed.pnl is not None and closed.pnl < 0
    assert closed.r_multiple is not None and closed.r_multiple < -1

    txns = TransactionRepo(conn).list_chronological(engine.account().id)
    assert [t.side for t in txns] == ["buy", "sell"]
    rows = engine.position_rows(open_only=False)
    assert rows[0].position.status == PositionStatus.CLOSED
    assert rows[0].position.exit_reason


def test_report_scores_each_strategy(engine, provider, conn):
    bars = make_bars(uptrend())
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))
    engine.scan(at=datetime(2024, 9, 16, 10, 0))

    position = engine.position_rows(open_only=True)[0].position
    provider.add_symbol("AAA", price=str(float(position.stop_price) - 1))
    engine.scan(at=datetime(2024, 9, 16, 15, 0))

    stats = engine.report()
    assert len(stats) == 1
    stat = stats[0]
    assert stat.strategy == "momentum"
    assert stat.trades == 1
    assert stat.losses == 1
    assert stat.win_rate == 0
    assert stat.avg_r is not None and stat.avg_r < 0
    assert stat.total_pnl < 0


def test_missing_history_is_reported_not_crashed(engine, provider, conn):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["momentum"])
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert result.opened == []
    assert any("no price history" in line for line in result.skipped)


def test_short_history_names_the_missing_bars(engine, provider, conn):
    bars = make_bars(uptrend(40))
    # A live price of its own, so the run reaches the bar-count check instead of
    # stopping at the stale-quote guard — this series ends long before `at`.
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 1.01))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"])
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert result.opened == []
    assert any("momentum needs 201" in line for line in result.skipped)


def test_live_quote_forms_todays_bar(engine, provider, conn):
    """The engine reacts intraday: the same stored history plus a different live
    quote fills at the live price, not the stored close."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    live = float(bars[-1].close) * 0.998
    provider.add_symbol("AAA", price=str(live))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(result.opened) == 1
    assert result.opened[0].price == provider.quotes["AAA"].price
    assert result.opened[0].price != bars[-1].close


def test_live_quote_can_push_a_name_out_of_the_setup(engine, provider, conn):
    """The same history that fires at the stored close goes quiet once the live
    quote lifts RSI above 70 — the rule refuses to chase, intraday included."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 1.02))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert result.signals == []
    assert result.opened == []


# ------------------------------------------------------------- stale quotes


def test_a_quote_that_is_only_yesterdays_close_takes_no_entry(engine, provider, conn):
    """A name that has not printed yet still answers a quote request — with the
    prior close. Trading that builds the whole position on a price that never
    existed, so the pass skips the symbol and says why."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    # One day past the last stored bar: today's bar would be synthetic.
    result = engine.scan(at=datetime(2024, 9, 17, 9, 30))

    assert result.opened == []
    assert result.signals == []  # the signal itself would be an artifact
    assert any("no trade print yet today" in line for line in result.skipped)


def test_a_missing_quote_is_not_treated_as_a_flat_day(engine, provider, conn):
    """No quote at all is the same fiction as a stale one: filling at the stored
    close prices a trade off a bar that has not happened."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))
    provider.drop_quote("AAA")

    result = engine.scan(at=datetime(2024, 9, 17, 9, 30))

    assert result.opened == []
    assert any("no trade print yet today" in line for line in result.skipped)


def test_a_real_bar_for_today_lets_a_matching_quote_through(engine, provider, conn):
    """Once today's bar is real, a quote equal to its close is a flat tape, not a
    stale feed — the guard must not swallow it."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    # bars[-1].date IS 2024-09-16, so the stored series already covers today.
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1


# ---------------------------------------------------------- fractional sizing


def test_position_size_is_filled_exactly_with_fractional_shares(engine, provider, conn):
    """Flooring to whole shares un-fixes fixed-dollar sizing. $1000 into a $340
    name is 2.94 shares, not 2 — otherwise the slot is silently 68% funded."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    live = Decimal(str(round(float(bars[-1].close) * 0.998, 4)))
    provider.add_symbol("AAA", price=str(live))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("1000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1
    quantity = result.opened[0].quantity
    assert quantity != quantity.to_integral_value()  # genuinely fractional
    # The slot is funded to the cent, not to the nearest whole share.
    assert abs(quantity * live - Decimal("1000")) < Decimal("0.01")
    assert quantity.as_tuple().exponent >= -6  # 6dp, inside DECIMAL(24, 8)


def test_a_share_priced_above_the_slot_is_still_tradeable(engine, provider, conn):
    """A share priced above the whole slot — SNDK at $1278 against $1000 — used to
    be dropped from the universe without ever surfacing as a signal. It buys a
    fraction of a share now."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    live = Decimal(str(round(float(bars[-1].close) * 0.998, 4)))
    provider.add_symbol("AAA", price=str(live))
    # A slot smaller than one share, the same shape as $1000 against SNDK.
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=live / 2)

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1
    assert result.opened[0].quantity < 1
    assert result.skipped == []


# --------------------------------------------------------- earnings blackout


def seed_earnings(conn: duckdb.DuckDBPyConnection, instrument_id: int, when: date) -> None:
    EarningsRepo(conn).upsert(instrument_id, [EarningsDate(date=when, eps_estimate=None)])


def test_a_print_inside_the_blackout_holds_the_signal_back(engine, provider, conn):
    """The signal is real — good data, rule genuinely fired — so it is still
    recorded. What the blackout withholds is the entry, because a gap jumps the
    stop and the trade would not risk the 1R its R-multiple claims."""
    bars = make_bars(uptrend())
    instrument_id = seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    seed_earnings(conn, instrument_id, date(2024, 9, 18))  # 2 days out
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert result.opened == []
    assert len(result.signals) == 1  # fired and logged, just not acted on
    assert any("earnings in 2d" in line for line in result.skipped)
    assert engine.position_rows(open_only=True) == []


def test_a_print_outside_the_blackout_trades_normally(engine, provider, conn):
    bars = make_bars(uptrend())
    instrument_id = seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    seed_earnings(conn, instrument_id, date(2024, 9, 30))  # 14 days out
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1


def test_the_day_after_a_print_is_tradeable_again(engine, provider, conn):
    """Deliberate: the gap-and-volume day is exactly what breakout exists to
    catch. The blackout removes the coin flip, not the setup it creates."""
    bars = make_bars(uptrend())
    instrument_id = seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    seed_earnings(conn, instrument_id, date(2024, 9, 15))  # reported yesterday
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1


def test_a_zero_blackout_disables_the_guard(engine, provider, conn):
    bars = make_bars(uptrend())
    instrument_id = seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    seed_earnings(conn, instrument_id, date(2024, 9, 16))  # reporting today
    engine.init(
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        earnings_blackout_days=0,
    )

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1


def test_a_name_with_no_known_earnings_date_is_unaffected(engine, provider, conn):
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))

    assert len(result.opened) == 1


def test_blackout_days_cannot_be_negative(engine):
    with pytest.raises(TrdError, match="cannot be negative"):
        engine.init(symbols=[], earnings_blackout_days=-1)


# ------------------------------------------------------------ session close


DAY_PARAMS = {**exit_rules.DEFAULT_EXIT_PARAMS, "flat_at_minute": 1555.0}


def test_session_close_is_off_by_default():
    """A swing engine is built to carry overnight — the rule must stay dormant
    unless a day-mode engine switches it on."""
    bars = make_bars(uptrend())
    late = datetime(2024, 9, 16, 15, 59)
    assert (
        exit_rules.SessionClose().check(
            _position(), bars, bars, Decimal("101"), PARAMS, late, DAILY
        )
        is None
    )


def test_session_close_fires_at_the_flat_time():
    bars = make_bars(uptrend())
    rule = exit_rules.SessionClose()
    # Opened this morning: the only thing under test here is the clock. A
    # position from an earlier session is closed on sight instead, which is a
    # different rule and has its own test.
    today = _position(opened_at=datetime(2024, 9, 16, 9, 35))
    before = datetime(2024, 9, 16, 15, 54)
    assert rule.check(today, bars, bars, Decimal("101"), DAY_PARAMS, before, DAILY) is None
    hit = rule.check(
        today, bars, bars, Decimal("101"), DAY_PARAMS, datetime(2024, 9, 16, 15, 55), DAILY
    )
    assert hit is not None and hit.rule == "session_close"
    assert "15:55" in hit.reason


def test_the_stop_still_wins_at_the_bell():
    """Both would fire at 15:55. The stop is the truer reason, and the closed
    trade's R-multiple should be attributed to the rule that actually decided it."""
    bars = make_bars(uptrend())
    decision = exit_rules.evaluate(
        _position(), bars, bars, Decimal("80"), DAY_PARAMS, datetime(2024, 9, 16, 15, 55), DAILY
    )
    assert decision is not None and decision.rule == "stop"


# The day after Thanksgiving 2026: the bell is at 13:00 (SB-1775).
HALF_DAY = date(2026, 11, 27)


def test_session_close_fires_before_an_early_close():
    """A 15:55 flat time is three hours after a 13:00 bell; on a half-day the
    engine goes flat at 12:55 instead, or the position rides the weekend."""
    bars = make_bars(uptrend())
    rule = exit_rules.SessionClose()
    today = _position(opened_at=datetime(2026, 11, 27, 9, 35))
    before = datetime(2026, 11, 27, 12, 54)
    assert rule.check(today, bars, bars, Decimal("101"), DAY_PARAMS, before, DAILY) is None
    hit = rule.check(
        today, bars, bars, Decimal("101"), DAY_PARAMS, datetime(2026, 11, 27, 12, 55), DAILY
    )
    assert hit is not None and hit.rule == "session_close"
    assert "12:55" in hit.reason


def test_flat_time_on_a_half_day_is_the_earlier_of_the_two():
    assert exit_rules.flat_at_on(1555, HALF_DAY) == 1255
    assert exit_rules.flat_at_on(1130, HALF_DAY) == 1130  # already before the bell
    assert exit_rules.flat_at_on(0, HALF_DAY) == 0  # swing stays swing
    # A regular session keeps the configured time, whatever it is.
    assert exit_rules.flat_at_on(1555, date(2026, 11, 25)) == 1555
    assert exit_rules.flat_at_on(1559, date(2026, 11, 25)) == 1559


def test_entry_cutoff_follows_the_half_day_flat_time():
    params = {"flat_at_minute": 1555.0}
    assert entry_cutoff(params, date(2026, 11, 25)) == 15 * 60 + 25
    assert entry_cutoff(params, HALF_DAY) == 12 * 60 + 25
    assert entry_cutoff({}, HALF_DAY) is None


def test_no_new_entries_after_an_early_close(engine, provider, conn):
    """The scan runs on to 16:00 on the clock; past a 13:00 bell it manages the
    book but buys nothing."""
    bars = make_bars(uptrend())
    seed(conn, "AAA", bars)
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998))
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    after = engine.scan(at=datetime(2026, 11, 27, 13, 5))
    assert after.opened == []
    assert any("after the 13:00 close" in line for line in after.skipped)

    before = engine.scan(at=datetime(2026, 11, 27, 12, 55))
    assert len(before.opened) == 1


def test_no_new_entries_inside_the_cutoff(engine, provider, conn):
    """Entering at 15:50 only to be flattened at 15:55 pays the spread twice for
    five minutes of exposure."""
    bars = make_intraday_bars(uptrend(n=1600, drift=0.0002, wobble=0.6))
    seed_intraday(conn, "AAA", bars)
    # A quote carries volume, and the forming intraday bar inherits it. Momentum
    # refuses to fire when volume is unknown, so a volume-less quote would make
    # these tests pass or fail for a reason that has nothing to do with the bell.
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998), volume=1_200_000)
    engine.init(
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        exit_params={"flat_at_minute": 1555.0},
        timeframe="5m",
    )

    late = engine.scan(at=datetime(2024, 9, 16, 15, 30))  # cutoff is 15:25
    assert late.opened == []
    assert any("session close" in line for line in late.skipped)


def test_entries_still_run_before_the_cutoff(engine, provider, conn):
    bars = make_intraday_bars(uptrend(n=1600, drift=0.0002, wobble=0.6))
    seed_intraday(conn, "AAA", bars)
    # A quote carries volume, and the forming intraday bar inherits it. Momentum
    # refuses to fire when volume is unknown, so a volume-less quote would make
    # these tests pass or fail for a reason that has nothing to do with the bell.
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998), volume=1_200_000)
    engine.init(
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        exit_params={"flat_at_minute": 1555.0},
        timeframe="5m",
    )

    result = engine.scan(at=datetime(2024, 9, 16, 15, 24))
    assert len(result.opened) == 1


def test_a_day_engine_closes_its_position_at_the_bell(engine, provider, conn):
    """End to end: open mid-session, flat by the bell, recorded as a sell."""
    bars = make_intraday_bars(uptrend(n=1600, drift=0.0002, wobble=0.6))
    seed_intraday(conn, "AAA", bars)
    # A quote carries volume, and the forming intraday bar inherits it. Momentum
    # refuses to fire when volume is unknown, so a volume-less quote would make
    # these tests pass or fail for a reason that has nothing to do with the bell.
    provider.add_symbol("AAA", price=str(float(bars[-1].close) * 0.998), volume=1_200_000)
    engine.init(
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        exit_params={"flat_at_minute": 1555.0},
        timeframe="5m",
    )

    opened = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(opened.opened) == 1

    closed = engine.scan(at=datetime(2024, 9, 16, 15, 56))
    assert len(closed.closed) == 1
    assert closed.closed[0].rule == "session_close"
    assert engine.position_rows(open_only=True) == []
    assert [t.side for t in TransactionRepo(conn).list_chronological(engine.account().id)] == [
        "buy",
        "sell",
    ]


def test_volume_is_read_from_the_last_bar_that_closed():
    """Volume is a closed-bar reading, and the rules look back exactly one bar.

    This supersedes an earlier rule that refused outright on missing volume. That
    was aimed at the same intraday problem and only ever worked because the
    forming bar always carried *something* — the quote's whole-session volume,
    which read as 88x-132x average and made breakout's volume filter pass on
    everything. With that number correctly removed, refusing on a missing forming
    bar would delete momentum and breakout from every intraday engine.

    One trailing gap is the forming bar and is expected. Two in a row is the
    provider failing, and still disqualifies — which is the protection the
    earlier rule was reaching for.
    """
    assert last_closed([1.0, 2.0, 3.0]) == 3.0
    assert last_closed([1.0, 2.0, None]) == 2.0  # the forming bar
    assert last_closed([1.0, None, None]) is None  # a run of gaps: the provider
    assert last_closed([]) is None

    bars = make_bars(uptrend())
    assert STRATEGIES["momentum"].evaluate(ctx(bars)) is not None  # volume present, fires

    # One gap: the forming bar. Falls back to the bar that closed.
    forming = [*bars[:-1], bars[-1].model_copy(update={"volume": None})]
    assert STRATEGIES["momentum"].evaluate(ctx(forming)) is not None

    # Two gaps: the provider is not reporting volume. The rule refuses.
    blind = [
        *bars[:-2],
        bars[-2].model_copy(update={"volume": None}),
        bars[-1].model_copy(update={"volume": None}),
    ]
    assert STRATEGIES["momentum"].evaluate(ctx(blind)) is None

    # Breakout is the rule whose whole thesis is volume, so prove it there too:
    # heavy volume on the bar that closed, a new high on the bar still forming,
    # and no volume on that forming bar. Before this change the forming bar
    # carried the quote's whole-session volume and this passed for the wrong
    # reason; now it passes on the closed bar's 4x.
    closes = [100.0] * 59 + [100.2, 103.0]
    volumes = [1_000_000] * 59 + [4_000_000, None]
    signal = STRATEGIES["breakout"].evaluate(ctx(make_bars(closes, volumes=volumes)))
    assert signal is not None, "the forming bar's missing volume must not veto the break"
    assert "average volume" in signal.reason


# ------------------------------------------------------------ build provenance


def test_build_version_reports_the_baked_sha():
    """A built image knows its commit; a local working tree honestly does not."""
    from trd import __version__
    from trd.build import build_version

    assert build_version(env={"TRD_GIT_SHA": "abc1234"}) == f"{__version__}+abc1234"
    assert build_version(env={}) == __version__
    assert build_version(env={"TRD_GIT_SHA": "  "}) == __version__


def test_scan_events_carry_the_build_version():
    """Groupable in Loki, so a stale rollout reads as a version that stopped
    changing rather than as behaviour that quietly went missing."""
    from trd.build import build_version
    from trd.services.engine import ScanResult, scan_events

    result = ScanResult(run_id=1, at=datetime(2026, 7, 29, 15, 55), paper=True, scanned=3)
    summary = scan_events(result)[-1]
    assert summary["ev"] == "scan"
    assert summary["version"] == build_version()


def test_missing_rules_flags_a_config_this_build_cannot_honour(monkeypatch):
    from trd.engine import exits as exit_module

    params = {**exit_module.DEFAULT_EXIT_PARAMS, "flat_at_minute": 1555.0}
    assert exit_module.missing_rules(params) == []  # this build has session_close

    # A build without the rule — exactly the state that let a day engine carry
    # positions overnight while every unit test passed.
    without = {k: v for k, v in exit_module.REGISTRY.items() if k != "session_close"}
    monkeypatch.setattr(exit_module, "REGISTRY", without)
    assert exit_module.missing_rules(params) == [("flat_at_minute", "session_close")]
    # Off is not configured: a swing engine needs no session_close.
    assert exit_module.missing_rules({**params, "flat_at_minute": 0.0}) == []


def test_scan_refuses_when_the_build_lacks_a_configured_rule(engine, provider, monkeypatch):
    """Failing loudly beats trading wrong. A day engine missing session_close does
    not error on its own — it just holds overnight, which is the one thing the
    setting exists to prevent."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], exit_params={"flat_at_minute": 1555.0}, timeframe="5m")

    monkeypatch.setattr(
        "trd.services.engine.missing_rules",
        lambda params: [("flat_at_minute", "session_close")],
    )
    with pytest.raises(TrdError, match="cannot honour the configured rule set"):
        engine.scan(at=mid_session())


def test_scan_is_unaffected_when_every_configured_rule_is_present(engine, provider):
    """The guard must not become a reason a healthy day engine stops trading."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], exit_params={"flat_at_minute": 1555.0}, timeframe="5m")
    result = engine.scan(at=mid_session())  # must not raise
    assert result.scanned == 1


# ------------------------------------------------------------ positions view


def _position_row(symbol: str, opened: datetime, max_pos: int = 5):
    from trd.models import Instrument, InstrumentType, PositionRow

    position = EnginePosition(
        id=1,
        account_id=1,
        instrument_id=1,
        strategy="pullback",
        opened_at=opened,
        entry_price=Decimal("100"),
        quantity=Decimal("2"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        trail_high=Decimal("100"),
    )
    instrument = Instrument(id=1, symbol=symbol, name=symbol, type=InstrumentType.STOCK)
    return PositionRow(position=position, instrument=instrument, price=Decimal("104"))


def test_positions_table_shows_when_the_trade_was_entered():
    """A day engine takes every entry intraday and must be flat by the bell, so
    the clock — not just the date — is the interesting part."""
    from trd.cli.render import engine_positions_table

    row = _position_row("AAA", datetime(2026, 7, 30, 9, 30))
    table = engine_positions_table([row], "t", max_positions=5)
    assert "Opened" in [c.header for c in table.columns]
    rendered = _render(table)
    assert "07-30 09:30" in rendered


def test_positions_table_says_whether_the_book_is_full():
    """'Is there capacity' decides whether any new signal can be acted on, and
    used to require counting rows by hand."""
    from trd.cli.render import engine_positions_table

    rows = [_position_row(s, datetime(2026, 7, 30, 9, 30)) for s in ("AAA", "BBB")]
    caption = engine_positions_table(rows, "t", max_positions=5).caption or ""
    assert "2 of 5 open" in caption
    assert "room for 3" in caption
    assert "400.00 committed" in caption  # 2 positions x 2 shares x 100

    full = engine_positions_table(rows, "t", max_positions=2).caption or ""
    assert "no capacity" in full

    # Without a configured maximum the count still shows, the capacity cannot.
    bare = engine_positions_table(rows, "t").caption or ""
    assert "2 open" in bare and "capacity" not in bare


def _render(table) -> str:
    from rich.console import Console

    console = Console(width=200, no_color=True, record=True)
    console.print(table)
    return console.export_text()


# ------------------------------------------------------- lock-window handling


def test_quote_symbols_covers_the_universe_and_anything_held(engine, provider, conn):
    """An open position must be managed even after it leaves the watchlist, so
    the prefetch has to ask for its quote too."""
    provider.add_symbol("AAA", price="100")
    provider.add_symbol("BBB", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    # SPY and ^VIX ride along for the market temperature (SB-1538).
    assert engine.quote_symbols() == ["AAA", "SPY", "^VIX"]

    account = engine.account()
    other = InstrumentRepo(conn).insert(InstrumentInfo(symbol="BBB", name="BBB"))
    engine.positions.open(
        account_id=account.id,
        instrument_id=other.id,
        signal_id=None,
        strategy="breakout",
        opened_at=datetime(2026, 7, 30, 9, 30),
        entry_price=Decimal("100"),
        quantity=Decimal("1"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        last_bar_date=date(2026, 7, 30),
    )
    assert engine.quote_symbols() == ["AAA", "BBB", "SPY", "^VIX"]


def test_scan_uses_prefetched_quotes_without_calling_the_provider(engine, provider, monkeypatch):
    """The whole point: the network round trip happens before the database is
    opened, so the writer lock is not held across it."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])

    def fail(*_args, **_kwargs):
        raise AssertionError("scan must not fetch quotes when they were handed in")

    monkeypatch.setattr(engine.provider, "get_quotes", fail)
    result = engine.scan(at=mid_session(), paper=True, quotes={})
    assert result.scanned == 1


def test_scan_still_fetches_its_own_quotes_when_none_are_given(engine, provider):
    """Omitting the argument must behave exactly as before."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    assert engine.scan(at=mid_session(), paper=True).scanned == 1


# ------------------------------------------------------------------- status


def test_status_answers_what_this_engine_is(engine, provider):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"], position_size=Decimal("500"))
    status = engine.status(db_path="/tmp/x.duckdb")

    assert status.account == DEFAULT_ENGINE_ACCOUNT
    assert status.universe == ["AAA"]
    assert status.strategies == ["breakout"]
    assert status.position_size == Decimal("500")
    assert status.db_path == "/tmp/x.duckdb"
    assert status.build  # never blank — provenance is the point
    assert status.day_mode is False


def test_status_distinguishes_a_day_engine(engine, provider):
    """The one fact that changes what every other number means: does this thing
    hold overnight?"""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], exit_params={"flat_at_minute": 1555.0}, timeframe="5m")
    status = engine.status()
    assert status.day_mode is True
    assert status.flat_at_minute == 1555


def test_status_reports_capacity_and_committed(engine, provider, conn):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"], max_positions=2)
    account = engine.account()
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    PriceRepo(conn).upsert_daily(instrument.id, make_bars([100.0, 110.0]))
    engine.positions.open(
        account_id=account.id,
        instrument_id=instrument.id,
        signal_id=None,
        strategy="breakout",
        opened_at=datetime(2026, 7, 30, 9, 30),
        entry_price=Decimal("100"),
        quantity=Decimal("2"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        last_bar_date=date(2026, 7, 30),
    )
    status = engine.status()
    assert status.open_positions == 1
    assert status.capacity == 1
    assert status.committed == Decimal("200")
    assert status.unrealized == Decimal("20")  # marked at the 110 close
    assert status.marks_are_stale is False


def test_status_names_symbols_too_short_to_trade(engine, provider, conn):
    """A symbol without enough history cannot fire a signal, and silence is
    indistinguishable from 'the rules said no'."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])  # 50-session trend + the bar judged
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    PriceRepo(conn).upsert_daily(instrument.id, make_bars([100.0] * 10))

    status = engine.status()
    assert status.warmup_bars == 51
    assert status.short_history == [("AAA", 10)]
    assert status.bars_total == 10


def test_status_reports_warmup_per_rule(engine, provider, conn):
    """SB-1433: entries are gated per strategy, so a 60-bar name is live for
    breakout while momentum waits. Only a name no rule clears is dead."""
    from trd.models.engine import describe_short

    for symbol in ("AAA", "BBB"):
        provider.add_symbol(symbol, price="100")
    engine.init(symbols=["AAA", "BBB"], strategies=["breakout", "momentum"])
    for symbol, n in [("AAA", 60), ("BBB", 10)]:
        instrument = InstrumentRepo(conn).get_by_symbol(symbol)
        assert instrument is not None
        PriceRepo(conn).upsert_daily(instrument.id, make_bars([100.0] * n))

    status = engine.status()
    assert status.short_history == [("AAA", 60), ("BBB", 10)]  # shape unchanged
    young, dead = status.short_detail
    assert (young.symbol, young.active, young.short) == ("AAA", ["breakout"], {"momentum": 201})
    assert young.tradable and not dead.tradable
    assert dead.short == {"breakout": 51, "momentum": 201}
    assert describe_short(status.short_detail) == [
        "AAA(60): breakout active · momentum need 201",
        "BBB(10): not tradable yet · breakout need 51 · momentum need 201",
    ]
    payload = status.model_dump(mode="json")["short_detail"][0]
    assert payload["tradable"] is True and payload["short"] == {"momentum": 201}


def test_status_needs_no_network(engine, provider, monkeypatch):
    """This is the command you reach for when something is wrong — it has to
    answer when the provider is the thing that is wrong."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])

    def boom(*_a, **_k):
        raise AssertionError("status must not call the provider")

    monkeypatch.setattr(engine.provider, "get_quotes", boom)
    monkeypatch.setattr(engine.provider, "get_quote", boom)
    assert engine.status().open_positions == 0


def test_status_counts_scans(engine, provider):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    assert engine.status().last_scan is None
    assert engine.status().scans_today == 0

    engine.scan(at=mid_session(), paper=True)
    status = engine.status()
    assert status.last_scan is not None
    assert status.scans_today == 1


# --------------------------------------------------------------- run history


def test_run_rows_returns_scans_newest_first(engine, provider):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    for minute in (30, 35, 40):
        engine.scan(paper=True, at=datetime(2026, 7, 30, 9, minute))

    runs = engine.run_rows()
    assert len(runs) == 3
    assert [r.started_at.minute for r in runs] == [40, 35, 30]


def test_run_rows_today_only(engine, provider):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    engine.scan(paper=True, at=datetime(2020, 1, 1, 10, 0))  # ancient
    engine.scan(paper=True, at=datetime.now())

    assert len(engine.run_rows()) == 2
    assert len(engine.run_rows(today=True)) == 1


def test_runs_table_flags_a_gap_in_the_cadence():
    """A CronJob that stopped is invisible in every other view: 'the engine did
    nothing' and 'the engine never ran' look identical without the cadence."""
    from trd.cli.render import engine_runs_table
    from trd.models import EngineRun

    # Every 5 minutes, except one 40-minute hole where scans went missing.
    minutes = [0, 5, 10, 50, 55]
    runs = [
        EngineRun(id=i, started_at=datetime(2026, 7, 30, 10, m), scanned=20)
        for i, m in enumerate(minutes)
    ][::-1]  # newest first, as the repo returns them

    rendered = _render(engine_runs_table(runs))
    assert "⚠" in rendered
    assert "40m" in rendered  # the hole is named, not merely flagged
    assert "usual cadence 5m" in rendered  # the caption appears only when flagged


def test_runs_table_without_a_gap_stays_quiet():
    from trd.cli.render import engine_runs_table
    from trd.models import EngineRun

    runs = [
        EngineRun(id=i, started_at=datetime(2026, 7, 30, 10, m), scanned=20)
        for i, m in enumerate((0, 5, 10))
    ][::-1]
    assert "⚠" not in _render(engine_runs_table(runs))


# ------------------------------------------------------------------- sizing


def _sizing_bars(price: float, atr_ish: float):
    """Bars whose ATR(14) lands near `atr_ish`, so stop distance is controllable."""
    out = []
    for i in range(40):
        base = price
        out.append(
            DailyBar(
                date=date(2026, 1, 1) + timedelta(days=i),
                open=Decimal(str(base)),
                high=Decimal(str(base + atr_ish / 2)),
                low=Decimal(str(base - atr_ish / 2)),
                close=Decimal(str(base)),
                volume=1_000_000,
            )
        )
    return out


def test_exposure_mode_commits_the_same_dollars_and_lets_risk_float():
    """The original behaviour: position size constant, risk varies with the stop."""
    from trd.services.engine import plan_entry

    params = dict(exit_rules.DEFAULT_EXIT_PARAMS)
    calm, _ = plan_entry(_sizing_bars(100, 1), Decimal("1000"), params)
    jumpy, _ = plan_entry(_sizing_bars(100, 10), Decimal("1000"), params)
    assert calm is not None and jumpy is not None

    assert calm.quantity * Decimal("100") == pytest.approx(Decimal("1000"), abs=1)
    assert jumpy.quantity * Decimal("100") == pytest.approx(Decimal("1000"), abs=1)
    calm_risk = (Decimal("100") - calm.stop_price) * calm.quantity
    jumpy_risk = (Decimal("100") - jumpy.stop_price) * jumpy.quantity
    assert jumpy_risk > calm_risk * 5  # same money committed, far more at risk


def test_risk_mode_risks_the_same_dollars_and_lets_exposure_float():
    """Every trade loses the same amount at its stop, so R is a real constant."""
    from trd.models import SizingMode
    from trd.services.engine import plan_entry

    # Both wide enough that the exposure cap does not bind — that is its own test.
    params = dict(exit_rules.DEFAULT_EXIT_PARAMS)
    calm, _ = plan_entry(_sizing_bars(100, 3), Decimal("100"), params, SizingMode.RISK)
    jumpy, _ = plan_entry(_sizing_bars(100, 15), Decimal("100"), params, SizingMode.RISK)
    assert calm is not None and jumpy is not None

    calm_risk = (Decimal("100") - calm.stop_price) * calm.quantity
    jumpy_risk = (Decimal("100") - jumpy.stop_price) * jumpy.quantity
    assert calm_risk == pytest.approx(Decimal("100"), abs=1)
    assert jumpy_risk == pytest.approx(Decimal("100"), abs=1)
    # The calm name needs far more capital to put the same amount at risk.
    assert calm.quantity > jumpy.quantity * 4


def test_risk_mode_caps_the_capital_a_tight_stop_would_demand():
    """A stop 1% away would want 100x the budget in stock. Take the smaller of
    the two — under-risking is safe, over-committing is not."""
    from trd.models import SizingMode
    from trd.services.engine import MAX_EXPOSURE_MULTIPLE, plan_entry

    params = dict(exit_rules.DEFAULT_EXIT_PARAMS)
    plan, _ = plan_entry(_sizing_bars(100, 0.1), Decimal("100"), params, SizingMode.RISK)
    assert plan is not None
    exposure = plan.quantity * Decimal("100")
    assert exposure <= Decimal("100") * MAX_EXPOSURE_MULTIPLE
    risk = (Decimal("100") - plan.stop_price) * plan.quantity
    assert risk < Decimal("100")  # capped, so it risks less than the budget


def test_sizing_mode_defaults_to_exposure_and_round_trips(engine, provider):
    """Existing engines must keep behaving exactly as they did."""
    from trd.models import SizingMode

    provider.add_symbol("AAA", price="100")
    config, _, _ = engine.init(symbols=["AAA"], strategies=["breakout"])
    assert config.sizing_mode == SizingMode.EXPOSURE
    assert engine.config().sizing_mode == SizingMode.EXPOSURE

    config, _, _ = engine.init(
        symbols=["AAA"], strategies=["breakout"], sizing_mode=SizingMode.RISK
    )
    assert engine.config().sizing_mode == SizingMode.RISK


# ---------------------------------------------------------------- explain


def _open_a_trade(engine, conn, symbol="AAA", strategy="breakout", bars_held=0):
    account = engine.account()
    instrument = InstrumentRepo(conn).get_by_symbol(symbol)
    assert instrument is not None
    signal = engine.signals.insert(
        run_id=None,
        instrument_id=instrument.id,
        strategy=strategy,
        bar_ts=datetime(2026, 7, 30),
        fired_at=datetime(2026, 7, 30, 9, 30),
        price=Decimal("100"),
        score=0.7,
        reason="closed 2.0% through the 20-day high on 3.1x average volume",
    )
    engine.positions.open(
        account_id=account.id,
        instrument_id=instrument.id,
        signal_id=signal.id,
        strategy=strategy,
        opened_at=datetime(2026, 7, 30, 9, 30),
        entry_price=Decimal("100"),
        quantity=Decimal("10"),
        stop_price=Decimal("90"),
        target_price=Decimal("120"),
        atr_at_entry=Decimal("5"),
        last_bar_date=date(2026, 7, 30),
    )
    if bars_held:
        pos = engine.positions.list_open(account.id)[0][0]
        engine.positions.touch(pos.id, pos.trail_high, bars_held, date(2026, 7, 30))


def test_explain_returns_the_reason_recorded_at_entry(engine, provider, conn):
    """Recorded, never recomputed: reading a trade back must show what the rule
    saw that day, not what it would say about today's bars."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    _open_a_trade(engine, conn)

    why = engine.explain("aaa")  # case-insensitive
    assert why.symbol == "AAA"
    assert "20-day high" in why.reason
    assert "3.1x average volume" in why.reason
    assert why.score == 0.7
    assert why.risk_per_share == Decimal("10")


def test_explain_defines_the_indicators_the_rule_actually_used(engine, provider, conn):
    """Terms come from the strategy, not from parsing its prose — the wording
    will be reworded, what a rule reads will not."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    _open_a_trade(engine, conn, strategy="breakout")

    keys = [k for k, _t, _d in engine.explain("AAA").glossary]
    assert "volratio" in keys  # breakout's whole thesis is volume
    assert "sma" in keys
    assert "r-multiple" in keys  # always useful when reading a trade
    assert all(definition for _k, _t, definition in engine.explain("AAA").glossary)


def test_explain_says_which_stop_is_actually_protecting_the_trade(engine, provider, conn):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    _open_a_trade(engine, conn)

    exits = {e.rule: e for e in engine.explain("AAA").exits}
    # trail = 100 high - 3x5 ATR = 85, below the 90 stop, so the stop holds.
    assert exits["stop"].in_force is True
    assert exits["trail"].in_force is False
    assert "takes over once price touches" in exits["trail"].detail
    assert exits["stop"].level == Decimal("90")
    assert exits["target"].level == Decimal("120")


def test_explain_reports_the_indicator_exit_grace_period(engine, provider, conn):
    """A pullback entry sits below its 20-day by construction, so the indicator
    exit is held off — and silence should not look like the rule being absent."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    _open_a_trade(engine, conn, bars_held=0)
    fresh = {e.rule: e for e in engine.explain("AAA").exits}["indicator"]
    assert "not armed yet" in fresh.detail

    engine.positions.touch(
        engine.positions.list_open(engine.account().id)[0][0].id,
        Decimal("100"),
        5,
        date(2026, 7, 30),
    )
    aged = {e.rule: e for e in engine.explain("AAA").exits}["indicator"]
    assert "armed" in aged.detail and "not armed" not in aged.detail


def test_why_pluralises_a_single_bar(engine, provider, conn):
    """Small, but this is a view built to be read by someone learning — 'held
    1 bars' undermines the care everywhere else on the screen."""
    from trd.cli.render import engine_why_renderables

    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    _open_a_trade(engine, conn, bars_held=1)
    assert "held 1 bar " in _render(engine_why_renderables(engine.explain("AAA"))[0])

    engine.positions.touch(
        engine.positions.list_open(engine.account().id)[0][0].id,
        Decimal("100"),
        2,
        date(2026, 7, 30),
    )
    assert "held 2 bars" in _render(engine_why_renderables(engine.explain("AAA"))[0])


def test_explain_refuses_a_symbol_that_is_not_held(engine, provider):
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])
    with pytest.raises(TrdError, match="No open engine position"):
        engine.explain("ZZZZ")


def test_a_symbol_closed_this_bar_is_not_bought_back_on_the_same_bar(engine, provider, conn):
    """The churn: exits run first to free capacity, and the freed *symbol* was
    landing straight back in the candidate set.

    Observed live on day-sim — 15 same-bar round trips on 2026-08-04, 7 on
    2026-08-06, NVDA going round 9 times in one session:

        14:45  buy  NVDA 0.047094 @ 212.34
        14:45  sell NVDA 0.047252 @ 212.34

    On paper it nets ~zero and inflates the trade count; with real fills it is
    the spread paid twice for no change in position, and each round trip books a
    closed trade that drags the scorecard toward zero.
    """
    bars = make_bars(uptrend())
    price = float(bars[-1].close)
    provider.add_symbol("AAA", price=str(price))
    seed(conn, "AAA", bars)
    # max_sessions 0 so the time exit fires on the next bar while the entry rule,
    # which reads the same rising series, still wants the name.
    engine.init(
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        exit_params={"max_sessions": 0.0},
    )
    engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(engine.position_rows(open_only=True)) == 1

    # A quote that merely repeats the last close is refused as fiction, so give
    # the next bar a real move — still an uptrend, so momentum still wants it.
    provider.add_symbol("AAA", price=str(price * 1.002))
    result = engine.scan(at=datetime(2024, 9, 17, 10, 0))

    assert len(result.closed) == 1, "the time exit should have fired"
    assert result.closed[0].rule == "time"
    assert result.opened == [], "must not re-buy the name it just sold on this bar"
    assert any("same price" in s for s in result.skipped)

    sides = [t.side for t in TransactionRepo(conn).list_chronological(engine.account().id)]
    assert sides == ["buy", "sell"], f"expected one round trip, got {sides}"


def test_a_different_symbol_still_takes_the_freed_slot(engine, provider, conn):
    """The block is on the symbol, not on the capacity. An exit must still free a
    slot for something else on the same bar — that is why exits run first."""
    bars = make_bars(uptrend())
    provider.add_symbol("AAA", price=str(float(bars[-1].close)))
    provider.add_symbol("BBB", price=str(float(bars[-1].close)))
    seed(conn, "AAA", bars)
    seed(conn, "BBB", bars)
    engine.init(
        symbols=["AAA", "BBB"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        max_positions=1,
        exit_params={"max_sessions": 0.0},
    )
    engine.scan(at=datetime(2024, 9, 16, 10, 0))
    first = engine.position_rows(open_only=True)[0]
    held_symbol = first.instrument.symbol

    nudged = str(float(bars[-1].close) * 1.002)
    provider.add_symbol("AAA", price=nudged)
    provider.add_symbol("BBB", price=nudged)
    result = engine.scan(at=datetime(2024, 9, 17, 10, 0))

    assert len(result.closed) == 1
    assert [f.symbol for f in result.opened] == ["BBB" if held_symbol == "AAA" else "AAA"], (
        "the other name should have taken the freed slot"
    )


def test_status_flags_a_position_marked_on_an_older_session(engine, provider, conn):
    """The AMD case, 2026-08-05: 43 of 51 instruments had that day's bar and AMD
    did not, so it was marked on the 08-04 close and reported +17.28 while it
    actually stood at -54.38. `marks_are_stale` said False the whole time,
    because a close existed — it was merely a day old — and the trade closed the
    next morning at -63.43.

    No trading calendar is needed to catch it: if another instrument has a newer
    session than this one, this one is behind.
    """
    provider.add_symbol("AAA", price="100")
    provider.add_symbol("BBB", price="100")
    engine.init(symbols=["AAA", "BBB"], strategies=["breakout"], max_positions=2)
    account = engine.account()
    stale = InstrumentRepo(conn).get_by_symbol("AAA")
    fresh = InstrumentRepo(conn).get_by_symbol("BBB")
    assert stale is not None and fresh is not None

    prices = PriceRepo(conn)
    prices.upsert_daily(stale.id, make_bars([100.0, 110.0]))  # ends 2024-01-02
    prices.upsert_daily(fresh.id, make_bars([100.0, 110.0, 120.0]))  # ends 2024-01-03

    engine.positions.open(
        account_id=account.id,
        instrument_id=stale.id,
        signal_id=None,
        strategy="breakout",
        opened_at=datetime(2024, 1, 1, 9, 30),
        entry_price=Decimal("100"),
        quantity=Decimal("2"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        last_bar_date=date(2024, 1, 1),
    )

    status = engine.status()
    assert status.marks_are_stale is True
    assert status.marked_at == date(2024, 1, 2)  # the session it was priced on
    assert status.unrealized == Decimal("20")  # still marked, just honestly labelled


def test_status_is_not_stale_when_every_mark_is_current(engine, provider, conn):
    """A warning that fires on healthy data is one people learn to ignore."""
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"], max_positions=2)
    account = engine.account()
    instrument = InstrumentRepo(conn).get_by_symbol("AAA")
    assert instrument is not None
    PriceRepo(conn).upsert_daily(instrument.id, make_bars([100.0, 110.0]))
    engine.positions.open(
        account_id=account.id,
        instrument_id=instrument.id,
        signal_id=None,
        strategy="breakout",
        opened_at=datetime(2024, 1, 1, 9, 30),
        entry_price=Decimal("100"),
        quantity=Decimal("2"),
        stop_price=Decimal("95"),
        target_price=Decimal("110"),
        atr_at_entry=Decimal("2.5"),
        last_bar_date=date(2024, 1, 1),
    )
    status = engine.status()
    assert status.marks_are_stale is False
    assert status.marked_at == date(2024, 1, 2)


# --------------------------------------------------- per-session entry budget


def test_the_entry_budget_caps_trades_taken_in_one_session(engine, provider, conn):
    """`max_positions` caps the stock of open trades; the budget caps the flow.
    Three names fire, two slots are free, but the budget only allows one."""
    for symbol in ("AAA", "BBB", "CCC"):
        bars = make_bars(uptrend())
        provider.add_symbol(symbol, price=str(float(bars[-1].close)))
        seed(conn, symbol, bars)
    engine.init(
        symbols=["AAA", "BBB", "CCC"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        max_positions=3,
        max_entries_per_day=1,
    )
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(result.opened) == 1
    # Every signal is still recorded. A budget-blocked signal is a real signal on
    # good data, exactly like an earnings-blocked one.
    assert len(result.signals) == 3
    assert result.capacity == 0
    assert any("entry budget" in s for s in result.skipped)


def test_the_budget_is_not_refilled_by_an_exit(engine, provider, conn):
    """The recycling this exists to bound: a day engine opens and closes inside
    one session, and a budget that counted only *open* positions would top itself
    up every time an exit fired. Entry, exit and retry all sit on one day here —
    that is the case the counter has to get right.

    Two symbols, because a symbol whose signal was already acted on this bar is
    skipped before the budget is ever consulted. BBB is the name still asking.
    """
    for symbol in ("AAA", "BBB"):
        bars = make_bars(uptrend())
        provider.add_symbol(symbol, price=str(float(bars[-1].close)))
        seed(conn, symbol, bars)
    engine.init(
        symbols=["AAA", "BBB"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        max_positions=2,
        max_entries_per_day=1,
    )
    account_id = engine.account().id

    opened = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(opened.opened) == 1  # two qualified, the budget allowed one
    assert engine.positions.count_opened_on(account_id, date(2024, 9, 16)) == 1
    held = opened.opened[0].symbol

    # Drive price through the stop so the trade closes and the slot frees. Done
    # with the stop rather than a time-exit parameter so this test does not depend
    # on how the time rule happens to be configured.
    position = engine.position_rows(open_only=True)[0].position
    provider.add_symbol(held, price=str(float(position.stop_price) * 0.99))
    closed = engine.scan(at=datetime(2024, 9, 16, 14, 0))
    assert len(closed.closed) == 1

    # Same session: both slots free, the other name still qualifies, budget spent.
    again = engine.scan(at=datetime(2024, 9, 16, 15, 0))
    assert again.opened == []
    assert any("entry budget spent" in msg for msg in again.skipped)
    assert engine.positions.count_opened_on(account_id, date(2024, 9, 16)) == 1

    # Per session, not cumulative: the next day starts whole. Both quotes are
    # nudged off the last stored close first — a quote that merely repeats it is
    # the "has not printed yet" case, which the scanner refuses to fill on.
    for symbol in ("AAA", "BBB"):
        provider.add_symbol(symbol, price=str(float(bars[-1].close) * 1.002))
    fresh = engine.scan(at=datetime(2024, 9, 17, 10, 0))
    assert len(fresh.opened) == 1
    # Binding, not spent: a fresh session has room, just less than the two names
    # that qualified. The two messages are deliberately different.
    assert any("room for 1 of the 2 names" in msg for msg in fresh.skipped)


def test_the_budget_is_off_by_default(engine, provider, conn):
    """Every engine that predates the column runs with none. An engine silently
    acquiring a trade cap it was never configured with would be the same unasked
    surprise the earnings blackout was."""
    for symbol in ("AAA", "BBB", "CCC"):
        bars = make_bars(uptrend())
        provider.add_symbol(symbol, price=str(float(bars[-1].close)))
        seed(conn, symbol, bars)
    engine.init(
        symbols=["AAA", "BBB", "CCC"],
        strategies=["momentum"],
        position_size=Decimal("10000"),
        max_positions=3,
    )
    assert engine.config().max_entries_per_day == 0
    result = engine.scan(at=datetime(2024, 9, 16, 10, 0))
    assert len(result.opened) == 3
    assert not any("entry budget" in s for s in result.skipped)


def test_a_negative_budget_is_refused(engine):
    with pytest.raises(TrdError, match="Max entries per day"):
        engine.init(symbols=["AAA"], max_entries_per_day=-1)


def test_an_exits_only_scan_manages_the_book_and_buys_nothing(engine, provider, conn):
    """A scan forced outside the session — a Sunday deploy check — must not
    enter. On 2026-08-16 one opened five day positions on Friday's quotes and
    carried them over the weekend into a -3R gap. Exits still run."""
    bars = make_bars(uptrend())
    entry = float(bars[-1].close)
    provider.add_symbol("AAA", price=str(entry))
    seed(conn, "AAA", bars)
    engine.init(symbols=["AAA"], strategies=["momentum"], position_size=Decimal("10000"))

    quiet = engine.scan(at=datetime(2024, 9, 15, 11, 46), entries=False)  # a Sunday
    assert quiet.opened == []
    assert any("exits only" in line for line in quiet.skipped)
    assert engine.position_rows(open_only=True) == []

    engine.scan(at=datetime(2024, 9, 16, 10, 0))
    position = engine.position_rows(open_only=True)[0].position
    provider.add_symbol("AAA", price=str(float(position.stop_price) - 1))
    forced = engine.scan(at=datetime(2024, 9, 21, 11, 46), entries=False)
    assert [fill.rule for fill in forced.closed] == ["stop"]
    assert forced.opened == []


def test_a_day_trade_from_an_earlier_session_is_closed_on_sight():
    """SB-1054. The engine went dark at 12:20 on 2026-09-09 holding four day
    trades. At 09:31 the next morning session_close stayed silent, because 0931
    is before 15:55 — so the trades ran on and three gapped through their stops
    for -3.13R, -2.88R and -1.48R. A day engine carries nothing overnight, so a
    position from an earlier session is an error to correct at once, not a
    position to keep until this afternoon's bell."""
    bars = make_bars(uptrend())
    stranded = _position(opened_at=datetime(2024, 9, 15, 11, 46))
    decision = exit_rules.evaluate(
        stranded, bars, bars, Decimal("101"), DAY_PARAMS, datetime(2024, 9, 16, 9, 31), DAILY
    )
    assert decision is not None and decision.rule == "session_close"
    assert "carries nothing overnight" in decision.reason

    # Same position, same morning, on a SWING engine: nothing fires. Carrying
    # overnight is what a swing engine is for.
    swing = exit_rules.evaluate(
        stranded,
        bars,
        bars,
        Decimal("101"),
        exit_rules.DEFAULT_EXIT_PARAMS,
        datetime(2024, 9, 16, 9, 31),
        DAILY,
    )
    assert swing is None

    # And a position opened today is still left alone until the bell.
    today = _position(opened_at=datetime(2024, 9, 16, 9, 35))
    assert (
        exit_rules.evaluate(
            today, bars, bars, Decimal("101"), DAY_PARAMS, datetime(2024, 9, 16, 9, 40), DAILY
        )
        is None
    )


# ------------------------------------------------------------ rotation (SB-1941)


class _Marked:
    """Fires on the forming bar's volume, which a daily scan takes from the quote:
    a quote with volume 7 signals strongly (0.9), 8 at a middling 0.5, anything
    else not at all. Lets a test say which name signals on which pass."""

    key = "marked"
    name = "Marked"
    description = "fires on a marker volume (tests only)"
    SCORES: ClassVar[dict[int, float]] = {7: 0.9, 8: 0.5}

    def warmup_bars(self, timeframe: str = DAILY) -> int:
        return 15

    def warmup_daily(self, timeframe: str = DAILY) -> int:
        return 0

    def evaluate(self, ctx: StrategyContext) -> StrategySignal | None:
        score = self.SCORES.get(ctx.bars[-1].volume or 0)
        if score is None:
            return None
        return StrategySignal(strategy="marked", score=score, reason=f"marked at {score}")


# Pinned mid-session, never the wall clock (SB-1825). Tuesday the holdings are
# bought at 100.2; Wednesday a strong name signals on a full book.
ROT_BUY = datetime(2024, 9, 3, 11, 0)
ROT_SWAP = datetime(2024, 9, 4, 11, 0)
ROT_STORED_TO = date(2024, 9, 2)


def _flat(price: float, last: date = ROT_STORED_TO, n: int = 30) -> list[DailyBar]:
    """A flat series with a two-dollar range: ATR ~2, so a 2 x ATR stop sits ~4 below."""
    value = Decimal(str(price))
    return [
        DailyBar(
            date=last - timedelta(days=n - 1 - i),
            open=value,
            high=value + 1,
            low=value - 1,
            close=value,
            volume=1_000,
        )
        for i in range(n)
    ]


def _day(when: date, close: str, volume: int = 1_000, high: str | None = None) -> DailyBar:
    """One settled daily bar closing at `close`, a dollar either side unless
    `high` says how far it ran intraday."""
    value = Decimal(close)
    return DailyBar(
        date=when,
        open=value,
        high=Decimal(high) if high else value + 1,
        low=value - 1,
        close=value,
        volume=volume,
    )


def _spy(last: date = date(2024, 9, 3), rising: bool = True, n: int = 150) -> list[DailyBar]:
    """SPY ending on `last`: a steady climb sits above its 100-day, a slide below."""
    step = 1.0 if rising else -1.0
    return [
        DailyBar(
            date=last - timedelta(days=n - 1 - i),
            open=Decimal(str(c)),
            high=Decimal(str(c)),
            low=Decimal(str(c)),
            close=Decimal(str(c)),
            volume=1_000,
        )
        for i, c in enumerate(400.0 + step * k for k in range(n))
    ]


def _rotation_engine(
    engine,
    provider,
    conn,
    monkeypatch,
    *,
    holdings: tuple[str, ...] = ("COLD",),
    strong: tuple[str, ...] = ("HOT",),
    spy: list[DailyBar] | None = None,
    buy_at: datetime = ROT_BUY,
    capital: Decimal | None = None,
    mode: EngineMode = EngineMode.PAPER,
    **params: float,
) -> None:
    """A paper engine whose book is full of `holdings`, bought at 100.2 on
    `buy_at` off a 0.5 signal; `strong` names are quiet until the swap day.
    Rotation is on at 0.5. `spy` defaults to a rising series through Tuesday."""
    monkeypatch.setitem(STRATEGIES, "marked", _Marked())
    for symbol in holdings:
        seed(conn, symbol, _flat(100.0))
    for symbol in strong:
        seed(conn, symbol, _flat(50.0))
    seed(conn, "SPY", _spy() if spy is None else spy)
    engine.init(
        symbols=[*holdings, *strong],
        strategies=["marked"],
        position_size=Decimal("1000"),
        max_positions=len(holdings),
        exit_params={"rotate_min_score": 0.5, **params},
        capital=capital,
    )
    for symbol in holdings:
        provider.add_symbol(symbol, price="100.2", volume=8)
    for symbol in strong:
        provider.add_symbol(symbol, price="50.1")
    bought = engine.scan(at=buy_at)
    assert sorted(f.symbol for f in bought.opened) == sorted(holdings)


def _swap_day(provider, marks: dict[str, str], strong: tuple[str, ...] = ("HOT",)) -> None:
    """Wednesday's quotes: each holding at its mark (no signal), each strong name
    signalling at 0.9."""
    for symbol, price in marks.items():
        provider.add_symbol(symbol, price=price)
    for symbol in strong:
        provider.add_symbol(symbol, price="50.2", volume=7)


def _rotation_skips(result) -> list[str]:
    return [s for s in result.skipped if s.startswith("rotation:")]


def test_a_paper_scan_rotates_the_coldest_holding_for_the_top_candidate(
    engine, provider, conn, monkeypatch
):
    from trd.services.engine import scan_events

    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT1", "HOT2")
    )
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.5"}, strong=("HOT1", "HOT2"))
    result = engine.scan(at=ROT_SWAP)

    # COLD2 is the colder of the two; only the TOP candidate takes the freed slot.
    assert [(f.symbol, f.rule) for f in result.closed] == [("COLD2", "rotate")]
    assert "rotated out at" in result.closed[0].reason
    assert "for HOT1 (score 0.90 vs entry 0.50)" in result.closed[0].reason
    assert [f.symbol for f in result.opened] == ["HOT1"]
    assert result.rotation is not None
    assert result.rotation.sold == "COLD2" and result.rotation.bought_for == "HOT1"
    assert result.rotation.score == 0.9 and result.rotation.entry_score == 0.5
    assert result.rotation.sold_r < 0
    assert _rotation_skips(result) == []
    # HOT2 fired too and stays recorded, unacted.
    assert {(s.symbol, s.acted) for s in result.signals} == {("HOT1", True), ("HOT2", False)}

    held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
    assert held == ["COLD1", "HOT1"]
    (closed,) = engine.positions.list_closed(engine.account().id)
    assert closed[1].symbol == "COLD2" and closed[0].exit_rule == "rotate"
    sides = [t.side for t in TransactionRepo(conn).list_chronological(engine.account().id)]
    assert sides == ["buy", "buy", "sell", "buy"]

    (event,) = [e for e in scan_events(result) if e["ev"] == "rotate"]
    assert event["sold"] == "COLD2" and event["bought_for"] == "HOT1"


def test_rotation_is_off_by_default(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, rotate_min_score=0.0)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and result.opened == []
    assert result.rotation is None
    assert _rotation_skips(result) == []


def test_rotation_happens_once_a_session(engine, provider, conn, monkeypatch):
    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT1", "HOT2")
    )
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.5"}, strong=("HOT1", "HOT2"))
    assert engine.scan(at=ROT_SWAP).rotation is not None

    # HOT2 is still the top unacted signal and COLD1 still eligible: no second swap.
    again = engine.scan(at=ROT_SWAP.replace(hour=12))
    assert again.closed == [] and again.opened == []
    assert _rotation_skips(again) == [
        "rotation: none for HOT2 (score 0.90) — already rotated today (once a session)"
    ]


def test_no_rotation_before_rotate_after_minutes(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    _swap_day(provider, {"COLD": "100.1"})
    early = engine.scan(at=ROT_SWAP.replace(hour=10, minute=15))
    assert early.closed == [] and early.rotation is None
    assert _rotation_skips(early) == ["rotation: none for HOT (score 0.90) — not before 10:30"]


def test_no_rotation_below_the_score_and_no_skip_line(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, rotate_min_score=0.95)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and _rotation_skips(result) == []


@pytest.mark.parametrize(
    ("spy", "why"),
    [
        (_spy(rising=False), "market not green on the last close"),
        ([], "no settled SPY bars"),
        # Newest bar seven days before the swap: the sync has stopped.
        (_spy(last=date(2024, 8, 28)), "too stale"),
    ],
)
def test_no_rotation_unless_the_market_is_green(engine, provider, conn, monkeypatch, spy, why):
    _rotation_engine(engine, provider, conn, monkeypatch, spy=spy)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and result.opened == [] and result.rotation is None
    (line,) = _rotation_skips(result)
    assert why in line


def test_rotation_ignores_todays_spy_bar(engine, provider, conn, monkeypatch):
    """Mid-session, today's daily bar is a close that has not happened. A crash
    stored for it (a sync run after the bell on a bad day, a bad print) must not
    decide a swap made at 11:00 on yesterday's close."""
    crash = DailyBar(
        date=ROT_SWAP.date(),
        open=Decimal("1"),
        high=Decimal("1"),
        low=Decimal("1"),
        close=Decimal("1"),
        volume=1_000,
    )
    _rotation_engine(engine, provider, conn, monkeypatch, spy=[*_spy(), crash])
    _swap_day(provider, {"COLD": "100.1"})
    assert engine.scan(at=ROT_SWAP).rotation is not None


def test_rotation_never_sells_a_holding_at_its_high(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    _swap_day(provider, {"COLD": "100.3"})  # above the 100.2 it was bought at
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == []
    assert _rotation_skips(result) == [
        "rotation: none for HOT (score 0.90) — no eligible holding to sell"
    ]


def test_rotation_never_sells_a_holding_bought_this_session(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, buy_at=ROT_SWAP.replace(hour=10))
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == []
    assert "no eligible holding" in _rotation_skips(result)[0]


def test_rotation_never_sells_a_let_run_position(engine, provider, conn, monkeypatch):
    from trd.repos.engine import LetRunRepo

    _rotation_engine(engine, provider, conn, monkeypatch)
    (row,) = engine.position_rows(open_only=True)
    LetRunRepo(conn).set(row.position.id, ROT_BUY)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == []
    assert "no eligible holding" in _rotation_skips(result)[0]


def test_rotation_never_sells_a_human_slot(engine, provider, conn, monkeypatch):
    """A human pick is the owner's: the engine neither counts it as one of its
    slots nor sells it to make room. COLD2 is colder, and human, so COLD1 goes."""
    from trd.models.engine import HUMAN_STRATEGY

    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT",)
    )
    cold2 = next(
        r.position for r in engine.position_rows(open_only=True) if r.instrument.symbol == "COLD2"
    )
    conn.execute("UPDATE engine_position SET strategy = ? WHERE id = ?", [HUMAN_STRATEGY, cold2.id])
    # One engine slot, held by COLD1: the book is full without the human slot.
    conn.execute("UPDATE engine_config SET max_positions = 1")
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.0"})
    result = engine.scan(at=ROT_SWAP)
    assert [(f.symbol, f.rule) for f in result.closed] == [("COLD1", "rotate")]
    assert [f.symbol for f in result.opened] == ["HOT"]
    held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
    assert held == ["COLD2", "HOT"]


def test_rotation_needs_the_margin_over_the_holdings_entry_score(
    engine, provider, conn, monkeypatch
):
    # 0.9 against COLD's 0.5 entry is a 0.4 margin: asking 0.5 keeps COLD.
    _rotation_engine(engine, provider, conn, monkeypatch, rotate_margin=0.5)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == []
    assert "no eligible holding" in _rotation_skips(result)[0]


@pytest.mark.parametrize(("max_r", "rotates"), [(0.25, False), (0.5, True)])
def test_rotation_leaves_a_holding_above_max_r(engine, provider, conn, monkeypatch, max_r, rotates):
    _rotation_engine(engine, provider, conn, monkeypatch, rotate_max_r=max_r)
    # It closed at 105 on Tuesday and slipped back to 101.5: off its closing
    # high, up ~+0.3R.
    seed(conn, "COLD", [_day(ROT_BUY.date(), "105")])
    _swap_day(provider, {"COLD": "101.5"})
    result = engine.scan(at=ROT_SWAP)
    assert (result.rotation is not None) is rotates
    if rotates:
        assert result.rotation is not None and 0.25 < result.rotation.sold_r < 0.5


def test_rotation_refuses_a_sale_the_replacement_cannot_follow_under_t1(
    engine, provider, conn, monkeypatch
):
    """Capital 1,100: Tuesday's buy leaves ~100 settled. COLD's proceeds settle
    Thursday, so without a bridge HOT cannot be paid for — and then COLD must
    not be sold either: a sale justified by HOT alone, with HOT never bought,
    is a worse exit and an empty slot."""
    _rotation_engine(engine, provider, conn, monkeypatch, capital=Decimal("1100"))
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and result.opened == [] and result.rotation is None
    (line,) = _rotation_skips(result)
    assert "unaffordable" in line and "COLD's sale pending (T+1)" in line
    assert [r.instrument.symbol for r in engine.position_rows(open_only=True)] == ["COLD"]


def test_rotation_with_a_bridge_sells_and_buys(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, capital=Decimal("1100"))
    engine.set_bridge(Decimal("1000"))
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert [(f.symbol, f.rule) for f in result.closed] == [("COLD", "rotate")]
    assert [f.symbol for f in result.opened] == ["HOT"]


def test_a_dry_run_scan_never_rotates(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(paper=False, at=ROT_SWAP)
    assert result.closed == [] and result.rotation is None
    assert [r.instrument.symbol for r in engine.position_rows(open_only=True)] == ["COLD"]


def test_a_live_engine_never_rotates_in_this_ticket(engine, provider, conn, monkeypatch):
    """SB-1949 writes the live sell. Until then a live engine with the knob set
    (a stored bag from before init refused it) leaves its book alone and writes
    no rotate intent."""
    from trd.repos.engine import OrderIntentRepo

    monkeypatch.setitem(STRATEGIES, "marked", _Marked())
    seed(conn, "COLD", _flat(100.0))
    seed(conn, "HOT", _flat(50.0))
    seed(conn, "SPY", _spy())
    provider.add_symbol("COLD", price="100.2")
    provider.add_symbol("HOT", price="50.1")
    engine.init(
        account_name="brokerage",
        symbols=["COLD", "HOT"],
        strategies=["marked"],
        position_size=Decimal("100"),
        max_positions=1,
        capital=Decimal("1000"),
        mode=EngineMode.LIVE,
    )
    # init and config set refuse it on live now; a home configured before that
    # can still carry it in the stored bag.
    conn.execute(
        "UPDATE engine_config SET exit_params = ?",
        [json.dumps({**engine.config().exit_params, "rotate_min_score": 0.5})],
    )
    instrument = InstrumentRepo(conn).get_by_symbol("COLD")
    assert instrument is not None
    signal = engine.signals.insert(
        run_id=None,
        instrument_id=instrument.id,
        strategy="marked",
        bar_ts=datetime(2024, 9, 3),
        fired_at=ROT_BUY,
        price=Decimal("100.2"),
        score=0.5,
        reason="marked at 0.5",
    )
    engine.positions.open(
        account_id=engine.account().id,
        instrument_id=instrument.id,
        signal_id=signal.id,
        strategy="marked",
        opened_at=ROT_BUY,
        entry_price=Decimal("100.2"),
        quantity=Decimal("1"),
        stop_price=Decimal("96.2"),
        target_price=Decimal("108.2"),
        atr_at_entry=Decimal("2"),
        last_bar_date=date(2024, 9, 3),
    )
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is None and result.closed == []
    assert _rotation_skips(result) == []
    intents = [i for i, _ in OrderIntentRepo(conn).list_for(engine.account().id)]
    assert not any(i.rule == "rotate" for i in intents)
    assert [r.instrument.symbol for r in engine.position_rows(open_only=True)] == ["COLD"]
    assert engine.status().rotate_min_score == 0.5  # shown, and flagged inactive by render


def test_status_shows_the_rotation_and_todays_swap(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    status = engine.status()
    assert status.rotate_min_score == 0.5 and status.rotated_today is None

    # A rotation closed today (the swap fixtures are pinned to 2024, status reads
    # the wall clock): recorded the way the scan books one.
    (row,) = engine.position_rows(open_only=True)
    engine.positions.close(
        row.position.id, mid_session(), Decimal("100.1"), "rotated out at -0.03R for HOT", "rotate"
    )
    status = engine.status()
    assert status.rotated_today == "COLD: rotated out at -0.03R for HOT"

    from trd.cli.render import engine_status_renderables

    text = "".join(_render(r) for r in engine_status_renderables(status))
    assert "on — a full book swaps its coldest holding for a signal scoring ≥ 0.5" in text
    assert "rotated today" in text and "COLD: rotated out at -0.03R for HOT" in text
    live = status.model_copy(update={"mode": EngineMode.LIVE})
    text = "".join(_render(r) for r in engine_status_renderables(live))
    assert "NOT active" in text and "SB-1949" in text


def test_the_scan_and_the_backtest_rotate_out_the_same_holding(engine, provider, conn, monkeypatch):
    """Parity (daily walk): the same book through `simulate` and through the paper
    scan sells the same holding for the same name. Both read a green SPY — the
    daily backtest on today's close, the scan on yesterday's — so the market
    check agrees; the holding is chosen by the shared `rotation_rule`/`coldest`."""
    from trd.engine.exits import DEFAULT_EXIT_PARAMS
    from trd.services.backtest import simulate

    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT",)
    )
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.5"})
    scanned = engine.scan(at=ROT_SWAP)
    assert scanned.rotation is not None

    def day(when: date, price: str, volume: int) -> DailyBar:
        value = Decimal(price)
        return DailyBar(
            date=when, open=value, high=value + 1, low=value - 1, close=value, volume=volume
        )

    tue, wed = ROT_BUY.date(), ROT_SWAP.date()
    book = {
        "COLD1": [*_flat(100.0), day(tue, "100.2", 8), day(wed, "100.1", 1_000)],
        "COLD2": [*_flat(100.0), day(tue, "100.2", 8), day(wed, "99.5", 1_000)],
        "HOT": [*_flat(50.0), day(tue, "50.1", 1_000), day(wed, "50.2", 7)],
    }
    replayed = simulate(
        book,
        strategies=["marked"],
        position_size=Decimal("1000"),
        max_positions=2,
        exit_params={**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5},
        regime_bars={"SPY": _spy(last=wed)},
    )
    assert replayed.rotations == 1
    (swap,) = [t for t in replayed.trades if t.rule == "rotate"]
    assert swap.symbol == scanned.rotation.sold == "COLD2"
    assert f"for {scanned.rotation.bought_for}" in swap.exit_reason


# ------------------------------------------------ rotation (SB-1941): QE gaps


def _vix(closes: list[str], last: date = date(2024, 9, 3)) -> list[DailyBar]:
    """^VIX closes ending on `last`, one per calendar day."""
    n = len(closes)
    return [
        DailyBar(
            date=last - timedelta(days=n - 1 - i),
            open=Decimal(c),
            high=Decimal(c),
            low=Decimal(c),
            close=Decimal(c),
            volume=0,
        )
        for i, c in enumerate(closes)
    ]


@pytest.mark.parametrize(("budget", "rotates"), [(0, True), (2, True), (1, False)])
def test_a_spent_entry_budget_is_not_a_full_book(
    engine, provider, conn, monkeypatch, budget, rotates
):
    """The book is full (COLD from Tuesday, NEW from 10:45 today). With the
    session's budget spent, a rotation would sell COLD for an entry the budget
    then refuses — so none is attempted, and no rotation line is written. With
    room in the budget (or none set) the same book rotates COLD."""
    _rotation_engine(engine, provider, conn, monkeypatch, strong=("HOT", "NEW"))
    conn.execute("UPDATE engine_config SET max_positions = 2")
    provider.add_symbol("NEW", price="50.2", volume=8)
    morning = engine.scan(at=ROT_SWAP.replace(hour=10, minute=45))
    assert [f.symbol for f in morning.opened] == ["NEW"]

    conn.execute("UPDATE engine_config SET max_entries_per_day = ?", [budget])
    _swap_day(provider, {"COLD": "100.1", "NEW": "50.15"})
    result = engine.scan(at=ROT_SWAP)
    if rotates:
        assert [(f.symbol, f.rule) for f in result.closed] == [("COLD", "rotate")]
        assert [f.symbol for f in result.opened] == ["HOT"]
    else:
        assert result.closed == [] and result.opened == [] and result.rotation is None
        assert _rotation_skips(result) == []
        assert any(s.startswith("entry budget spent") for s in result.skipped)
        held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
        assert held == ["COLD", "NEW"]


def test_no_rotation_for_a_top_candidate_an_exit_just_closed(engine, provider, conn, monkeypatch):
    """DROP is stopped out on this pass and signals 0.9 on the same bar, tied
    with HOT and first by symbol. The book is still full (max lowered to 1 with
    COLD left), but the rotation must not sell COLD for a name it just sold —
    and must not quietly fall through to HOT either: the top candidate alone
    justifies a swap."""
    _rotation_engine(engine, provider, conn, monkeypatch, holdings=("COLD", "DROP"))
    conn.execute("UPDATE engine_config SET max_positions = 1")
    provider.add_symbol("COLD", price="100.1")
    provider.add_symbol("DROP", price="90", volume=7)
    provider.add_symbol("HOT", price="50.2", volume=7)
    result = engine.scan(at=ROT_SWAP)
    assert [(f.symbol, f.rule) for f in result.closed] == [("DROP", "stop")]
    assert result.opened == [] and result.rotation is None
    assert _rotation_skips(result) == [
        "rotation: none for DROP (score 0.90) — an exit closed it on this bar"
    ]
    assert [r.instrument.symbol for r in engine.position_rows(open_only=True)] == ["COLD"]


def test_rotation_never_sells_a_holding_a_rule_trimmed_this_pass(
    engine, provider, conn, monkeypatch
):
    """COLD1 is the colder holding, but scale_out just sold part of it on this
    pass: it has exited once already, so the rotation takes COLD2 instead."""
    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), scale_out_pct=50
    )
    # A target COLD1 crosses at 99.5, while its R stays below rotate_max_r.
    conn.execute(
        "UPDATE engine_position SET target_price = 99.0 WHERE instrument_id = "
        "(SELECT id FROM instrument WHERE symbol = 'COLD1')"
    )
    _swap_day(provider, {"COLD1": "99.5", "COLD2": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert [(f.symbol, f.rule) for f in result.closed] == [
        ("COLD1", "scale_out"),
        ("COLD2", "rotate"),
    ]
    assert result.rotation is not None and result.rotation.sold == "COLD2"
    held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
    assert held == ["COLD1", "HOT"]


@pytest.mark.parametrize("margin", [None, 0.0])
def test_a_holding_with_no_entry_signal_cannot_be_outscored(
    engine, provider, conn, monkeypatch, margin
):
    """No signal row means no entry score: fail closed, whatever the margin."""
    params = {} if margin is None else {"rotate_margin": margin}
    _rotation_engine(engine, provider, conn, monkeypatch, **params)
    conn.execute("UPDATE engine_position SET signal_id = NULL")
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and result.rotation is None
    assert _rotation_skips(result) == [
        "rotation: none for HOT (score 0.90) — no eligible holding to sell"
    ]


def test_rotation_never_sells_a_holding_with_no_fresh_print(engine, provider, conn, monkeypatch):
    """COLD1's quote still reads the stored close (100.0): no print to sell at,
    so the warmer COLD2 goes even though COLD1 would be colder."""
    _rotation_engine(engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"))
    _swap_day(provider, {"COLD1": "100.0", "COLD2": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is not None and result.rotation.sold == "COLD2"


@pytest.mark.parametrize(
    ("vix", "why"),
    [
        (None, "^VIX is not registered, so the market is never green — run 'trd engine init'"),
        ([], "no settled ^VIX bars"),
        (_vix(["20"] * 5, last=date(2024, 8, 28)), "too stale"),
        # Yesterday 40 (above 30); today's stored bar 20 is the entry gate's,
        # never the rotation's — a close that has not happened yet.
        ([*_vix(["20", "40"]), *_vix(["20"], last=date(2024, 9, 4))], "VIX at or below 30"),
        (_vix(["40", "20"]), None),
    ],
)
def test_rotation_reads_vix_only_with_a_ceiling_set(engine, provider, conn, monkeypatch, vix, why):
    _rotation_engine(engine, provider, conn, monkeypatch, regime_vix_max=30)
    if vix is not None:
        seed(conn, "^VIX", vix)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    if why is None:
        assert result.rotation is not None and result.rotation.sold == "COLD"
    else:
        assert result.closed == [] and result.rotation is None
        (line,) = _rotation_skips(result)
        assert why in line


def test_a_stale_vix_is_irrelevant_without_a_ceiling(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    seed(conn, "^VIX", _vix(["80"] * 5, last=date(2024, 8, 1)))
    _swap_day(provider, {"COLD": "100.1"})
    assert engine.scan(at=ROT_SWAP).rotation is not None


def test_rotate_regime_sma_zero_needs_no_spy(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, spy=[], rotate_regime_sma=0)
    _swap_day(provider, {"COLD": "100.1"})
    assert engine.scan(at=ROT_SWAP).rotation is not None


@pytest.mark.parametrize(
    ("last", "rotates"), [(date(2024, 8, 30), True), (date(2024, 8, 29), False)]
)
def test_the_market_check_age_limit_is_five_calendar_days(
    engine, provider, conn, monkeypatch, last, rotates
):
    from trd.services.engine import ROTATE_MARKET_MAX_AGE_DAYS

    assert (ROT_SWAP.date() - date(2024, 8, 30)).days == ROTATE_MARKET_MAX_AGE_DAYS
    _rotation_engine(engine, provider, conn, monkeypatch, spy=_spy(last=last))
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert (result.rotation is not None) is rotates
    if not rotates:
        (line,) = _rotation_skips(result)
        assert "SPY's newest bar is 2024-08-29 (6 days old)" in line


def test_the_rotate_event_and_the_telegram_close(engine, provider, conn, monkeypatch):
    from trd.notify.messages import close_message, scan_messages
    from trd.services.engine import scan_events

    _rotation_engine(engine, provider, conn, monkeypatch)
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is not None

    events = scan_events(result)
    kinds = [e["ev"] for e in events]
    # closes -> rotate -> opens
    assert kinds.index("rotate") == kinds.index("close") + 1
    assert kinds.index("open") == kinds.index("rotate") + 1
    (event,) = [e for e in events if e["ev"] == "rotate"]
    assert set(event) == {"ev", "ts", "sold", "sold_r", "bought_for", "score", "entry_score"}
    assert event["ts"] == ROT_SWAP.isoformat()
    assert event["sold"] == "COLD" and event["bought_for"] == "HOT"
    assert isinstance(event["sold_r"], float) and event["sold_r"] < 0
    assert event["sold_r"] == float(result.rotation.sold_r)
    assert event["score"] == 0.9 and event["entry_score"] == 0.5

    (fill,) = result.closed
    text = close_message(fill, "swing")
    assert "COLD" in text.splitlines()[0]
    assert text.splitlines()[1].startswith("ROTATED OUT")
    assert "Rotation" in text  # the rule's display name, not the raw key
    assert "for HOT (score 0.90 vs entry 0.50)" in text
    # The close is told before the entry it made room for.
    messages = scan_messages(result, "swing")
    assert "ROTATED OUT" in messages[0] and "HOT" in messages[1]

    # No rotation, no event.
    quiet = result.model_copy(update={"rotation": None})
    assert not any(e["ev"] == "rotate" for e in scan_events(quiet))


def test_count_closed_on_counts_one_account_one_session_one_rule(
    engine, provider, conn, monkeypatch
):
    _rotation_engine(engine, provider, conn, monkeypatch)
    _swap_day(provider, {"COLD": "100.1"})
    assert engine.scan(at=ROT_SWAP).rotation is not None

    account = engine.account().id
    other = AccountRepo(conn).create("other-sim", AccountType.SIMULATION).id
    wed, tue = ROT_SWAP.date(), ROT_BUY.date()
    assert engine.positions.count_closed_on(account, wed, "rotate") == 1
    assert engine.positions.count_closed_on(account, tue, "rotate") == 0
    assert engine.positions.count_closed_on(account, wed + timedelta(days=1), "rotate") == 0
    assert engine.positions.count_closed_on(account, wed, "stop") == 0
    assert engine.positions.count_closed_on(other, wed, "rotate") == 0
    # The next session may rotate again: the once-a-session count starts over.
    assert engine.positions.count_closed_on(account, date(2024, 9, 5), "rotate") == 0


# ------------------------------------------- rotation (SB-1941): review fixes

ROT_THU = datetime(2024, 9, 5, 11, 0)


def test_at_its_high_is_judged_on_closes_not_intraday_quotes(engine, provider, conn, monkeypatch):
    """COLD printed 102 at Wednesday 11:00 (trail_high ratchets to it) and closed
    Wednesday at 100.5. Thursday at 100.6 it is above every CLOSE since entry:
    at its high to the daily backtest, so the scan must keep it too — not sell
    it for being below an intraday print no close ever reached."""
    from trd.engine.exits import DEFAULT_EXIT_PARAMS
    from trd.services.backtest import simulate

    _rotation_engine(engine, provider, conn, monkeypatch)
    provider.add_symbol("COLD", price="102")
    provider.add_symbol("HOT", price="50.1")
    assert engine.scan(at=ROT_SWAP).closed == []
    (row,) = engine.position_rows(open_only=True)
    assert row.position.trail_high == Decimal("102")
    tue, wed, thu = ROT_BUY.date(), ROT_SWAP.date(), ROT_THU.date()
    seed(conn, "COLD", [_day(wed, "100.5", high="102")])

    _swap_day(provider, {"COLD": "100.6"})
    scanned = engine.scan(at=ROT_THU)
    assert scanned.rotation is None and scanned.closed == []
    assert _rotation_skips(scanned) == [
        "rotation: none for HOT (score 0.90) — no eligible holding to sell"
    ]

    book = {
        "COLD": [
            *_flat(100.0),
            _day(tue, "100.2", 8),
            _day(wed, "100.5", high="102"),
            _day(thu, "100.6"),
        ],
        "HOT": [*_flat(50.0), _day(tue, "50.1"), _day(wed, "50.1"), _day(thu, "50.2", 7)],
    }
    replayed = simulate(
        book,
        strategies=["marked"],
        position_size=Decimal("1000"),
        max_positions=1,
        exit_params={**DEFAULT_EXIT_PARAMS, "rotate_min_score": 0.5},
        regime_bars={"SPY": _spy(last=thu)},
    )
    assert replayed.rotations == 0

    # Below Wednesday's close it is off its high on both sides, and goes.
    _swap_day(provider, {"COLD": "100.45"})
    assert engine.scan(at=ROT_THU.replace(hour=12)).rotation is not None


def test_at_its_high_compares_the_mark_at_stored_precision(engine, provider, conn, monkeypatch):
    """Tuesday closed at a float-rendered 100.400000015258789, stored to 8 dp as
    100.40000002. The same print on Thursday is AT that high; compared unrounded
    it reads 0.000000005 below and the holding would be sold."""
    _rotation_engine(engine, provider, conn, monkeypatch)
    seed(
        conn,
        "COLD",
        [_day(ROT_BUY.date(), "100.400000015258789"), _day(ROT_SWAP.date(), "100.3")],
    )
    _swap_day(provider, {"COLD": "100.400000015258789"})
    result = engine.scan(at=ROT_THU)
    assert result.rotation is None and result.closed == []
    assert "no eligible holding" in _rotation_skips(result)[0]


def test_a_taken_signal_stores_the_score_it_was_taken_on(engine, provider, conn, monkeypatch):
    """HOT first fires at 0.5 (Wednesday 10:00, too early to rotate) and is
    bought on its 0.9 at 11:00. The margin a later swap must clear is measured
    against the 0.9 it was bought on, not the bar's first firing: Thursday's
    0.85 is only 0.05 better, short of the 0.30 margin, so HOT stays."""
    monkeypatch.setitem(_Marked.SCORES, 9, 0.85)
    _rotation_engine(engine, provider, conn, monkeypatch, strong=("HOT", "WARM"))
    provider.add_symbol("COLD", price="100.1")
    provider.add_symbol("HOT", price="50.2", volume=8)
    early = engine.scan(at=ROT_SWAP.replace(hour=10))
    assert [(s.symbol, s.score) for s in early.signals] == [("HOT", 0.5)]

    provider.add_symbol("HOT", price="50.2", volume=7)
    swapped = engine.scan(at=ROT_SWAP)
    assert swapped.rotation is not None and swapped.rotation.bought_for == "HOT"
    hot = next(r for r in engine.position_rows(open_only=True) if r.instrument.symbol == "HOT")
    stored = engine.signals.by_id(hot.position.signal_id)
    assert stored is not None and stored.acted and stored.score == 0.9

    provider.add_symbol("HOT", price="50.1")
    provider.add_symbol("WARM", price="50.2", volume=9)
    thursday = engine.scan(at=ROT_THU)
    assert thursday.rotation is None and thursday.closed == []
    assert _rotation_skips(thursday) == [
        "rotation: none for WARM (score 0.85) — no eligible holding to sell"
    ]


def test_a_daily_engine_never_rotates_into_a_name_it_closed_earlier_today(
    engine, provider, conn, monkeypatch
):
    """X is stopped out at 10:45 and Y takes its slot. At 11:00 X signals 0.9 on
    a full book: the daily backtest decides once a session and never buys back
    a name closed on it, so neither does the scan — COLD is not sold for X."""
    _rotation_engine(engine, provider, conn, monkeypatch, holdings=("COLD", "X"), strong=("Y",))
    provider.add_symbol("COLD", price="100.1")
    provider.add_symbol("X", price="95", volume=7)
    provider.add_symbol("Y", price="50.2", volume=8)
    morning = engine.scan(at=ROT_SWAP.replace(hour=10, minute=45))
    assert [(f.symbol, f.rule) for f in morning.closed] == [("X", "stop")]
    assert [f.symbol for f in morning.opened] == ["Y"]

    later = engine.scan(at=ROT_SWAP)
    assert later.closed == [] and later.opened == [] and later.rotation is None
    assert _rotation_skips(later) == [
        "rotation: none for X (score 0.90) — a position in it was closed earlier today; "
        "a daily engine does not buy a name back the session it sold it"
    ]
    held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
    assert held == ["COLD", "Y"]


def test_an_over_full_book_never_rotates(engine, provider, conn, monkeypatch):
    """Two held, max lowered to one: the book must shrink to its max, not swap a
    holding and refill — that would keep it over-full forever."""
    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT",)
    )
    conn.execute("UPDATE engine_config SET max_positions = 1")
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.5"})
    result = engine.scan(at=ROT_SWAP)
    assert result.closed == [] and result.opened == [] and result.rotation is None
    assert _rotation_skips(result) == []
    held = sorted(r.instrument.symbol for r in engine.position_rows(open_only=True))
    assert held == ["COLD1", "COLD2"]


def test_the_near_target_check_reads_each_holdings_own_target(engine, provider, conn, monkeypatch):
    """COLD was opened with target_r 1.0. The config then moves to 3.0, which
    reaches new entries only. At +0.7R COLD is 0.3R from ITS target — inside the
    0.5R near-target band — so it is not sold, whatever today's config says."""
    from trd.services.engine_config import EngineConfigService

    _rotation_engine(engine, provider, conn, monkeypatch, target_r=1.0)
    (row,) = engine.position_rows(open_only=True)
    p = row.position
    EngineConfigService(conn).set(
        {"target_r": 3.0, "rotate_max_r": 1.0}, "later tuning", datetime(2024, 9, 3, 18, 0)
    )
    # It closed at its target on Tuesday and slipped back to ~+0.7R: off its high.
    seed(conn, "COLD", [_day(ROT_BUY.date(), f"{p.target_price:.2f}")])
    mark = p.entry_price + p.risk_per_share * 7 / 10
    _swap_day(provider, {"COLD": f"{mark:.2f}"})
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is None and result.closed == []
    assert "no eligible holding" in _rotation_skips(result)[0]


def test_a_short_spy_history_is_named_as_such(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch, spy=_spy(n=50))
    _swap_day(provider, {"COLD": "100.1"})
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is None
    assert _rotation_skips(result) == [
        "rotation: none for HOT (score 0.90) — only 50 settled SPY bars, needs 100 for its "
        "100-day — run 'trd sync --full'"
    ]


def test_a_missing_spy_instrument_says_run_engine_init(engine, provider, conn, monkeypatch):
    _rotation_engine(engine, provider, conn, monkeypatch)
    conn.execute(
        "DELETE FROM price_daily WHERE instrument_id = (SELECT id FROM instrument "
        "WHERE symbol = 'SPY')"
    )
    conn.execute("DELETE FROM instrument WHERE symbol = 'SPY'")
    _swap_day(provider, {"COLD": "100.1"})
    (line,) = _rotation_skips(engine.scan(at=ROT_SWAP))
    assert "SPY is not registered" in line and "run 'trd engine init'" in line


def test_the_unaffordable_line_floors_buying_power_to_the_cent(engine, provider, conn, monkeypatch):
    from decimal import ROUND_DOWN

    from trd.engine.settlement import settles_on

    _rotation_engine(engine, provider, conn, monkeypatch, capital=Decimal("1100"))
    _swap_day(provider, {"COLD": "100.1"})
    (row,) = engine.position_rows(open_only=True)
    result = engine.scan(at=ROT_SWAP)
    (line,) = _rotation_skips(result)
    ledger = engine.cash(ROT_SWAP.date())
    assert ledger is not None
    power = ledger.with_pending(
        Decimal("100.1") * row.position.remaining_quantity, settles_on(ROT_SWAP.date())
    ).buying_power
    assert f"${power.quantize(Decimal('0.01'), rounding=ROUND_DOWN):,.2f} buying power" in line


def test_a_day_engine_with_rotation_stored_never_rotates_and_says_so(
    engine, provider, conn, monkeypatch
):
    """A day engine's holdings are all from this session. A stored knob (from a
    home that predates the refusal) is shown as inactive, not as 'on'."""
    from trd.cli.render import engine_status_renderables

    _rotation_engine(engine, provider, conn, monkeypatch)
    status = engine.status().model_copy(update={"flat_at_minute": 1555})
    text = "".join(_render(r) for r in engine_status_renderables(status))
    assert "NOT active" in text and "day engine" in text


def test_quote_is_stale_compares_at_storage_precision(conn):
    """The prior close re-quoted with more digits than DECIMAL(24, 8) keeps is
    still the prior close — no print yet, not a fresh one."""
    from trd.engine.bars import BarSource
    from trd.models import Quote

    prior = "100.400000015258789"
    iid = seed(conn, "AAA", [_day(date(2024, 9, 3), prior)])
    source = BarSource(PriceRepo(conn), DAILY)
    stored = source.stored(iid)
    assert stored[-1].close == Decimal("100.40000002")
    now = datetime(2024, 9, 4, 11, 0)
    assert source.quote_is_stale(stored, Quote(symbol="AAA", price=Decimal(prior)), now)
    assert not source.quote_is_stale(stored, Quote(symbol="AAA", price=Decimal("100.41")), now)


def test_review_names_the_rotate_rule():
    from trd.services.review import ROTATE_INTENT, _rule_bits

    assert _rule_bits("rotate") == ("Rotation", ROTATE_INTENT)


def test_the_rotation_study_leaves_out_a_session_the_scan_rotated(
    engine, provider, conn, monkeypatch
):
    """The scan sold COLD2 for HOT1; HOT2 fired in the same pass on the full
    book. `trd engine rotation` must not measure that session as a swap that
    never happened, nor pair HOT2 with the holding the rotation already sold."""
    from trd.services.rotation import RotationService

    _rotation_engine(
        engine, provider, conn, monkeypatch, holdings=("COLD1", "COLD2"), strong=("HOT1", "HOT2")
    )
    _swap_day(provider, {"COLD1": "100.1", "COLD2": "99.5"}, strong=("HOT1", "HOT2"))
    result = engine.scan(at=ROT_SWAP)
    assert result.rotation is not None and result.rotation.sold == "COLD2"

    tue, wed = ROT_BUY.date(), ROT_SWAP.date()
    marks = {"COLD1": "100.1", "COLD2": "99.5", "HOT1": "50.2", "HOT2": "50.2"}
    for symbol, price in marks.items():
        hot = symbol.startswith("HOT")
        ahead = [_day(wed + timedelta(days=k), price) for k in range(1, 12)]
        seed(
            conn,
            symbol,
            [_day(tue, "50.1" if hot else "100.2"), _day(wed, price, 7 if hot else 1_000), *ahead],
        )
    report = RotationService(conn).report()
    assert [r for r in report.rows if r.session == wed] == []
    assert all(r.sold is None or r.sold.symbol != "COLD2" for r in report.rows)

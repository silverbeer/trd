"""The laggard exit (SB-2192): sell a holding far behind SPY on a hot day."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal as D

import pytest

from tests.test_engine import _flat, _Marked, seed
from trd.engine import REGISTRY as STRATEGIES
from trd.engine.laggard import day_pct, laggard_exit
from trd.errors import TrdError
from trd.models import DailyBar
from trd.services.backtest import BacktestService
from trd.services.engine import EngineService
from trd.services.exit_whatif import parse_variants


@pytest.fixture
def engine(conn, provider) -> EngineService:
    return EngineService(conn, provider)


BUY = datetime(2024, 9, 3, 11, 0)  # Tuesday
HOT_DAY = date(2024, 9, 4)  # Wednesday
LATE = datetime.combine(HOT_DAY, datetime.min.time()).replace(hour=15, minute=45)
FILLERS = tuple(f"F{i}" for i in range(8))


# ----------------------------------------------------------------- the decision


@pytest.mark.parametrize(
    ("move", "spy", "gap", "fires"),
    [
        ("-3", "2", "4", True),  # 5 pts behind
        ("-2", "2", "4", True),  # exactly 4
        ("-1", "2", "4", False),  # 3 behind
        ("-9", "2", "0", False),  # off
        (None, "2", "4", False),
        ("-9", None, "4", False),
    ],
)
def test_laggard_exit_fires_at_the_gap(move, spy, gap, fires):
    decision = laggard_exit(D(move) if move else None, D(spy) if spy else None, D(gap))
    assert (decision is not None) is fires
    if decision is not None:
        assert decision.rule == "laggard"
        assert "pts behind" in decision.reason


def test_day_pct_refuses_a_split_sized_move():
    assert day_pct(D(102), D(100)) == D(2)
    assert day_pct(D(40), D(100)) is None
    assert day_pct(D(100), None) is None


# ----------------------------------------------------------------- the live scan


def _engine(engine: EngineService, provider, conn, monkeypatch, gap: float = 4.0) -> None:
    """LAG and KEEP bought Tuesday on a full two-slot book; eight fillers make
    the universe for breadth."""
    monkeypatch.setitem(STRATEGIES, "marked", _Marked())
    for symbol in ("LAG", "KEEP", *FILLERS):
        seed(conn, symbol, _flat(100.0))
    engine.init(
        symbols=["LAG", "KEEP", *FILLERS],
        strategies=["marked"],
        position_size=D(1000),
        max_positions=2,
        exit_params={"laggard_gap": gap},
    )
    provider.add_symbol("LAG", price="100.2", volume=8)
    provider.add_symbol("KEEP", price="100.2", volume=8)
    for symbol in FILLERS:
        provider.add_symbol(symbol, price="100")
    provider.add_symbol("SPY", price="500", prev_close="500")
    bought = engine.scan(at=BUY)
    assert sorted(f.symbol for f in bought.opened) == ["KEEP", "LAG"]


def _hot_day(provider, lag: str = "97", fillers: str = "102") -> None:
    """SPY +2%; the fillers at `fillers` from 100; KEEP +1%; LAG at `lag` from 100.
    LAG at 97 is 5 points behind and still above its ~96.2 stop."""
    provider.add_symbol("SPY", price="510", prev_close="500")
    for symbol in FILLERS:
        provider.add_symbol(symbol, price=fillers, prev_close="100")
    provider.add_symbol("KEEP", price="101", prev_close="100")
    provider.add_symbol("LAG", price=lag, prev_close="100")


def test_a_hot_day_laggard_is_sold_near_the_close(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch)
    _hot_day(provider)
    result = engine.scan(at=LATE)
    assert result.temperature is not None and result.temperature.label == "hot"
    assert [(f.symbol, f.rule) for f in result.closed] == [("LAG", "laggard")]
    assert "5.0 pts behind (limit 4)" in result.closed[0].reason


def test_not_before_the_last_half_hour(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch)
    _hot_day(provider)
    assert engine.scan(at=LATE.replace(hour=15, minute=29)).closed == []


def test_off_by_default(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch, gap=0.0)
    _hot_day(provider)
    assert engine.scan(at=LATE).closed == []


def test_not_on_a_day_that_is_not_hot(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch)
    _hot_day(provider, fillers="99")  # SPY up, but the universe is red
    result = engine.scan(at=LATE)
    assert result.temperature is not None and result.temperature.label != "hot"
    assert result.closed == []


def test_never_in_the_entry_session(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch)
    _hot_day(provider)
    # Same Tuesday as the buy: the position was opened this session.
    assert engine.scan(at=BUY.replace(hour=15, minute=45)).closed == []


def test_never_a_let_run_position(engine, provider, conn, monkeypatch):
    _engine(engine, provider, conn, monkeypatch)
    (lag,) = [p for p, i in engine.positions.list_open(engine.account().id) if i.symbol == "LAG"]
    engine.let_run.set(lag.id, BUY)
    _hot_day(provider)
    assert engine.scan(at=LATE).closed == []


# ----------------------------------------------------------------- the backtest


def _bar(day: date, close: str, volume: int = 1_000, low: str | None = None) -> DailyBar:
    value = D(close)
    return DailyBar(
        date=day,
        open=value,
        high=value + 1,
        low=D(low) if low else value - 1,
        close=value,
        volume=volume,
    )


def _history(last_flat: date, n: int = 30) -> list[date]:
    return [last_flat - timedelta(days=n - 1 - i) for i in range(n)]


def test_the_backtest_sells_a_hot_day_laggard_at_the_close(engine, conn, monkeypatch):
    monkeypatch.setitem(STRATEGIES, "marked", _Marked())
    days = _history(date(2024, 9, 2))
    buy, hot, after = date(2024, 9, 3), date(2024, 9, 4), date(2024, 9, 5)
    # LAG and KEEP signal (volume 8) on the buy day and fill at its close. LAG's
    # hot-day bar never trades below 97, above its ~96 stop, so only the laggard
    # rule can close it there.
    for symbol in ("LAG", "KEEP"):
        seed(
            conn,
            symbol,
            [_bar(d, "100") for d in days]
            + [
                _bar(buy, "100", volume=8),
                _bar(
                    hot, "97" if symbol == "LAG" else "101", low="97" if symbol == "LAG" else None
                ),
            ]
            + [_bar(after, "90" if symbol == "LAG" else "101")],
        )
    for symbol in FILLERS:
        seed(
            conn,
            symbol,
            [_bar(d, "100") for d in [*days, buy]] + [_bar(hot, "102"), _bar(after, "102")],
        )
    seed(
        conn,
        "SPY",
        [_bar(d, "500") for d in [*days, buy]] + [_bar(hot, "510"), _bar(after, "510")],
    )
    engine.init(
        symbols=["LAG", "KEEP", *FILLERS],
        strategies=["marked"],
        position_size=D(1000),
        max_positions=2,
    )
    service = BacktestService(conn)

    on = service.run(start=days[0], params_override={"laggard_gap": 4.0})
    lag = [t for t in on.trades if t.symbol == "LAG"]
    assert [(t.rule, t.exit_date, t.exit_price) for t in lag] == [("laggard", hot, D("97"))]

    off = service.run(start=days[0])
    assert all(t.rule != "laggard" for t in off.trades)


def test_what_if_refuses_the_laggard_gap():
    with pytest.raises(TrdError, match="laggard_gap changes which trades exist"):
        parse_variants(["laggard_gap=4"])

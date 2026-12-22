"""The green dot (SB-2301): the slow stochastic and the two rules built on it."""

import duckdb
import pytest

from trd.engine import REGISTRY as STRATEGIES
from trd.indicators.math import stochastic
from trd.services import EngineService

from .conftest import FakeProvider
from .test_engine import ctx, downtrend, make_bars, uptrend


def test_stochastic_known_values() -> None:
    # A close at the top of its range reads 100, at the bottom 0, mid 50.
    highs = [10.0] * 6
    lows = [0.0] * 6
    closes = [10.0, 0.0, 5.0, 10.0, 0.0, 5.0]
    fast, slow = stochastic(highs, lows, closes, period=2, smooth_k=2, smooth_d=2)
    # raw %K from bar 1: 0, 50, 100, 0, 50 -> fast (SMA2) from bar 2, slow from bar 3
    assert fast == [None, None, 25.0, 75.0, 50.0, 25.0]
    assert slow == [None, None, None, 50.0, 62.5, 37.5]


def test_stochastic_flat_range_reads_fifty() -> None:
    fast, slow = stochastic([5.0] * 5, [5.0] * 5, [5.0] * 5, period=2, smooth_k=2, smooth_d=2)
    assert fast[-1] == 50.0 and slow[-1] == 50.0


def test_stochastic_short_series_is_all_none() -> None:
    fast, slow = stochastic([1.0, 2.0], [0.0, 1.0], [1.0, 2.0], period=10, smooth_k=4, smooth_d=4)
    assert fast == [None, None] and slow == [None, None]


def _dip_then_turn(base: list[float], depth: float = 0.9) -> list[float]:
    top = base[-1]
    dip = [top * (1 - (1 - depth) * i / 6) for i in range(1, 7)]
    return base + dip + [dip[-1] * (1 + 0.012 * i) for i in range(1, 9)]


def _fired(key: str, closes: list[float], tail: int = 8) -> list[int]:
    bars = make_bars(closes)
    return [
        i
        for i in range(len(closes) - tail, len(closes))
        if STRATEGIES[key].evaluate(ctx(bars[: i + 1])) is not None
    ]


def test_green_dot_fires_once_on_the_turn_after_a_dip_in_an_uptrend() -> None:
    closes = _dip_then_turn(uptrend(240))
    fired = _fired("green_dot", closes)
    assert len(fired) == 1, fired
    signal = STRATEGIES["green_dot"].evaluate(ctx(make_bars(closes[: fired[0] + 1])))
    assert signal is not None
    assert "green dot" in signal.reason
    assert 0 <= signal.score <= 1


def test_green_dot_never_fires_in_a_downtrend() -> None:
    assert _fired("green_dot", _dip_then_turn(downtrend(240)), tail=14) == []


def test_green_dot_needs_the_pullback_zone() -> None:
    """A cross from up high (slow >= 50) is a wiggle in a rally, not a dot."""
    closes = uptrend(240, drift=0.004, wobble=0.0)
    # Straight line up: the stochastic sits near 100 the whole way.
    assert _fired("green_dot", closes, tail=20) == []


def test_green_dot_band_variant_needs_a_lower_band_touch() -> None:
    deep = _dip_then_turn(uptrend(240), depth=0.85)
    assert _fired("green_dot_bb", deep, tail=14)
    # Every band dot is also a plain dot.
    assert set(_fired("green_dot_bb", deep, tail=14)) <= set(_fired("green_dot", deep, tail=14))


def test_init_leaves_rules_under_measurement_off(
    conn: duckdb.DuckDBPyConnection, provider: FakeProvider
) -> None:
    provider.add_symbol("AAA", price="100")
    engine = EngineService(conn, provider)
    config, _, _ = engine.init(symbols=["AAA"])
    assert "green_dot" not in config.strategies
    assert "green_dot_bb" not in config.strategies


@pytest.mark.parametrize("key", ["green_dot", "green_dot_bb"])
def test_green_dot_can_be_named_at_init(
    conn: duckdb.DuckDBPyConnection, provider: FakeProvider, key: str
) -> None:
    provider.add_symbol("AAA", price="100")
    config, _, _ = EngineService(conn, provider).init(symbols=["AAA"], strategies=[key])
    assert config.strategies == [key]

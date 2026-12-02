"""`trd engine config` (SB-1824): show and change exit params on a running engine.

The change is the exit-param bag on the existing config row, in place, so the
engine keeps its id, account and universe; the next scan reads the new value,
and an 'open positions' param reaches the trades already on. Every refusal
happens before any write; every change is audited with its reason.
"""

import json
from datetime import date, datetime
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from trd.cli.app import app
from trd.engine import exits as exit_rules
from trd.engine.exits import DEFAULT_EXIT_PARAMS
from trd.errors import TrdError
from trd.models import EngineMode
from trd.repos.engine import EngineConfigRepo
from trd.services.engine_config import AUDIT_FILENAME, EngineConfigService, ParamScope

from .test_engine import _open_a_trade, engine  # noqa: F401 — fixture

NOW = datetime(2026, 11, 27, 15, 0)
runner = CliRunner()


def _paper(engine, provider):  # noqa: F811
    provider.add_symbol("AAA", price="100")
    engine.init(symbols=["AAA"], strategies=["breakout"])


def test_show_lists_every_param_with_its_default_and_scope(engine, provider, conn):  # noqa: F811
    _paper(engine, provider)
    view = EngineConfigService(conn).show()
    keys = [p.key for p in view.params]
    assert keys == list(DEFAULT_EXIT_PARAMS)
    by = {p.key: p for p in view.params}
    assert by["trail_atr_mult"].value == 3.0 and by["trail_atr_mult"].changed is False
    assert by["trail_atr_mult"].scope == ParamScope.OPEN
    assert by["stop_atr_mult"].scope == ParamScope.NEW
    for key in (
        "rotate_min_score",
        "rotate_after_minutes",
        "rotate_max_r",
        "rotate_regime_sma",
        "rotate_margin",
    ):
        # The paper scan rotates (SB-1941): read every pass, against the open book.
        assert by[key].scope == ParamScope.OPEN
    assert by["max_per_symbol"].scope == ParamScope.BACKTEST


def test_set_changes_the_bag_in_place_and_keeps_the_config(engine, provider, conn, tmp_path):  # noqa: F811
    _paper(engine, provider)
    before = EngineConfigRepo(conn).get()
    assert before is not None

    change = EngineConfigService(conn).set(
        {"trail_atr_mult": 1.5}, "protect the wins", NOW, audit_dir=tmp_path
    )

    after = EngineConfigRepo(conn).get()
    assert after is not None
    assert after.id == before.id
    assert after.account_id == before.account_id
    assert after.watchlist == before.watchlist
    assert after.strategies == before.strategies
    assert after.exit_params["trail_atr_mult"] == 1.5
    # every other param untouched
    assert {k: v for k, v in after.exit_params.items() if k != "trail_atr_mult"} == {
        k: v for k, v in before.exit_params.items() if k != "trail_atr_mult"
    }
    assert [(c.key, c.old, c.new) for c in change.changes] == [("trail_atr_mult", 3.0, 1.5)]

    lines = (tmp_path / AUDIT_FILENAME).read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["key"] == "trail_atr_mult" and entry["old"] == 3.0 and entry["new"] == 1.5
    assert entry["reason"] == "protect the wins"


def test_setting_the_same_value_writes_nothing(engine, provider, conn, tmp_path):  # noqa: F811
    _paper(engine, provider)
    change = EngineConfigService(conn).set(
        {"trail_atr_mult": 3.0}, "no-op", NOW, audit_dir=tmp_path
    )
    assert change.changes == []
    assert not (tmp_path / AUDIT_FILENAME).exists()


@pytest.mark.parametrize(
    ("values", "reason", "match"),
    [
        ({"trail_mult": 1.5}, "x", "Unknown exit params: trail_mult"),
        ({"max_per_symbol": 2}, "x", "backtest only"),
        ({"trail_atr_mult": 0}, "x", "greater than 0"),
        ({"trail_atr_mult": -1}, "x", ">= 0"),
        ({"trail_atr_mult": float("nan")}, "x", ">= 0"),
        ({"trail_atr_mult": 1.5}, "  ", "--reason is required"),
        ({}, "x", "Nothing to set"),
        ({"flat_at_minute": 1555}, "x", "daily"),
    ],
)
def test_refusals_happen_before_any_write(engine, provider, conn, tmp_path, values, reason, match):  # noqa: F811
    _paper(engine, provider)
    before = EngineConfigRepo(conn).get()
    with pytest.raises(TrdError, match=match):
        EngineConfigService(conn).set(values, reason, NOW, audit_dir=tmp_path)
    assert EngineConfigRepo(conn).get() == before
    assert not (tmp_path / AUDIT_FILENAME).exists()


def test_a_paper_engine_takes_the_rotate_params(engine, provider, conn, tmp_path):  # noqa: F811
    _paper(engine, provider)
    change = EngineConfigService(conn).set(
        {"rotate_min_score": 0.5, "rotate_margin": 0.2}, "try rotation", NOW, audit_dir=tmp_path
    )
    assert {c.key: (c.new, c.scope) for c in change.changes} == {
        "rotate_min_score": (0.5, ParamScope.OPEN),
        "rotate_margin": (0.2, ParamScope.OPEN),
    }
    config = EngineConfigRepo(conn).get()
    assert config is not None and config.exit_params["rotate_min_score"] == 0.5


def _live_engine(engine, provider):  # noqa: F811
    provider.add_symbol("AAA", price="100")
    engine.init(
        account_name="brokerage",
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("50"),
        capital=Decimal("500"),
        mode=EngineMode.LIVE,
    )


def test_a_live_engine_refuses_rotation_until_sb_1949(engine, provider, conn, tmp_path):  # noqa: F811
    _live_engine(engine, provider)
    before = EngineConfigRepo(conn).get()
    with pytest.raises(TrdError, match=r"live engine does not rotate yet.*SB-1949"):
        EngineConfigService(conn).set({"rotate_min_score": 0.5}, "x", NOW, audit_dir=tmp_path)
    assert EngineConfigRepo(conn).get() == before
    assert not (tmp_path / AUDIT_FILENAME).exists()
    # Off, and the other rotate knobs, change nothing a live scan does: allowed.
    change = EngineConfigService(conn).set(
        {"rotate_min_score": 0.0, "rotate_margin": 0.4}, "tune for later", NOW
    )
    assert [c.key for c in change.changes] == ["rotate_margin"]


def test_a_live_engine_refuses_a_flat_at_time(engine, provider, conn):  # noqa: F811
    provider.add_symbol("AAA", price="100")
    engine.init(
        account_name="brokerage",
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("50"),
        capital=Decimal("500"),
        mode=EngineMode.LIVE,
    )
    with pytest.raises(TrdError, match="no flat-at"):
        EngineConfigService(conn).set({"flat_at_minute": 1555}, "x", NOW)
    # ... while the trail itself is fine on a live engine
    change = EngineConfigService(conn).set({"trail_atr_mult": 1.5}, "protect wins", NOW)
    assert change.changes[0].new == 1.5


def test_the_new_trail_reaches_a_position_already_open(engine, provider, conn):  # noqa: F811
    """The point of the change: an open trade's trailing stop moves up on the next
    pass, because the rule reads the config's multiplier, not one frozen at entry."""
    _paper(engine, provider)
    _open_a_trade(engine, conn)
    pos = engine.positions.list_open(engine.account().id)[0][0]
    engine.positions.touch(pos.id, Decimal("130"), 3, date(2026, 8, 4))  # peaked at 130, ATR 5

    change = EngineConfigService(conn).set({"trail_atr_mult": 1.5}, "tighter", NOW)
    assert change.open_positions == ["AAA"]

    # explain() reads the live config: 130 - 1.5 x 5 = 122.5 (it was 130 - 3 x 5 = 115)
    trail = {e.rule: e for e in engine.explain("AAA").exits}["trail"]
    assert trail.level == Decimal("122.5")

    # and the exit rule fires at a price the old 3x trail would have held through
    pos = engine.positions.list_open(engine.account().id)[0][0]
    config = EngineConfigRepo(conn).get()
    assert config is not None
    params = {**DEFAULT_EXIT_PARAMS, **config.exit_params}
    hit = exit_rules.TrailingStop().check(pos, [], [], Decimal("120"), params, NOW, "1d")
    assert hit is not None and hit.level == Decimal("122.5")
    old = {**params, "trail_atr_mult": 3.0}
    assert exit_rules.TrailingStop().check(pos, [], [], Decimal("120"), old, NOW, "1d") is None


def test_cli_show_and_set(cli_env, tmp_path):
    cli_env.add_symbol("AAA", price="100")
    assert runner.invoke(app, ["engine", "init", "--symbols", "AAA"]).exit_code == 0

    res = runner.invoke(
        app,
        ["engine", "config", "set", "-p", "trail_atr_mult=1.5", "--reason", "protect", "--json"],
    )
    assert res.exit_code == 0, res.output
    body = json.loads(res.output)
    assert body["changes"][0]["new"] == 1.5

    shown = json.loads(runner.invoke(app, ["engine", "config", "--json"]).output)
    trail = next(p for p in shown["params"] if p["key"] == "trail_atr_mult")
    assert trail["value"] == 1.5 and trail["changed"] is True

    bad = runner.invoke(app, ["engine", "config", "set", "-p", "nope=1", "--reason", "x", "--json"])
    assert bad.exit_code != 0
    assert json.loads(bad.output)["error"]


def test_cli_set_requires_a_reason(cli_env):
    cli_env.add_symbol("AAA", price="100")
    assert runner.invoke(app, ["engine", "init", "--symbols", "AAA"]).exit_code == 0
    res = runner.invoke(app, ["engine", "config", "set", "-p", "trail_atr_mult=1.5"])
    assert res.exit_code != 0


def test_the_positions_view_shows_the_configured_trail(engine, provider, conn):  # noqa: F811
    """SB-1826: the stop a view shows is the stop TrailingStop fires at. It was
    hardcoded at 3 x ATR, so a live engine set to 1.5 sold at 122.5 while
    'engine positions' and 'live-report' still printed 115."""
    _paper(engine, provider)
    _open_a_trade(engine, conn)
    pos = engine.positions.list_open(engine.account().id)[0][0]
    engine.positions.touch(pos.id, Decimal("130"), 3, date(2026, 8, 4))

    assert engine.position_rows()[0].stop_in_force == Decimal("115")  # 130 - 3 x 5
    EngineConfigService(conn).set({"trail_atr_mult": 1.5}, "tighter", NOW)
    row = engine.position_rows()[0]
    assert row.stop_in_force == Decimal("122.5")  # 130 - 1.5 x 5
    # mark 100 sits under the new stop: nothing protected below it, so risk is floored at 0
    assert row.risk_at_stop == Decimal(0)


def test_the_view_keeps_the_initial_stop_until_the_trail_activates(engine, provider, conn):  # noqa: F811
    _paper(engine, provider)
    _open_a_trade(engine, conn)  # entry 100, stop 90, 1R = 10
    pos = engine.positions.list_open(engine.account().id)[0][0]
    engine.positions.touch(pos.id, Decimal("115"), 3, date(2026, 8, 4))
    EngineConfigService(conn).set({"trail_atr_mult": 1.0, "trail_activate_r": 2}, "x", NOW)
    # peaked at +1.5R, activation needs +2R: TrailingStop does not fire, the view agrees
    assert engine.position_rows()[0].stop_in_force == Decimal("90")
    engine.positions.touch(pos.id, Decimal("125"), 4, date(2026, 8, 5))
    assert engine.position_rows()[0].stop_in_force == Decimal("120")  # 125 - 1 x 5


def test_live_rotation_must_be_zeroed_first(engine, provider, conn, tmp_path):  # noqa: F811
    """`init` refuses rotate_min_score > 0 on a live engine. A home configured
    before that refusal can still carry it in the stored bag: there it blocks
    nothing else — `set` refuses only a change that turns rotation ON — and
    setting it back to 0 goes through, persisted and audited."""
    provider.add_symbol("AAA", price="100")
    live = {
        "account_name": "brokerage",
        "symbols": ["AAA"],
        "strategies": ["momentum"],
        "position_size": Decimal("50"),
        "capital": Decimal("500"),
        "mode": EngineMode.LIVE,
    }
    with pytest.raises(TrdError, match=r"live engine does not rotate yet.*SB-1949"):
        engine.init(**live, exit_params={"rotate_min_score": 0.5})
    assert EngineConfigRepo(conn).get() is None

    engine.init(**live)
    config = EngineConfigRepo(conn).get()
    assert config is not None
    conn.execute(
        "UPDATE engine_config SET exit_params = ?",
        [json.dumps({**config.exit_params, "rotate_min_score": 0.5})],
    )
    service = EngineConfigService(conn)
    service.set({"trail_atr_mult": 2.0}, "tune", NOW, audit_dir=tmp_path)
    config = EngineConfigRepo(conn).get()
    assert config is not None and config.exit_params["trail_atr_mult"] == 2.0

    with pytest.raises(TrdError, match="live engine does not rotate yet"):
        service.set({"rotate_min_score": 0.6}, "x", NOW, audit_dir=tmp_path)

    change = service.set({"rotate_min_score": 0.0}, "off on live", NOW, audit_dir=tmp_path)
    assert [(c.key, c.old, c.new) for c in change.changes] == [("rotate_min_score", 0.5, 0.0)]
    config = EngineConfigRepo(conn).get()
    assert config is not None and config.exit_params["rotate_min_score"] == 0.0
    assert "off on live" in (tmp_path / AUDIT_FILENAME).read_text()


def _day_engine(engine, provider, **params):  # noqa: F811
    provider.add_symbol("AAA", price="100")
    engine.init(
        symbols=["AAA"],
        strategies=["breakout"],
        timeframe="5m",
        exit_params={"flat_at_minute": 1555, **params},
    )


def test_a_day_engine_refuses_rotation(engine, provider, conn, tmp_path):  # noqa: F811
    with pytest.raises(TrdError, match=r"day engine .* does not rotate"):
        _day_engine(engine, provider, rotate_min_score=0.5)
    _day_engine(engine, provider)
    with pytest.raises(TrdError, match=r"day engine .* does not rotate"):
        EngineConfigService(conn).set({"rotate_min_score": 0.5}, "x", NOW, audit_dir=tmp_path)
    assert not (tmp_path / AUDIT_FILENAME).exists()
    by = {p.key: p for p in EngineConfigService(conn).show().params}
    assert by["rotate_min_score"].scope == ParamScope.INACTIVE


def test_a_paper_engine_with_rotation_cannot_become_a_day_engine(
    engine,  # noqa: F811
    provider,
    conn,
):
    provider.add_symbol("AAA", price="100")
    engine.init(
        symbols=["AAA"],
        strategies=["breakout"],
        timeframe="5m",
        exit_params={"rotate_min_score": 0.5},
    )
    with pytest.raises(TrdError, match=r"day engine .* does not rotate"):
        EngineConfigService(conn).set({"flat_at_minute": 1555}, "x", NOW)


def test_rotate_params_are_inactive_on_a_live_engine(engine, provider, conn):  # noqa: F811
    """A live engine does not rotate (SB-1949): its rotate_* knobs reach nothing,
    and must not be reported as reaching the open book."""
    provider.add_symbol("AAA", price="100")
    engine.init(
        account_name="brokerage",
        symbols=["AAA"],
        strategies=["momentum"],
        position_size=Decimal("50"),
        capital=Decimal("500"),
        mode=EngineMode.LIVE,
    )
    by = {p.key: p for p in EngineConfigService(conn).show().params}
    for key in ("rotate_min_score", "rotate_margin", "rotate_max_r"):
        assert by[key].scope == ParamScope.INACTIVE
    assert by["regime_vix_max"].scope == ParamScope.ENTRY
    change = EngineConfigService(conn).set({"rotate_margin": 0.4}, "for later", NOW)
    assert [(c.key, c.scope) for c in change.changes] == [("rotate_margin", ParamScope.INACTIVE)]
    assert change.open_positions == []


def test_regime_vix_max_reaches_open_positions_with_rotation_on(
    engine,  # noqa: F811
    provider,
    conn,
):
    """With rotation on, the VIX ceiling also decides whether a holding is sold
    — not only whether to buy."""
    _paper(engine, provider)
    service = EngineConfigService(conn)
    by = {p.key: p for p in service.show().params}
    assert by["regime_vix_max"].scope == ParamScope.ENTRY
    change = service.set({"rotate_min_score": 0.5, "regime_vix_max": 25}, "rotate", NOW)
    assert {c.key: c.scope for c in change.changes} == {
        "rotate_min_score": ParamScope.OPEN,
        "regime_vix_max": ParamScope.OPEN,
    }
    by = {p.key: p for p in service.show().params}
    assert by["regime_vix_max"].scope == ParamScope.OPEN


@pytest.mark.parametrize("key", ["rotate_regime_sma", "rotate_after_minutes"])
def test_integer_knobs_refuse_a_fraction(engine, provider, conn, key):  # noqa: F811
    """int() would read 0.5 as 0 — for rotate_regime_sma that switches the SPY
    half of the market check off while `config` shows 0.5."""
    _paper(engine, provider)
    with pytest.raises(TrdError, match=f"{key}: must be a whole number"):
        EngineConfigService(conn).set({key: 0.5}, "x", NOW)
    EngineConfigService(conn).set({key: 50}, "whole", NOW)
    with pytest.raises(TrdError, match="must be a whole number"):
        engine.init(symbols=["AAA"], strategies=["breakout"], exit_params={key: 0.5})


def test_rotate_params_through_the_cli_on_a_paper_engine(cli_env):
    """The CLI path: no longer refused as backtest-only, reported as reaching
    open positions, and shown as changed afterwards."""
    cli_env.add_symbol("AAA", price="100")
    assert runner.invoke(app, ["engine", "init", "--symbols", "AAA"]).exit_code == 0
    res = runner.invoke(
        app,
        [
            "engine",
            "config",
            "set",
            "-p",
            "rotate_min_score=0.6",
            "--reason",
            "paper try",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    (row,) = json.loads(res.output)["changes"]
    assert row["key"] == "rotate_min_score" and row["new"] == 0.6
    assert row["scope"] == ParamScope.OPEN.value

    shown = json.loads(runner.invoke(app, ["engine", "config", "--json"]).output)
    rot = next(p for p in shown["params"] if p["key"] == "rotate_min_score")
    assert rot["value"] == 0.6 and rot["changed"] is True

"""Rotation study (SB-1537): what swapping the coldest holding for a blocked signal did.

Hand-built daily bars so every number is known by construction. Each bar's high
and low sit 1 either side of its close, so ATR(14) is 2 on a flat series and the
stop plan_entry would set (2 x ATR) is 4 below the entry: 1R = 4, target (2R) = 8.
"""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from typer.testing import CliRunner

from trd.engine.bars import BarSource
from trd.engine.exits import DEFAULT_EXIT_PARAMS
from trd.engine.settlement import CashLedger
from trd.models import (
    DailyBar,
    EnginePosition,
    EngineSignal,
    Instrument,
    InstrumentType,
    PositionStatus,
)
from trd.services.rotation import (
    Holding,
    RotationRule,
    coldest,
    managed_return,
    measure_rotations,
    rotation_rule,
    rotation_settings,
    summarize,
)

DAILY = BarSource.stamper("1d")
START = date(2026, 6, 1)
PARAMS = {"stop_atr_mult": 2.0, "target_r": 2.0, "indicator_grace_sessions": 3.0}
DECIDE = 20  # the bar index the blocked signal fires on


def day(i: int) -> date:
    return START + timedelta(days=i)


def bars(closes: list[float]) -> list[DailyBar]:
    return [
        DailyBar(
            date=day(i),
            open=Decimal(str(c)),
            high=Decimal(str(c + 1)),
            low=Decimal(str(c - 1)),
            close=Decimal(str(c)),
            volume=1_000,
        )
        for i, c in enumerate(closes)
    ]


def inst(n: int, symbol: str) -> Instrument:
    return Instrument(id=n, symbol=symbol, type=InstrumentType.STOCK)


def held(
    pid: int, iid: int, opened: int, entry: str = "100", closed: tuple[int, str] | None = None
) -> EnginePosition:
    e = Decimal(entry)
    return EnginePosition(
        id=pid,
        account_id=1,
        instrument_id=iid,
        strategy="momentum",
        opened_at=datetime.combine(day(opened), time(10, 0)),
        entry_price=e,
        quantity=Decimal("1"),
        stop_price=e - 10,
        target_price=e + 20,
        atr_at_entry=Decimal("5"),
        trail_high=e,
        status=PositionStatus.CLOSED if closed else PositionStatus.OPEN,
        closed_at=datetime.combine(day(closed[0]), time(15, 0)) if closed else None,
        exit_price=Decimal(closed[1]) if closed else None,
    )


def signal(n: int, iid: int, at: int, score: float = 0.5, acted: bool = False) -> EngineSignal:
    return EngineSignal(
        id=n,
        instrument_id=iid,
        strategy="pullback",
        bar_ts=datetime.combine(day(at), time.min),
        fired_at=datetime.combine(day(at), time(11, 0)),
        price=Decimal("100"),
        score=score,
        reason="test",
        acted=acted,
    )


FLAT = [100.0] * 30


def test_managed_return_takes_whichever_level_is_touched_first() -> None:
    entry, risk = Decimal("100"), Decimal("4")
    up = bars([101, 104, 108])  # 108 + 1 high reaches the 108 target on bar 3
    assert managed_return(up, entry, risk, Decimal(2)) == (Decimal("0.08"), "target")
    down = bars([99, 96])  # bar 2 low 95 is under the 96 stop
    assert managed_return(down, entry, risk, Decimal(2)) == (Decimal("-0.04"), "stop")
    flat = bars([101, 102])
    assert managed_return(flat, entry, risk, Decimal(2)) == (Decimal("0.02"), "horizon")


def _h(pid: int, r: str, sessions: int = 5, **extra) -> Holding:
    return Holding(
        position_id=pid,
        symbol=f"S{pid}",
        strategy="x",
        sessions_held=sessions,
        r_now=Decimal(r),
        mark=Decimal(1),
        **extra,
    )


def test_coldest_skips_the_grace_period_and_trades_near_target() -> None:
    """The study's rule, unchanged by SB-1938: grace and near-target only."""
    picks = [_h(1, "-0.9", 1), _h(2, "-0.2", 5), _h(3, "1.6", 5), _h(4, "0.4", 4)]
    # 1 is coldest but still inside its grace; 3 is within 0.5R of a 2R target.
    study = RotationRule(target_r=Decimal(2), grace_bars=3)
    pick = coldest(picks, study)
    assert pick is not None and pick.position_id == 2
    assert coldest([_h(1, "-0.9", 1)], study) is None
    # The fields the backtest rule reads do not move the study's pick.
    flagged = [_h(2, "-0.2", 5, at_high=True, opened_this_session=True, entry_score=0.9)]
    picked = coldest(flagged, study)
    assert picked is not None and picked.position_id == 2


# The backtest rule (SB-1938) with the defaults it ships with.
RULE = RotationRule(
    target_r=Decimal(2),
    max_r=Decimal("0.25"),
    margin=0.30,
    exempt_at_high=True,
    exempt_same_session=True,
)


def test_the_rule_needs_flat_or_slipping_off_its_high_and_not_bought_today() -> None:
    assert coldest([_h(1, "0.3", entry_score=0.5)], RULE, 0.9) is None  # above max R
    assert coldest([_h(1, "0.1", entry_score=0.5, at_high=True)], RULE, 0.9) is None
    assert coldest([_h(1, "0.1", entry_score=0.5, opened_this_session=True)], RULE, 0.9) is None
    # No grace: one session held is enough, and a loser qualifies.
    loser = coldest([_h(1, "-0.8", 1, entry_score=0.5)], RULE, 0.9)
    assert loser is not None and loser.position_id == 1


def test_the_rule_needs_the_candidate_to_outscore_the_entry() -> None:
    assert coldest([_h(1, "0", entry_score=0.7)], RULE, 0.9) is None  # 0.2 < 0.3
    # Exactly the margin passes, whatever float subtraction makes of it.
    exact = coldest([_h(1, "0", entry_score=0.4)], RULE, 0.7)
    assert exact is not None
    # No entry score recorded, or no candidate score: fails closed.
    assert coldest([_h(1, "0")], RULE, 0.9) is None
    assert coldest([_h(1, "0", entry_score=0.1)], RULE) is None


def test_the_rule_boundaries_max_r_inclusive_margin_just_short() -> None:
    # R exactly at max_r is "flat or slipping"; a hair above is not.
    assert coldest([_h(1, "0.25", entry_score=0.5)], RULE, 0.9) is not None
    assert coldest([_h(1, "0.2500001", entry_score=0.5)], RULE, 0.9) is None
    # A hair short of the margin is short, not rounded up to it.
    assert coldest([_h(1, "0", entry_score=0.6000001)], RULE, 0.9) is None
    # A candidate scoring BELOW the holding's entry is never a swap.
    assert coldest([_h(1, "-0.5", entry_score=0.9)], RULE, 0.5) is None


def test_the_rule_picks_the_coldest_of_the_eligible() -> None:
    picks = [
        _h(1, "-0.9", entry_score=0.5, at_high=False, opened_this_session=True),
        _h(2, "-0.4", entry_score=0.5),
        _h(3, "-0.1", entry_score=0.5),
    ]
    pick = coldest(picks, RULE, 0.9)
    assert pick is not None and pick.position_id == 2


def _book(cand: list[float], cold: list[float], warm: list[float]):
    instruments = {1: inst(1, "CAND"), 2: inst(2, "COLD"), 3: inst(3, "WARM")}
    positions = [(held(10, 2, opened=5), instruments[2]), (held(11, 3, opened=5), instruments[3])]
    return instruments, positions, {1: bars(cand), 2: bars(cold), 3: bars(warm)}


def test_a_full_book_swap_is_priced_against_the_coldest_holding() -> None:
    # Candidate flat at 100 to the decision, then runs to its 108 target.
    cand = [*FLAT[:21], 104, 108, 108, 108, 108]
    # COLD sits at 95 (-0.5R) at the decision and drifts to 90 by the horizon.
    cold = FLAT[:15] + [95] * 6 + [94, 93, 92, 91, 90]
    warm = FLAT[:15] + [110] * 11  # +1R: warmer, so not the one sold
    instruments, positions, series = _book(cand, cold, warm)
    rows, blocked = measure_rotations(
        [(signal(1, 1, DECIDE), instruments[1])],
        positions,
        series,
        DAILY,
        PARAMS,
        max_positions=2,
        horizon=5,
        cost_pct=Decimal("0.10"),
    )
    assert blocked == 1
    (row,) = rows
    assert row.status == "measured"
    assert row.sold is not None and row.sold.symbol == "COLD"
    assert row.sold.r_now == Decimal("-0.5")
    assert row.candidate_exit == "target"
    assert row.candidate_pct == Decimal("8.00")
    # 95 -> 90 is -5.263...%
    assert row.keep_pct is not None and round(row.keep_pct, 3) == Decimal("-5.263")
    assert row.edge_pct is not None and round(row.edge_pct, 3) == Decimal("13.163")


def test_a_holding_that_closed_inside_the_horizon_is_kept_at_its_exit() -> None:
    cand = FLAT[:21] + [100.5] * 5
    cold = FLAT[:15] + [95] * 11
    warm = FLAT[:15] + [110] * 11
    instruments, _, series = _book(cand, cold, warm)
    # COLD actually exited on bar 22 at 99: keeping it made +4.21% from 95.
    positions = [
        (held(10, 2, opened=5, closed=(22, "99")), instruments[2]),
        (held(11, 3, opened=5), instruments[3]),
    ]
    rows, _ = measure_rotations(
        [(signal(1, 1, DECIDE), instruments[1])], positions, series, DAILY, PARAMS, 2, 5
    )
    assert rows[0].keep_pct is not None and round(rows[0].keep_pct, 2) == Decimal("4.21")
    assert rows[0].candidate_exit == "horizon"


def test_only_full_book_signals_count_and_one_per_session() -> None:
    cand = FLAT[:21] + [101] * 5
    instruments, positions, series = _book(cand, FLAT[:15] + [95] * 11, FLAT[:15] + [110] * 11)
    signals = [
        (signal(1, 1, DECIDE, score=0.3), instruments[1]),
        (signal(2, 1, DECIDE, score=0.9), instruments[1]),
        (signal(3, 1, DECIDE, score=0.99, acted=True), instruments[1]),
    ]
    rows, blocked = measure_rotations(signals, positions, series, DAILY, PARAMS, 2, 5)
    assert blocked == 1 and [r.signal_id for r in rows] == [2]
    # Three slots and two held: the book was not full, nothing to measure.
    rows, blocked = measure_rotations(signals, positions, series, DAILY, PARAMS, 3, 5)
    assert (rows, blocked) == ([], 0)


def test_a_horizon_still_filling_in_is_pending_not_measured() -> None:
    instruments, positions, series = _book(FLAT[:23], FLAT[:15] + [95] * 8, FLAT[:15] + [110] * 8)
    rows, _ = measure_rotations(
        [(signal(1, 1, DECIDE), instruments[1])], positions, series, DAILY, PARAMS, 2, 5
    )
    assert rows[0].status == "pending" and rows[0].edge_pct is None
    overall, _, _ = summarize(rows)
    assert overall.n == 0


def test_no_eligible_holding_inside_grace() -> None:
    instruments = {1: inst(1, "CAND"), 2: inst(2, "NEW")}
    positions = [(held(10, 2, opened=DECIDE - 1), instruments[2])]
    rows, _ = measure_rotations(
        [(signal(1, 1, DECIDE), instruments[1])],
        positions,
        {1: bars(FLAT[:26]), 2: bars(FLAT[:26])},
        DAILY,
        PARAMS,
        1,
        5,
    )
    assert rows[0].status == "no_eligible"


def test_cli_reports_json_read_only(cli_env, tmp_path, monkeypatch) -> None:
    from tests.test_daily_report import _home
    from trd.cli.app import app

    home = _home(tmp_path, "swing", cli_env)
    monkeypatch.setenv("TRD_HOME", str(home))
    result = CliRunner().invoke(app, ["engine", "rotation", "--json"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["overall"]["label"] == "all"
    assert "caveats" in doc and doc["cost_pct"] == "0.1"


# ------------------------------------------------- the rule's shared pieces (SB-1941)


def test_rotation_rule_is_the_backtest_rule_from_the_params():
    """One definition for the backtest and the paper scan: the stricter SB-1938
    rule, read from the engine's params over the defaults."""
    params = {"target_r": 3.0, "rotate_max_r": 0.1, "rotate_margin": 0.2}
    rule = rotation_rule(params, rotation_settings(params))
    assert rule == RotationRule(
        target_r=Decimal("3.0"),
        max_r=Decimal("0.1"),
        margin=0.2,
        exempt_at_high=True,
        exempt_same_session=True,
    )
    # A stored config missing the rotate_* keys reads the defaults, not a guess.
    old = rotation_rule({}, rotation_settings({}))
    assert old.max_r == Decimal(str(DEFAULT_EXIT_PARAMS["rotate_max_r"]))
    assert old.margin == DEFAULT_EXIT_PARAMS["rotate_margin"]
    assert old.target_r == Decimal(str(DEFAULT_EXIT_PARAMS["target_r"]))


def test_rotation_settings_are_off_by_default():
    assert rotation_settings({}).on is False
    assert rotation_settings({"rotate_min_score": 0.5}).on is True


def test_with_pending_counts_a_sale_through_the_bridge_only():
    """A sale this pass settles T+1: it adds to buying power only through the
    bridge, which fronts at most what is pending."""
    cash = CashLedger(capital=Decimal(1000), settled=Decimal(100), unsettled=Decimal(0))
    after = cash.with_pending(Decimal(900), date(2026, 6, 2))
    assert after.unsettled == Decimal(900)
    assert after.pending == [(date(2026, 6, 2), Decimal(900))]
    assert after.buying_power == Decimal(100)  # no bridge: settled alone

    bridged = cash.model_copy(update={"bridge": Decimal(500)})
    assert bridged.with_pending(Decimal(900), date(2026, 6, 2)).buying_power == Decimal(600)
    # Merged into an existing settle date, and ordered.
    earlier = CashLedger(
        capital=Decimal(1000),
        settled=Decimal(0),
        unsettled=Decimal(50),
        pending=[(date(2026, 6, 2), Decimal(50))],
        bridge=Decimal(2000),
    )
    merged = earlier.with_pending(Decimal(100), date(2026, 6, 2)).with_pending(
        Decimal(10), date(2026, 6, 1)
    )
    assert merged.pending == [(date(2026, 6, 1), Decimal(10)), (date(2026, 6, 2), Decimal(150))]
    assert merged.buying_power == Decimal(160)


# ------------------------------------- the study on a book that rotates (SB-1941)


def test_the_study_skips_a_session_the_engine_really_rotated() -> None:
    """The paper scan sold COLD for CAND1 at 11:00 on DECIDE (rule 'rotate').
    CAND2 fired in the same pass, unacted on a full book — but that session
    already took its one swap, so it is not measured as a second one."""
    at11 = datetime.combine(day(DECIDE), time(11, 0))
    i = {1: inst(1, "CAND1"), 2: inst(2, "COLD"), 3: inst(3, "WARM"), 4: inst(4, "CAND2")}
    cold = held(10, 2, opened=5).model_copy(
        update={
            "status": PositionStatus.CLOSED,
            "closed_at": at11,
            "exit_price": Decimal("95"),
            "exit_rule": "rotate",
        }
    )
    warm = held(11, 3, opened=5)
    cand1 = held(12, 1, opened=DECIDE).model_copy(update={"opened_at": at11})
    signals = [
        (signal(1, 1, DECIDE, score=0.9, acted=True), i[1]),
        (signal(2, 4, DECIDE, score=0.8), i[4]),
    ]
    series = {
        1: bars(FLAT[:26]),
        2: bars(FLAT[:15] + [95] * 11),
        3: bars(FLAT[:15] + [99] * 11),
        4: bars([*FLAT[:21], 104, 108, 108, 108, 108]),
    }
    rows, blocked = measure_rotations(
        signals, [(cold, i[2]), (warm, i[3]), (cand1, i[1])], series, DAILY, PARAMS, 2, 5
    )
    assert rows == [] and blocked == 0


def test_the_study_never_pairs_a_holding_that_was_rotated_out() -> None:
    """COLD is the colder holding on DECIDE, but the engine rotated it out two
    sessions later: its 'keep' leg would be the rotation's own sale. WARM is
    paired instead."""
    i = {1: inst(1, "CAND"), 2: inst(2, "COLD"), 3: inst(3, "WARM")}
    cold = held(10, 2, opened=5, closed=(DECIDE + 2, "95")).model_copy(
        update={"exit_rule": "rotate"}
    )
    warm = held(11, 3, opened=5)
    series = {
        1: bars(FLAT[:26]),
        2: bars(FLAT[:15] + [95] * 11),
        3: bars(FLAT[:15] + [99] * 11),
    }
    rows, blocked = measure_rotations(
        [(signal(1, 1, DECIDE, score=0.8), i[1])],
        [(cold, i[2]), (warm, i[3])],
        series,
        DAILY,
        PARAMS,
        2,
        5,
    )
    assert blocked == 1
    (row,) = rows
    assert row.sold is not None and row.sold.symbol == "WARM"

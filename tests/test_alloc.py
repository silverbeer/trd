"""An IRA's allocation plan (SB-1383).

What is worth pinning: that a plan cannot claim money was invested that was not
(milestones are read from recorded buys), that a schedule which does not add up
to the capital is refused rather than silently short, that drift is measured on
the money in funds and not against cash waiting by design, that a missing price
is never a zero, and that the two proposal modes do what their docstrings say.
"""

import json
from datetime import date, datetime
from decimal import Decimal

import duckdb
import pytest
from typer.testing import CliRunner

from tests.conftest import FakeProvider
from trd.cli.app import app
from trd.errors import TrdError
from trd.models import AccountType, DailyBar, IncomeKind, InstrumentInfo, Side
from trd.models.alloc import (
    CASH,
    AllocTarget,
    CashFlowKind,
    CashYield,
    Milestone,
    MilestoneStatus,
)
from trd.repos import AccountRepo
from trd.services.alloc import (
    AllocService,
    CashService,
    add_months,
    milestone_dates,
    progress,
    resolve_cash_yield,
    validate_plan,
)
from trd.services.alloc_report import AllocReportService
from trd.services.backup import export_data, restore_data
from trd.services.portfolio import PortfolioService

runner = CliRunner()
D = Decimal
IRA = "TEST-ACCT-IRA"
START = date(2026, 10, 26)
TODAY = date(2026, 10, 27)
TARGETS = [
    AllocTarget(symbol="IVV", weight=D(45)),
    AllocTarget(symbol="IXUS", weight=D(20)),
    AllocTarget(symbol="QQQM", weight=D(25)),
    AllocTarget(symbol="SMH", weight=D(5)),
    AllocTarget(symbol=CASH, weight=D(5)),
]


@pytest.fixture
def ira(conn: duckdb.DuckDBPyConnection, provider: FakeProvider) -> AllocService:
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        provider.add_symbol(symbol, price=price, prev_close=price)
    AccountRepo(conn).create(IRA, AccountType.REAL)
    service = AllocService(conn, provider)
    service.create(
        IRA,
        "Retirement Growth Plan",
        D("100000"),
        TARGETS,
        account_kind="IRA",
        brokerage="Example Custodian",
    )
    return service


def buy(conn, provider, symbol: str, qty: str, price: str, on: date = START) -> None:
    PortfolioService(conn, provider).record_trade(
        account_name=IRA,
        symbol=symbol,
        side=Side.BUY,
        quantity=D(qty),
        price=D(price),
        executed_at=datetime.combine(on, datetime.min.time()).replace(hour=11),
    )


# ------------------------------------------------------------------ validation


def test_targets_must_sum_to_100_and_be_unique_and_positive() -> None:
    validate_plan(D(1000), TARGETS, D(5))
    with pytest.raises(TrdError, match="sum to 100, got 95"):
        validate_plan(D(1000), TARGETS[:-1], D(5))
    with pytest.raises(TrdError, match="twice"):
        validate_plan(D(1000), [*TARGETS[:-1], AllocTarget(symbol="IVV", weight=D(5))], D(5))
    with pytest.raises(TrdError, match="positive"):
        validate_plan(
            D(1000),
            [AllocTarget(symbol="IVV", weight=D(0)), AllocTarget(symbol="SMH", weight=D(100))],
            D(5),
        )


def test_a_schedule_that_does_not_reconcile_is_refused(ira: AllocService) -> None:
    """59,500 + 4 x 10,000 = 99,500: half a thousand short of the 100,000 capital."""
    with pytest.raises(TrdError, match=r"500\.00 unaccounted"):
        ira.schedule(IRA, START, D(59500), D(10000), 3, 4)
    plan = ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    assert [m.due_date for m in plan.milestones] == [
        date(2026, 10, 26),
        date(2027, 1, 26),
        date(2027, 4, 26),
        date(2027, 7, 26),
        date(2027, 10, 26),
    ]
    assert plan.scheduled == D("100000")
    with pytest.raises(TrdError, match="--replace"):
        ira.schedule(IRA, START, D(60000), D(10000), 3, 4)


def test_months_clamp_to_the_end_of_a_short_month() -> None:
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2026, 11, 30), 3) == date(2027, 2, 28)
    rows = milestone_dates(date(2026, 8, 31), D(100), D(10), 3, 2)
    assert [r[1] for r in rows] == [date(2026, 8, 31), date(2026, 11, 30), date(2027, 2, 28)]


# ------------------------------------------------------------------ progress


def ms(seq: int, due: date, amount: str, status=MilestoneStatus.PLANNED) -> Milestone:
    return Milestone(id=seq, seq=seq, due_date=due, amount=D(amount), status=status)


def test_milestones_are_filled_in_order_by_what_was_actually_bought() -> None:
    plan = [
        ms(0, date(2026, 10, 26), "60000"),
        ms(1, date(2027, 1, 26), "10000"),
        ms(2, date(2027, 4, 26), "10000"),
    ]
    states = lambda dep, today: [p.state for p in progress(plan, D(dep), today)]  # noqa: E731
    assert states("0", date(2026, 10, 1)) == ["planned", "planned", "planned"]
    assert states("0", date(2026, 11, 1)) == ["overdue", "planned", "planned"]
    assert states("40000", date(2026, 11, 1)) == ["partial", "planned", "planned"]
    # Whole-share fills land a few dollars short of a round tranche: still done.
    assert states("59982", date(2026, 11, 1)) == ["completed", "planned", "planned"]
    assert states("64000", date(2027, 2, 1)) == ["completed", "partial", "planned"]


def test_a_cancelled_milestone_takes_no_money_and_a_postponed_one_waits() -> None:
    plan = [
        ms(0, date(2026, 10, 26), "100"),
        ms(1, date(2027, 1, 26), "50", MilestoneStatus.CANCELLED),
        ms(2, date(2027, 6, 26), "50", MilestoneStatus.POSTPONED),
    ]
    rows = progress(plan, D("120"), date(2027, 3, 1))
    assert [r.state for r in rows] == ["completed", "cancelled", "partial"]
    assert rows[2].invested_toward == D(20)
    assert rows[2].cumulative_planned == D(150)


# ------------------------------------------------------------------ cash


def test_cash_is_deposits_less_buys_plus_sells_and_income(conn, provider, ira) -> None:
    cash = CashService(conn)
    cash.record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "100", "600")
    bal = cash.balance(IRA)
    assert bal.net_deposits == D("100000")
    assert bal.cash == D("40000")
    with pytest.raises(TrdError, match="positive"):
        cash.record(IRA, CashFlowKind.DEPOSIT, D("-5"), datetime(2026, 10, 24))


# ------------------------------------------------------------------ view


def test_drift_is_measured_on_the_money_in_funds_not_the_cash_waiting(conn, provider, ira) -> None:
    """After the initial tranche most of the account is cash by design. Against
    the whole account every fund would read 35 points underweight."""
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    # 45/20/25/5 of 57,000 (60,000 minus the CASH share), at the fake prices.
    buy(conn, provider, "IVV", "45", "600")  # 27,000
    buy(conn, provider, "IXUS", "149", "80")  # 11,920, one share short
    buy(conn, provider, "QQQM", "60", "250")  # 15,000
    buy(conn, provider, "SMH", "10", "300")  # 3,000
    view = ira.view(IRA, today=date(2026, 10, 27))
    rows = {r.symbol: r for r in view.rows}
    assert view.deployed == D("56920")
    assert view.cash.cash == D("43080")
    assert view.total_value == D("100000")
    assert view.gain == 0
    assert all(rows[s].action == "on target" for s in ("IVV", "IXUS", "QQQM", "SMH"))
    assert rows["IVV"].invested_target_pct is not None
    assert abs(rows["IVV"].invested_target_pct - D("47.368")) < D("0.001")  # 45/95
    # 95% of the initial 60,000 goes into funds (5% CASH stays cash): 57,000.
    # 56,920 bought is within tolerance of it: done, not "partial" for ever.
    assert view.progress[0].fund_target == D("57000.00")
    assert view.progress[0].state == "completed"
    assert view.remaining_to_deploy == D("100000") * D("0.95") - D("56920")


def test_a_missing_price_is_never_a_zero(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "10", "600")
    del provider.quotes["IVV"]
    view = ira.view(IRA)
    assert view.unpriced == ["IVV"]
    assert view.holdings_value is None and view.total_value is None and view.gain is None
    assert all(r.drift_pp is None for r in view.rows)


def test_a_holding_outside_the_plan_is_shown_not_hidden(conn, provider, ira) -> None:
    provider.add_symbol("TSLA", price="400")
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("1000"), datetime(2026, 10, 24))
    buy(conn, provider, "TSLA", "1", "400")
    view = ira.view(IRA)
    assert [r.symbol for r in view.other_holdings] == ["TSLA"]
    assert view.total_value == D("1000")


# ------------------------------------------------------------------ proposals


def test_target_mode_splits_by_weight_and_holds_back_the_cash_share(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    p = ira.proposal(IRA, amount=D("60001"), mode="target")
    legs = {leg.symbol: leg for leg in p.legs}
    assert p.held_as_cash == D("3000.05")
    assert sum(leg.amount for leg in p.legs) == D("57000.95")
    assert legs["IVV"].amount == D("27000.45")  # 57,000.95 x 45/95
    assert legs["IVV"].shares == D("45.000")  # 45.00075 rounded down: never more than it buys
    assert not any("more than" in n for n in p.notes)


def test_underweight_first_fills_the_gaps_and_skips_the_overweight(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "100", "600")  # 60,000: everything is in IVV
    p = ira.proposal(IRA, amount=D("20000"), mode="underweight")
    legs = {leg.symbol: leg.amount for leg in p.legs}
    assert legs["IVV"] == 0
    assert any("IVV" in n for n in p.notes)
    assert sum(legs.values()) == D("19000")  # 20,000 less the 5% CASH share
    # Shared in proportion to the gaps below (60,000 + 19,000) x renormalised weight.
    assert legs["IXUS"] > legs["SMH"] > 0


def test_underweight_first_spreads_the_remainder_once_every_gap_is_filled(
    conn, provider, ira
) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("1000000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "10", "600")  # a tiny sleeve
    p = ira.proposal(IRA, amount=D("95000"), mode="underweight")
    after = {leg.symbol: leg.weight_after for leg in p.legs}
    for leg in p.legs:
        assert leg.weight_after is not None and leg.target_pct is not None
        assert abs(leg.weight_after - leg.target_pct) < D("0.5"), after


def test_underweight_first_refuses_without_a_price_for_a_held_fund(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "5", "600")
    del provider.quotes["IVV"]
    with pytest.raises(TrdError, match="missing: IVV"):
        ira.proposal(IRA, amount=D("5000"), mode="underweight")
    target = ira.proposal(IRA, amount=D("5000"), mode="target")  # needs no values
    assert {leg.symbol: leg.shares for leg in target.legs}["IVV"] is None


def test_a_proposal_says_when_there_is_not_the_cash_for_it(conn, provider, ira) -> None:
    p = ira.proposal(IRA, amount=D("60000"), mode="target")  # nothing deposited yet
    assert any("Record the deposit first" in n for n in p.notes)


def test_an_edited_leg_is_kept_and_the_rest_re_split(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    p = ira.proposal(IRA, amount=D("10000"), mode="target", overrides={"SMH": D("1000")})
    legs = {leg.symbol: leg.amount for leg in p.legs}
    assert legs["SMH"] == D("1000")
    assert sum(legs.values()) == D("9500")
    with pytest.raises(TrdError, match="Not a fund"):
        ira.proposal(IRA, amount=D("10000"), overrides={"TSLA": D("1")})


def test_the_next_open_milestone_is_the_default_amount(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    buy(conn, provider, "IVV", "50", "600")  # 30,000 of the initial 60,000
    p = ira.proposal(IRA, mode="target")
    # 57,000 for funds less 30,000 bought = 27,000, grossed up by the 5% CASH.
    assert p.amount == D("28421.05")
    assert sum(leg.amount for leg in p.legs) == D("27000.00")


# ------------------------------------------------------------------ history


def test_changes_are_kept_in_the_history(conn, provider, ira) -> None:
    ira.edit(IRA, targets=[*TARGETS[:3], AllocTarget(symbol="SMH", weight=D(10))])
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    ira.postpone(IRA, 1, date(2027, 2, 15), note="waiting for earnings season")
    text = " | ".join(e.what for e in ira.history(IRA))
    assert "CASH=5 → IVV=45 IQQ" not in text  # sanity: readable, not a repr
    assert "SMH=10" in text and "milestone 1: 2027-01-26 → 2027-02-15" in text
    assert "waiting for earnings season" in text


# ------------------------------------------------------------------ backup


def test_deposits_and_the_plan_survive_backup_and_restore(conn, provider, ira, tmp_path) -> None:
    CashService(conn).record(
        IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24), "rollover"
    )
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    ira.cancel(IRA, 4)
    data = json.loads(json.dumps(export_data(conn)))
    assert data["version"] == 15

    from trd.db.connection import connect

    fresh = connect(tmp_path / "restored.duckdb")
    stats = restore_data(fresh, data)
    assert (stats.cash_flows, stats.alloc_plans) == (1, 1)
    restored = AllocService(fresh, provider).get(IRA)
    assert restored.capital == D("100000")
    assert [t.symbol for t in restored.targets] == ["IVV", "QQQM", "IXUS", CASH, "SMH"]
    assert restored.milestones[4].status == MilestoneStatus.CANCELLED
    assert CashService(fresh).balance(IRA).deposits == D("100000")


# ------------------------------------------------------------------ CLI


def test_cli_end_to_end(cli_env: FakeProvider) -> None:
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        cli_env.add_symbol(symbol, price=price, prev_close=price)
    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["account", "add", IRA]).exit_code == 0
    result = runner.invoke(
        app,
        [
            "cash",
            "deposit",
            "100000",
            "-a",
            IRA,
            "-d",
            "2026-10-24",
            "--note",
            "401(k) rollover",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "alloc",
            "set",
            "-a",
            IRA,
            "--capital",
            "100000",
            "--name",
            "Growth Plan",
            "--kind",
            "IRA",
            "--brokerage",
            "Example Custodian",
            "-t",
            "IVV=45",
            "-t",
            "IXUS=20",
            "-t",
            "QQQM=25",
            "-t",
            "SMH=5",
            "-t",
            "CASH=5",
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(
        app,
        [
            "alloc",
            "schedule",
            "--start",
            "2026-10-26",
            "--initial",
            "60000",
            "--amount",
            "10000",
            "--count",
            "4",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "2027-10-26" in result.output
    result = runner.invoke(app, ["alloc", "propose", "--mode", "target", "--json"])
    assert result.exit_code == 0, result.output
    proposal = json.loads(result.output)
    assert D(proposal["amount"]) == D("60000")
    result = runner.invoke(app, ["alloc", "show", "--json"])
    assert result.exit_code == 0, result.output
    view = json.loads(result.output)
    assert D(view["cash"]["cash"]) == D("100000")
    assert D(view["total_value"]) == D("100000")
    bad = runner.invoke(app, ["alloc", "edit", "-t", "IVV=50"])
    assert bad.exit_code == 1 and "sum to 100" in bad.output


# ------------------------------------------------------------------ report


def bars(*closes: tuple[date, str]) -> list[DailyBar]:
    return [
        DailyBar(date=on, open=D(c), high=D(c), low=D(c), close=D(c), adj_close=D(c))
        for on, c in closes
    ]


def report_text(ira: AllocService, today: date) -> str:
    from trd.notify.messages import alloc_report_message

    return alloc_report_message(AllocReportService(ira).report(IRA, today=today))


def small_account(conn, provider, ira, ivv_price: str = "606") -> None:
    """$10,000 deposited, $6,000 of it in IVV at 600, the rest cash."""
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    provider.add_symbol("IVV", price=ivv_price, prev_close="600")
    provider.add_bars("IVV", bars((START, "600"), (date(2026, 10, 27), ivv_price)))
    buy(conn, provider, "IVV", "10", "600")


def test_the_report_leads_with_the_day_and_names_its_returns(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    provider.add_symbol("IVV", price="606", prev_close="600")
    provider.add_bars("IVV", bars((START, "600"), (date(2026, 10, 27), "606")))
    buy(conn, provider, "IVV", "40", "600")
    text = report_text(ira, date(2026, 10, 27))
    lines = text.splitlines()
    assert lines[0] == "📈 <b>Retirement Growth Plan</b> · Tue Oct 27"
    assert lines[2] == "⚪ <b>FLAT DAY  +$240.00 (+0.24%)</b>"
    assert (
        "💰 Worth <b>$100,240.00</b> — up $240.00 (+0.24%) since funding on "
        "$100,000 deposited (simple)"
    ) in lines
    assert "🟢 <b>IVV</b> +1.00% · today +1.00% · $24,240 (100%)" in lines
    assert "⚠️ Off target (±5 pts): IVV +52.6 (overweight)" in text
    assert "🗓 Initial purchase: $60,000 <b>OVERDUE</b> by 1 day(s)" in text
    assert "   $24,000 of $57,000 bought so far" in text
    assert "trd alloc propose" in text
    assert "simple = gain ÷ money put in" in lines[-1]


@pytest.mark.parametrize(
    ("price", "head"),
    [
        ("615", "🚀 <b>GREAT DAY  +$150.00 (+1.50%)</b> 🚀"),
        ("603", "🟢 <b>GOOD DAY  +$30.00 (+0.30%)</b>"),
        ("600.1", "⚪ <b>FLAT DAY  +$1.00 (+0.01%)</b>"),
        ("597.6", "⚪ <b>FLAT DAY  -$24.00 (-0.24%)</b>"),
        ("597", "🔴 <b>DOWN DAY  -$30.00 (-0.30%)</b>"),
        ("585", "🩸 <b>BAD DAY  -$150.00 (-1.50%)</b>"),
    ],
)
def test_the_verdict_is_the_day_as_a_share_of_the_prior_close(
    conn, provider, ira, price, head
) -> None:
    small_account(conn, provider, ira, ivv_price=price)  # prior-day worth is exactly $10,000
    assert report_text(ira, date(2026, 10, 27)).splitlines()[2] == head


@pytest.mark.parametrize(
    ("spy", "today", "verdict"),
    [
        ("100.2", "+0.20%", "✅ 0.30 pts better than the S&amp;P"),
        ("100.45", "+0.45%", "\N{HEAVY MINUS SIGN} in line with the S&amp;P"),
        ("101", "+1.00%", "⚠️ 0.50 pts worse than the S&amp;P"),
    ],
)
def test_the_funds_are_put_beside_the_s_and_p_today(
    conn, provider, ira, spy, today, verdict
) -> None:
    small_account(conn, provider, ira, ivv_price="603")  # the funds: +0.50% today
    provider.add_symbol("SPY", price=spy, prev_close="100")
    provider.add_bars("SPY", bars((START, "100"), (date(2026, 10, 27), spy)))
    lines = report_text(ira, date(2026, 10, 27)).splitlines()
    head = lines.index("📏 <b>How you compare</b>")
    assert lines[head + 1 : head + 3] == [
        f"Today: your funds +0.50% vs S&amp;P 500 {today}",
        verdict,
    ]
    # Said once: the verdict at the top no longer repeats the comparison.
    assert lines[3] == ""
    assert not any("Your funds beat" in line or "trailed" in line for line in lines)


def test_how_you_compare_since_the_first_deposit_and_other_markets(conn, provider, ira) -> None:
    small_account(conn, provider, ira, ivv_price="603")  # 6,000 → 6,030
    for symbol, now in [("SPY", "100.5"), ("QQQ", "99"), ("VT", "100")]:
        provider.add_symbol(symbol, price=now, prev_close="100")
        provider.add_bars(symbol, bars((START, "100"), (date(2026, 10, 27), now)))
    lines = report_text(ira, date(2026, 10, 27)).splitlines()
    head = lines.index("📏 <b>How you compare</b>")
    assert lines[head + 1 : head + 9] == [
        "Today: your funds +0.50% vs S&amp;P 500 +0.50%",
        "\N{HEAVY MINUS SIGN} in line with the S&amp;P",
        "",
        "Since you started (Oct 24): your funds +0.50% vs S&amp;P 500 +0.50%",
        "\N{HEAVY MINUS SIGN} level with the same money in the S&amp;P",
        "",
        "Other markets today: Nasdaq -1.00% · World +0.00% · Stocks+bonds —",
        "<i>40% is cash by plan — the whole account lags in up markets and cushions in "
        "down ones.</i>",
    ]
    text = "\n".join(lines)
    assert "Whole account" not in text and "Target mix" not in text
    assert "pts = percentage points" in text  # the drift line still uses pts


def test_ahead_and_behind_the_same_money_in_the_s_and_p(conn, provider, ira) -> None:
    small_account(conn, provider, ira, ivv_price="606")  # 6,000 → 6,060
    provider.add_symbol("SPY", price="102", prev_close="100")
    provider.add_bars("SPY", bars((START, "100"), (date(2026, 10, 27), "102")))  # → 6,120
    assert "⚠️ $60 behind the same money in the S&amp;P" in report_text(ira, date(2026, 10, 27))
    provider.add_symbol("SPY", price="100.5", prev_close="100")
    provider.add_bars("SPY", bars((START, "100"), (date(2026, 10, 27), "100.5")))  # → 6,030
    assert "✅ $30 ahead of the same money in the S&amp;P" in report_text(ira, date(2026, 10, 27))


def test_a_benchmark_buys_the_same_dollars_on_the_same_days(conn, provider, ira) -> None:
    from trd.notify.messages import alloc_report_message, strip_html

    small_account(conn, provider, ira)
    provider.add_symbol("SPY", price="510", prev_close="500")
    # The deposit lands on a Saturday: it buys at the next close, Monday's.
    provider.add_bars("SPY", bars((START, "500"), (date(2026, 10, 27), "510")))
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    spy = next(b for b in report.benchmarks if b.symbol == "SPY")
    assert spy.deposits is not None
    assert (spy.deposits.base, spy.deposits.value) == (D(10000), D(10200))  # 20 sh x 510
    assert (spy.invested.base, spy.invested.value) == (D(6000), D(6120))  # 12 sh x 510
    assert spy.invested.return_pct == 2 and spy.invested.today_pct == 2
    assert report.view.benchmark_value == D(10200)
    text = strip_html(alloc_report_message(report))
    assert "your funds +1.00% vs S&P 500 +2.00%" in text
    assert "⚠️ $60 behind the same money in the S&P" in text  # 6,060 vs 6,120
    assert "copy" not in text and "<pre>" not in alloc_report_message(report)
    assert "40% is cash by plan" in text


def test_stored_bars_price_a_benchmark_without_the_provider(conn, provider, ira) -> None:
    from trd.models import InstrumentType
    from trd.repos import InstrumentRepo, PriceRepo

    small_account(conn, provider, ira)
    provider.add_symbol("SPY", price="510", prev_close="500")  # a quote, and no bars at all
    spy = InstrumentRepo(conn).insert(
        InstrumentInfo(symbol="SPY", name="SPY", type=InstrumentType.ETF)
    )
    PriceRepo(conn).upsert_daily(spy.id, bars((START, "500"), (date(2026, 10, 27), "510")))
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert report.benchmarks[0].invested.value == D(6120)


def test_the_target_mix_buys_the_plan_s_own_weights(conn, provider, ira) -> None:
    small_account(conn, provider, ira)
    # Invested targets renormalised without CASH: 45/95, 20/95, 25/95, 5/95.
    for symbol, then, now in [("IVV", "600", "606"), ("IXUS", "80", "80"), ("QQQM", "250", "250")]:
        provider.add_symbol(symbol, price=now, prev_close=then)
        provider.add_bars(symbol, bars((START, then)))
    provider.add_symbol("SMH", price="300", prev_close="300")
    provider.add_bars("SMH", bars((START, "300")))
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    mix = next(b for b in report.benchmarks if b.key == "target_mix")
    assert mix.deposits is None
    # 6,000 x 45/95 in IVV gained 1%; the other legs flat.
    assert mix.invested.value is not None
    assert abs(mix.invested.value - (D(6000) + D(6000) * 45 / 95 / 100)) < D("0.0001")


def test_invested_money_is_scored_apart_from_the_cash(conn, provider, ira) -> None:
    small_account(conn, provider, ira)
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert (report.invested.base, report.invested.value) == (D(6000), D(6060))
    assert report.invested.return_pct == 1
    assert (report.account.base, report.account.value) == (D(10000), D(10060))
    assert report.account.return_pct == D("0.6")


def test_the_leaderboard_is_best_since_bought_first(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    provider.add_symbol("IVV", price="606", prev_close="606")
    provider.add_symbol("QQQM", price="240", prev_close="250")
    provider.add_symbol("SMH", price="330", prev_close="300")
    for symbol, then, now in [("IVV", "606", "606"), ("QQQM", "250", "240"), ("SMH", "300", "330")]:
        provider.add_bars(symbol, bars((START, then), (date(2026, 10, 27), now)))
    buy(conn, provider, "IVV", "1", "600")
    buy(conn, provider, "QQQM", "1", "250")
    buy(conn, provider, "SMH", "1", "300")
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert [f.symbol for f in report.funds] == ["SMH", "IVV", "QQQM"]
    text = report_text(ira, date(2026, 10, 27))
    order = [
        line.split("<b>")[1].split("</b>")[0] for line in text.splitlines() if " · today " in line
    ]
    assert order == ["SMH", "IVV", "QQQM"]
    assert "🏆 SMH +10.00% today   😬 QQQM -4.00%" in text


def test_a_benchmark_without_a_price_is_a_dash_not_a_zero(conn, provider, ira) -> None:
    from trd.notify.messages import strip_html

    small_account(conn, provider, ira)  # no SPY, QQQ, VT or AOR anywhere
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert all(b.invested.value is None for b in report.benchmarks)
    text = strip_html(report_text(ira, date(2026, 10, 27)))
    # No half-numbers: every comparison line needs both sides, so none prints.
    assert "How you compare" not in text and "vs S&P" not in text
    assert "ahead of" not in text and "behind" not in text and "Other markets" not in text


def test_the_report_escapes_what_it_did_not_write(conn, provider, ira) -> None:
    from trd.notify.messages import strip_html

    small_account(conn, provider, ira)
    provider.add_symbol("SPY", price="100", prev_close="100")
    provider.add_bars("SPY", bars((START, "100"), (date(2026, 10, 27), "100")))
    ira.edit(IRA, name="Growth & <Moonshot>")
    ira.edit(IRA, cash_yield=CashYield(fund="S&<P>", yield_pct=D("3.51"), as_of=TODAY))
    text = report_text(ira, date(2026, 10, 27))
    assert text.startswith("📈 <b>Growth &amp; &lt;Moonshot&gt;</b>")
    assert "S&amp;P 500" in text and "S&P 500" not in text
    # The stored fund is never printed (SB-1421), escaped or otherwise.
    assert "working in a money market fund" in text
    assert "S&amp;&lt;P&gt;" not in text and "<P>" not in text
    assert strip_html(text).startswith("📈 Growth & <Moonshot> · Tue Oct 27")


def test_week_and_month_appear_only_once_the_account_is_that_old() -> None:
    from trd.services.alloc_report import period_starts

    today = date(2026, 10, 27)
    assert period_starts(None, today) == {}
    assert period_starts(date(2026, 10, 24), today) == {}
    assert period_starts(date(2026, 10, 20), today) == {"1W": date(2026, 10, 20)}
    assert period_starts(date(2026, 9, 27), today) == {
        "1W": date(2026, 10, 20),
        "1M": date(2026, 9, 27),
    }


def test_a_young_account_reports_no_week(conn, provider, ira) -> None:
    small_account(conn, provider, ira)
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert report.funded_on == date(2026, 10, 24)
    assert report.periods == [] and report.account.periods == {}


def test_a_week_old_account_scores_the_week(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 1))
    provider.add_symbol("IVV", price="606", prev_close="606")
    provider.add_bars("IVV", bars((date(2026, 10, 1), "590"), (date(2026, 10, 20), "600")))
    provider.add_symbol("SPY", price="510", prev_close="510")
    provider.add_bars("SPY", bars((date(2026, 10, 1), "490"), (date(2026, 10, 20), "500")))
    buy(conn, provider, "IVV", "10", "590", on=date(2026, 10, 1))
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert report.periods == ["1W"]
    assert report.invested.periods["1W"] == 1  # 6,000 at the 10/20 close → 6,060
    # 5,900 bought, 4,100 cash: 10,100 at the 10/20 close → 10,160
    assert report.account.periods["1W"] == D(60) / D(10100) * 100
    spy_week = report.benchmarks[0].invested.periods["1W"]
    assert spy_week is not None and round(spy_week, 9) == 2  # SPY 500 → 510


def test_today_is_measured_from_the_previous_session_close_not_the_quote(
    conn, provider, ira
) -> None:
    """yfinance's prev_close is not always the previous session's close: AOR's
    read 69.00 on 2026-10-23 against a real 68.36, and the report showed -1.25%
    for a -0.32% day. The stored bar wins, for the funds and the benchmarks alike."""
    from trd.models import InstrumentType
    from trd.repos import InstrumentRepo, PriceRepo

    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    provider.add_symbol("IVV", price="606", prev_close="610")  # the quote says -0.66%
    provider.add_symbol("SPY", price="510", prev_close="520")  # the quote says -1.92%
    buy(conn, provider, "IVV", "10", "600")
    repo, prices = InstrumentRepo(conn), PriceRepo(conn)
    spy = repo.insert(InstrumentInfo(symbol="SPY", name="SPY", type=InstrumentType.ETF))
    ivv = repo.get_by_symbol("IVV")
    assert ivv is not None
    tue = date(2026, 10, 27)
    prices.upsert_daily(ivv.id, bars((START, "600"), (tue, "606")))
    prices.upsert_daily(spy.id, bars((START, "500"), (tue, "510")))
    report = AllocReportService(ira).report(IRA, today=tue)
    assert report.view.day_change == D(60)  # 10 x (606 - 600), not 10 x (606 - 610)
    assert report.funds[0].today_pct == 1
    assert report.invested.today_pct == 1
    assert report.benchmarks[0].invested.today_pct == 2


def test_an_unknown_previous_close_is_unknown_not_the_quote_s(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    provider.add_symbol("IVV", price="606", prev_close="600")  # a quote, and no bars
    buy(conn, provider, "IVV", "10", "600")
    report = AllocReportService(ira).report(IRA, today=date(2026, 10, 27))
    assert report.view.day_change is None and report.account.today_pct is None
    assert report.funds[0].today_pct is None
    text = report_text(ira, date(2026, 10, 27))
    assert "Can't score today" in text and "· today — ·" in text


def test_a_weekend_report_reads_friday_against_thursday() -> None:
    from trd.services.alloc_report import Closes

    series = Closes({date(2026, 10, 22): D("68.36"), date(2026, 10, 23): D("68.14")})
    assert series.previous_session_close(date(2026, 10, 24)) == D("68.36")  # Saturday
    assert series.previous_session_close(date(2026, 10, 23)) == D("68.36")
    # Bars that stop a week back are stale: no "previous session" from them.
    assert series.previous_session_close(date(2026, 11, 2)) is None


def test_the_report_will_not_print_a_value_built_on_a_missing_price(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("10000"), datetime(2026, 10, 24))
    buy(conn, provider, "IVV", "1", "600")
    del provider.quotes["IVV"]
    text = report_text(ira, date(2026, 10, 27))
    assert "⚠️ no price for IVV — worth unknown" in text
    assert "💰 Worth unknown" in text
    assert "since funding" not in text and "How you compare" not in text


def test_the_report_reads_without_writing(cli_env: FakeProvider, monkeypatch) -> None:
    """Unattended on a database that syncs through iCloud: a read-only connection,
    no quote snapshots stored, and the message to the private chat."""
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        cli_env.add_symbol(symbol, price=price, prev_close=price)
    for args in (
        ["init"],
        ["account", "add", IRA],
        ["cash", "deposit", "1000", "-a", IRA, "-d", "2026-10-24"],
        ["alloc", "set", "-a", IRA, "--capital", "1000", "-t", "IVV=95", "-t", "CASH=5"],
        ["buy", "IVV", "1", "--price", "600", "--account", IRA, "--date", "2026-10-26"],
    ):
        assert runner.invoke(app, args).exit_code == 0, args

    import trd.cli.app as cli
    from trd.config import get_settings
    from trd.db.connection import connect

    def snapshots() -> int:
        c = connect(get_settings().db_path)
        try:
            row = c.execute("SELECT count(*) FROM quote_snapshot").fetchone()
            return int(row[0]) if row else 0
        finally:
            c.close()

    before = snapshots()
    sent: list[str] = []

    class Fake:
        def send(self, text: str, html: bool = False) -> None:
            assert html  # the message is Telegram HTML
            sent.append(text)

    monkeypatch.setattr(cli, "alert_notifier_from_env", lambda **_: Fake())
    result = runner.invoke(app, ["alloc", "report", "--notify", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["sent"] is True and sent == [payload["message"]]
    assert {"view", "report"} <= payload.keys() and "benchmarks" in payload["report"]
    assert snapshots() == before

    monkeypatch.setattr(cli, "alert_notifier_from_env", lambda **_: None)
    refused = runner.invoke(app, ["alloc", "report", "--notify"])
    assert refused.exit_code == 1
    plain = runner.invoke(app, ["alloc", "report"])
    assert plain.exit_code == 0 and "<b>" not in plain.output
    assert "Since you started" in plain.output and "Cash" in plain.output


# ------------------------------------------------------------------ paced (SB-1388)

MOONSHOT = [
    AllocTarget(symbol="IVV", weight=D(43)),
    AllocTarget(symbol="IXUS", weight=D(20)),
    AllocTarget(symbol="QQQM", weight=D(24)),
    AllocTarget(symbol="SMH", weight=D(5)),
    AllocTarget(symbol="SPCX", weight=D(3), pace_months=24, pace_start=START),
    AllocTarget(symbol=CASH, weight=D(5)),
]


@pytest.fixture
def moonshot(conn, provider, ira) -> AllocService:
    provider.add_symbol("SPCX", price="150", prev_close="150")
    ira.edit(IRA, targets=MOONSHOT)
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("100000"), datetime(2026, 10, 24))
    ira.schedule(IRA, START, D(60000), D(10000), 3, 4)
    return ira


def test_instalments_sum_to_the_earmark_exactly() -> None:
    from trd.services.alloc import instalments

    rows = instalments(D("3000.10"), 24, START)
    assert rows[0] == (START, D("125.00")) and rows[1][0] == date(2026, 11, 26)
    assert rows[-1] == (date(2028, 9, 26), D("125.10"))
    assert sum(a for _, a in rows) == D("3000.10")


def test_cash_cannot_be_paced() -> None:
    bad = [*TARGETS[:4], AllocTarget(symbol=CASH, weight=D(5), pace_months=12, pace_start=START)]
    with pytest.raises(TrdError, match="CASH cannot be paced"):
        validate_plan(D(1000), bad, D(5))


def test_a_paced_target_is_earmarked_cash_not_double_counted(conn, provider, moonshot) -> None:
    view = moonshot.view(IRA, today=START)
    (row,) = view.paced
    assert (row.earmark, row.instalment, row.instalments_due) == (D("3000.00"), D("125.00"), 1)
    assert (row.behind, row.reserved, row.next_date) == (
        D("125.00"),
        D("3000.00"),
        date(2026, 11, 26),
    )
    assert view.reserved_cash == D("3000.00")
    assert view.total_value == D("100000")  # reserved is part of cash, not added to it
    assert view.plan.fund_fraction == D("0.92")


def test_paced_buys_count_toward_the_earmark_not_the_milestones(conn, provider, moonshot) -> None:
    buy(conn, provider, "SPCX", "0.8", "150")  # 120 of the first 125.00 instalment
    buy(conn, provider, "IVV", "50", "600")
    view = moonshot.view(IRA, today=START)
    (row,) = view.paced
    assert (row.invested, row.behind, row.reserved) == (D(120), D("5.00"), D("2880.00"))
    assert view.deployed == D(30000)  # SPCX is not tranche money
    initial = view.progress[0]
    assert (initial.fund_target, initial.invested_toward) == (D("55200.00"), D(30000))
    ivv = next(r for r in view.rows if r.symbol == "IVV")
    spcx = next(r for r in view.rows if r.symbol == "SPCX")
    assert ivv.invested_pct == 100  # the drift sleeve leaves the moonshot out
    assert spcx.invested_target_pct is None and spcx.drift_pp is None


def test_a_proposal_holds_the_paced_share_back_and_lists_what_is_due(
    conn, provider, moonshot
) -> None:
    p = moonshot.proposal(IRA, mode="target", today=START)
    assert p.amount == D("60000.00")
    assert (p.held_as_cash, p.held_for_paced) == (D("3000.00"), D("1800.00"))
    assert sum(leg.amount for leg in p.legs) == D("55200.00")
    assert "SPCX" not in {leg.symbol for leg in p.legs}
    (due,) = p.paced_due
    assert (due.symbol, due.amount, due.shares) == ("SPCX", D("125.00"), D("0.833"))


def test_the_report_shows_the_moonshot_and_reserved_cash(conn, provider, moonshot) -> None:
    from trd.notify.messages import alloc_report_message

    buy(conn, provider, "SPCX", "0.8", "150")
    provider.add_bars("SPCX", bars((date(2026, 10, 23), "150"), (START, "150")))
    text = alloc_report_message(AllocReportService(moonshot).report(IRA, today=START))
    assert " · $2,880 set aside for SPCX" in text
    assert "🚀 <b>SPCX</b> +0.00% · today +0.00% · $120 (100%)" in text
    assert "🚀 SPCX: 0 of 24 buys done · buy $5.00 now" in text


def test_a_few_cents_short_of_an_instalment_is_on_schedule(conn, provider, moonshot) -> None:
    from trd.notify.messages import alloc_report_message

    buy(conn, provider, "SPCX", "0.8333", "150")  # 124.995 of a 125.00 instalment
    report = AllocReportService(moonshot).report(IRA, today=START)
    assert report.view.paced[0].behind == 0
    text = alloc_report_message(report)
    assert "🚀 SPCX: 1 of 24 buys done · next $125.00 on Nov 26" in text


def test_pace_survives_backup_and_restore(conn, provider, moonshot, tmp_path) -> None:
    from trd.db.connection import connect

    data = json.loads(json.dumps(export_data(conn)))
    fresh = connect(tmp_path / "restored.duckdb")
    restore_data(fresh, data)
    spcx = next(t for t in AllocService(fresh, provider).get(IRA).targets if t.symbol == "SPCX")
    assert (spcx.pace_months, spcx.pace_start) == (24, START)


def test_cli_pace_re_paces_existing_targets(cli_env: FakeProvider) -> None:
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        cli_env.add_symbol(symbol, price=price, prev_close=price)
    cli_env.add_symbol("SPCX", price="150", prev_close="150")
    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["account", "add", IRA]).exit_code == 0
    targets = [x for t in MOONSHOT for x in ("-t", f"{t.symbol}={t.weight}")]
    r = runner.invoke(app, ["alloc", "set", "-a", IRA, "--capital", "100000", *targets])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["alloc", "edit", "--pace", "SPCX=24", "--pace-start", "2026-10-26"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["alloc", "history"])
    assert "SPCX=3 (over 24 months from 2026-10-26)" in r.output
    r = runner.invoke(app, ["alloc", "edit", "--pace", "IVV=x"])
    assert r.exit_code != 0


# ------------------------------------------------ pace the remainder (SB-2166)

SPLIT = [
    *MOONSHOT[:4],
    AllocTarget(symbol="SPCX", weight=D("1.5"), pace_months=24, pace_start=START),
    AllocTarget(symbol="ANT", weight=D("1.5"), pace_months=22, pace_start=date(2026, 12, 26)),
    MOONSHOT[5],
]


@pytest.fixture
def split(conn, provider, moonshot) -> AllocService:
    """Two SPCX instalments bought at the old 3% size, then the weight split."""
    provider.add_symbol("ANT", price="120", prev_close="120")
    buy(conn, provider, "SPCX", "1", "125")
    buy(conn, provider, "SPCX", "1", "125")
    moonshot.edit(IRA, targets=SPLIT)
    return moonshot


def test_a_re_weighted_target_without_an_offset_reads_as_months_ahead(conn, provider, split):
    """The SB-1388 rule, kept for a plain --pace: the bug this ticket answers."""
    spcx = next(p for p in split.view(IRA, today=date(2026, 12, 26)).paced if p.symbol == "SPCX")
    assert (spcx.instalment, spcx.due_to_date, spcx.invested) == (D("62.50"), D("187.50"), D(250))
    assert spcx.behind == 0


def test_pace_remaining_spreads_only_what_is_left(conn, provider, split) -> None:
    plan = split.edit(IRA, pace_remaining=["SPCX"])
    spcx = next(t for t in plan.targets if t.symbol == "SPCX")
    assert spcx.pace_offset == D("250.00")
    rows = {p.symbol: p for p in split.view(IRA, today=START).paced}
    # (1,500 - 250) / 24, the first due on START: offset + one instalment
    assert (rows["SPCX"].offset, rows["SPCX"].instalment) == (D("250.00"), D("52.08"))
    assert (rows["SPCX"].due_to_date, rows["SPCX"].behind) == (D("302.08"), D("52.08"))
    assert rows["SPCX"].reserved == D("1250.00")
    assert rows["ANT"].offset == 0 and rows["ANT"].instalment == D("68.18")


def test_a_later_buy_never_moves_the_offset(conn, provider, split) -> None:
    split.edit(IRA, pace_remaining=["SPCX"])
    buy(conn, provider, "SPCX", "1", "52.08")
    spcx = next(p for p in split.view(IRA, today=START).paced if p.symbol == "SPCX")
    assert (spcx.offset, spcx.behind) == (D("250.00"), 0)


def test_the_proposal_lists_both_paced_buys(conn, provider, split) -> None:
    split.edit(IRA, pace_remaining=["SPCX"])
    p = split.proposal(IRA, mode="target", today=date(2026, 12, 26))
    due = {leg.symbol: leg.amount for leg in p.paced_due}
    assert due == {"SPCX": D("156.24"), "ANT": D("68.18")}


def test_the_report_counts_buys_from_the_re_pace(conn, provider, split) -> None:
    from trd.notify.messages import alloc_report_message

    split.edit(IRA, pace_remaining=["SPCX"])
    text = alloc_report_message(AllocReportService(split).report(IRA, today=START))
    assert "🚀 SPCX: 0 of 24 buys done · buy $52.08 now" in text


def test_pace_remaining_is_refused_past_the_earmark_and_on_an_unpaced_target(
    conn, provider, split
) -> None:
    with pytest.raises(TrdError, match="not paced"):
        split.edit(IRA, pace_remaining=["IVV"])
    with pytest.raises(TrdError, match="not a target"):
        split.edit(IRA, pace_remaining=["NVDA"])
    buy(conn, provider, "SPCX", "10", "150")
    with pytest.raises(TrdError, match="nothing left to pace"):
        split.edit(IRA, pace_remaining=["SPCX"])


def test_a_plain_re_pace_clears_the_offset_and_it_survives_backup(
    conn, provider, split, tmp_path
) -> None:
    from trd.db.connection import connect

    split.edit(IRA, pace_remaining=["SPCX"])
    data = json.loads(json.dumps(export_data(conn)))
    fresh = connect(tmp_path / "restored.duckdb")
    restore_data(fresh, data)
    restored = next(t for t in AllocService(fresh, provider).get(IRA).targets if t.symbol == "SPCX")
    assert restored.pace_offset == D("250.00")
    split.edit(IRA, pace_remaining=None, targets=SPLIT)  # SPLIT carries no offset
    spcx = next(t for t in split.get(IRA).targets if t.symbol == "SPCX")
    assert spcx.pace_offset is None


def test_cli_pace_remaining(cli_env: FakeProvider) -> None:
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        cli_env.add_symbol(symbol, price=price, prev_close=price)
    cli_env.add_symbol("SPCX", price="125", prev_close="125")
    assert runner.invoke(app, ["init"]).exit_code == 0
    assert runner.invoke(app, ["account", "add", IRA]).exit_code == 0
    targets = [x for t in MOONSHOT for x in ("-t", f"{t.symbol}={t.weight}")]
    r = runner.invoke(app, ["alloc", "set", "-a", IRA, "--capital", "100000", *targets])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["buy", "SPCX", "2", "--price", "125", "--account", IRA])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["alloc", "edit", "--pace-remaining"])
    assert r.exit_code != 0 and "goes with --pace" in r.output
    r = runner.invoke(
        app,
        ["alloc", "edit", "--pace", "SPCX=24", "--pace-start", "2026-10-26", "--pace-remaining"],
    )
    assert r.exit_code == 0, r.output
    assert "SPCX: 250.00 already bought" in r.output.replace("$", "")
    r = runner.invoke(app, ["alloc", "history"])
    assert "250.00 already bought" in " ".join(r.output.split())
    r = runner.invoke(app, ["alloc", "edit", "--pace", "SPCX=24", "--pace-start", "2026-10-26"])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["alloc", "show", "--json"])
    spcx = next(t for t in json.loads(r.output)["plan"]["targets"] if t["symbol"] == "SPCX")
    assert spcx["pace_offset"] is None


# ------------------------------------------------------------ cash yield (SB-1417)

CORXX = CashYield(fund="CORXX", yield_pct=D("3.51"), as_of=date(2026, 10, 21))


def test_the_cash_yield_round_trips_and_clears(conn, provider, ira) -> None:
    assert ira.get(IRA).cash_yield is None
    assert ira.edit(IRA, cash_yield=CORXX).cash_yield == CORXX
    newer = CORXX.model_copy(update={"yield_pct": D("3.4"), "as_of": TODAY})
    assert ira.edit(IRA, cash_yield=newer).cash_yield == newer
    assert ira.edit(IRA, clear_cash_yield=True).cash_yield is None
    history = " | ".join(e.what for e in ira.history(IRA))
    assert "cash yield none → CORXX at 3.51% (as of 2026-10-21)" in history
    assert "→ none" in history


@pytest.mark.parametrize(
    ("fund", "pct", "error"),
    [("CORXX", "-0.1", "0-20"), ("CORXX", "20.5", "0-20"), ("  ", "3.5", "ticker")],
)
def test_a_cash_yield_out_of_range_is_refused(ira, fund, pct, error) -> None:
    with pytest.raises(TrdError, match=error):
        ira.edit(IRA, cash_yield=CashYield(fund=fund, yield_pct=D(pct), as_of=TODAY))
    assert ira.get(IRA).cash_yield is None


def test_a_new_rate_keeps_the_fund_and_is_dated_today() -> None:
    assert resolve_cash_yield(None, None, None, None, TODAY) is None
    rate = resolve_cash_yield(CORXX, None, D("3.4"), None, TODAY)
    assert rate == CashYield(fund="CORXX", yield_pct=D("3.4"), as_of=TODAY)
    assert resolve_cash_yield(None, "corxx", D("3.51"), None, TODAY) == CashYield(
        fund="CORXX", yield_pct=D("3.51"), as_of=TODAY
    )
    with pytest.raises(TrdError, match="both"):
        resolve_cash_yield(None, None, D("3.51"), None, TODAY)


def test_monthly_interest_is_all_the_cash_at_the_yield(conn, provider, ira) -> None:
    CashService(conn).record(IRA, CashFlowKind.DEPOSIT, D("40000"), datetime(2026, 10, 24))
    ira.edit(IRA, cash_yield=CORXX)
    view = ira.view(IRA, TODAY)
    assert view.cash_monthly_interest == D("40000") * D("3.51") / 100 / 12
    assert round(view.cash_monthly_interest, 2) == D("117.00")
    assert view.cash_interest_earned == 0


def test_earned_so_far_is_interest_and_sweeps_not_dividends(conn, provider, ira) -> None:
    from trd.repos.income import IncomeRepo

    small_account(conn, provider, ira)
    account_id = ira.get(IRA).account_id
    income = IncomeRepo(conn)
    income.add(account_id, D("12.40"), datetime(2026, 10, 25), IncomeKind.CASH_SWEEP)
    income.add(account_id, D("1.10"), datetime(2026, 10, 26), IncomeKind.INTEREST)
    income.add(account_id, D("5"), datetime(2026, 10, 26), IncomeKind.DIVIDEND)
    ira.edit(IRA, cash_yield=CORXX.model_copy(update={"as_of": TODAY}))
    assert ira.view(IRA, TODAY).cash_interest_earned == D("13.50")
    text = report_text(ira, TODAY)
    assert "   earned so far +$13.50" in text.splitlines()


def test_the_report_says_the_cash_is_working(conn, provider, ira) -> None:
    small_account(conn, provider, ira)  # 4,000 cash of 10,060 = 40%
    ira.edit(IRA, cash_yield=CORXX.model_copy(update={"as_of": TODAY}))
    lines = report_text(ira, TODAY).splitlines()
    assert (
        "💵 Cash $4,000 (40%) — working in a money market fund at 3.51% ≈ <b>+$12/mo</b>" in lines
    )
    assert (
        "<i>40% is cash by plan, earning 3.51% in a money market fund while it waits.</i>" in lines
    )
    # The stored fund is a core money-market ticker, and one names the brokerage.
    assert "CORXX" not in "\n".join(lines)
    text = "\n".join(lines)
    assert "earned so far" not in text and "rate as of" not in text and "lags in up" not in text


def test_a_stale_rate_asks_to_be_updated(conn, provider, ira) -> None:
    small_account(conn, provider, ira)
    ira.edit(IRA, cash_yield=CORXX.model_copy(update={"as_of": date(2026, 9, 22)}))  # 35 days
    assert "rate as of" not in report_text(ira, TODAY)
    ira.edit(IRA, cash_yield=CORXX.model_copy(update={"as_of": date(2026, 9, 1)}))
    assert (
        "   rate as of Sep 1 — update: trd alloc edit --cash-yield N"
        in report_text(ira, TODAY).splitlines()
    )


def test_no_yield_leaves_the_cash_line_as_it_was(conn, provider, ira) -> None:
    small_account(conn, provider, ira)
    lines = report_text(ira, TODAY).splitlines()
    assert "💵 Cash $4,000 (40%)" in lines
    assert any("lags in up markets" in line for line in lines)
    assert not any("working in" in line or "earned so far" in line for line in lines)


def test_the_yield_moves_reserved_cash_under_the_header(conn, provider, moonshot) -> None:
    from trd.notify.messages import alloc_report_message

    buy(conn, provider, "SPCX", "0.8", "150")
    provider.add_bars("SPCX", bars((date(2026, 10, 23), "150"), (START, "150")))
    moonshot.edit(IRA, cash_yield=CORXX)
    lines = alloc_report_message(AllocReportService(moonshot).report(IRA, today=START)).splitlines()
    head = next(i for i, line in enumerate(lines) if line.startswith("💵 Cash"))
    assert "working in a money market fund" in lines[head] and "set aside" not in lines[head]
    assert lines[head + 1] == "   $2,880 set aside for SPCX"


def test_the_cash_yield_survives_backup_and_restore(conn, provider, ira, tmp_path) -> None:
    from trd.db.connection import connect

    ira.edit(IRA, cash_yield=CORXX)
    data = json.loads(json.dumps(export_data(conn)))
    assert data["alloc_plans"][0]["cash_yield"] == {
        "fund": "CORXX",
        "yield_pct": "3.5100",
        "as_of": "2026-10-21",
    }
    fresh = connect(tmp_path / "restored.duckdb")
    restore_data(fresh, data)
    assert AllocService(fresh, provider).get(IRA).cash_yield == CORXX
    # A v9 file has no cash_yield: it restores with none stated.
    del data["alloc_plans"][0]["cash_yield"]
    data["version"] = 9
    older = connect(tmp_path / "v9.duckdb")
    restore_data(older, data)
    assert AllocService(older, provider).get(IRA).cash_yield is None


def test_cli_cash_yield_set_edit_show_and_clear(cli_env: FakeProvider) -> None:
    for symbol, price in [("IVV", "600"), ("IXUS", "80"), ("QQQM", "250"), ("SMH", "300")]:
        cli_env.add_symbol(symbol, price=price, prev_close=price)
    for args in (
        ["init"],
        ["account", "add", IRA],
        ["cash", "deposit", "40000", "-a", IRA, "-d", "2026-10-24"],
    ):
        assert runner.invoke(app, args).exit_code == 0, args
    plan = ["alloc", "set", "-a", IRA, "--capital", "1000", "-t", "IVV=95", "-t", "CASH=5"]
    half = runner.invoke(app, [*plan, "--cash-yield", "3.51"])
    assert half.exit_code == 1 and "both" in half.output
    r = runner.invoke(
        app,
        [*plan, "--cash-fund", "corxx", "--cash-yield", "3.51", "--cash-yield-as-of", "2026-10-21"],
    )
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["alloc", "show"])
    assert r.exit_code == 0, r.output
    shown = " ".join(r.output.split())  # Rich wraps at the test terminal's width
    assert "in CORXX 3.51%" in shown and "≈ a month +117.00" in shown
    assert "earned so far 0.00" in shown and "rate as of 2026-10-21" in shown
    assert "Money" in shown and "deposited 40,000.00" in shown
    view = json.loads(runner.invoke(app, ["alloc", "show", "--json"]).output)
    assert view["plan"]["cash_yield"] == {
        "fund": "CORXX",
        "yield_pct": "3.5100",
        "as_of": "2026-10-21",
    }
    assert round(D(view["cash_monthly_interest"]), 2) == D("117.00")
    assert D(view["cash_interest_earned"]) == 0

    bad = runner.invoke(app, ["alloc", "edit", "--cash-yield", "35"])
    assert bad.exit_code == 1 and "0-20" in bad.output
    r = runner.invoke(app, ["alloc", "edit", "--cash-yield", "3.4"])
    assert r.exit_code == 0, r.output
    view = json.loads(runner.invoke(app, ["alloc", "show", "--json"]).output)
    assert view["plan"]["cash_yield"]["fund"] == "CORXX"
    assert D(view["plan"]["cash_yield"]["yield_pct"]) == D("3.4")
    assert view["plan"]["cash_yield"]["as_of"] == date.today().isoformat()

    r = runner.invoke(app, ["alloc", "edit", "--no-cash-yield"])
    assert r.exit_code == 0, r.output
    view = json.loads(runner.invoke(app, ["alloc", "show", "--json"]).output)
    assert view["plan"]["cash_yield"] is None and view["cash_monthly_interest"] is None

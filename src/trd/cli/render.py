from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from rich.console import Group, RenderableType
from rich.markup import escape
from rich.padding import Padding
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from trd.engine import EXIT_RULES
from trd.engine import REGISTRY as STRATEGIES
from trd.engine.settlement import CashLedger
from trd.models import (
    ALL_DAY_HOURS,
    BoardRow,
    EarningsEvent,
    EngineGuard,
    EngineMode,
    EnginePosition,
    EngineRun,
    EngineStatus,
    ExitCheckRow,
    ExitStatus,
    FillIngestResult,
    HaltCause,
    Instrument,
    LotPosition,
    OrderIntent,
    OrderIntentRow,
    Outbox,
    Position,
    PositionRow,
    PositionStatus,
    ReconcileStatus,
    Reconciliation,
    Side,
    SignalRow,
    StrategyStat,
    TradeExplanation,
    TradeOutcome,
    is_human,
)
from trd.models.activity_import import ImportPlan
from trd.models.alloc import (
    CASH_FLOW_LABELS,
    AllocReport,
    AllocView,
    CashBalance,
    CashFlow,
    CashFlowKind,
    Proposal,
)
from trd.models.engine import describe_short
from trd.notify.messages import ALLOC_BIG_PCT, ALLOC_FLAT_PCT
from trd.repos import PrepSnapshotRow
from trd.services.backtest import YOUNG_CAVEAT
from trd.services.backtest import BacktestResult as EngineBacktestResult
from trd.services.dashboard import Dashboard, Holding
from trd.services.dca_detail import PlanDetail
from trd.services.dca_projection import BacktestResult, ForecastResult
from trd.services.edge import EdgeGroup, EdgeReport, Measure
from trd.services.engine import ATR_PERIOD, ScanResult
from trd.services.engine_performance import EnginePerformance
from trd.services.equity_curve import EquityCurve
from trd.services.exit_whatif import WhatIfArm, WhatIfResult
from trd.services.history import HistoryResult
from trd.services.human import HumanBuy, HumanView
from trd.services.human_brief import GreenDots, HumanBrief, Paired, StudyReport
from trd.services.laggard import LaggardReport, LagStat
from trd.services.live_report import LiveReport
from trd.services.movers import MoverRow
from trd.services.outcomes import OutcomeSummary
from trd.services.plan import PlanStatus
from trd.services.replay_match import ReplayMatchResult
from trd.services.review import MIN_TRADES_FOR_FINDING, EnginePack, ReviewResult
from trd.services.rotation import RotationReport, Stat
from trd.services.sunday_prep import SundayPrepBriefing, closure_phrase
from trd.services.sweep import SweepResult, SweepRow
from trd.timeframes import DAILY, sessions_to_bars

from .ui import (
    MONEY,
    Row,
    cards,
    change_line,
    dashboard,
    fmt_money,
    fmt_qty,
    fmt_signed,
    fmt_signed_pct,
    gauge,
    hero,
    severity,
    sparkline,
    tone,
    versus,
    win_loss,
)


def trend_change(values: list[float]) -> str:
    """30-day change as a colored percent with a direction arrow. Font-proof —
    unlike block-glyph sparklines, this renders cleanly in any terminal."""
    if len(values) < 2 or values[0] == 0:
        return "—"
    pct = (values[-1] - values[0]) / values[0] * 100
    arrow = "↑" if pct > 0.05 else "↓" if pct < -0.05 else "→"
    color = "green" if pct > 0 else "red" if pct < 0 else "dim"
    return f"[{color}]{arrow}{abs(pct):.0f}%[/{color}]"


def heat_pct(value: Decimal | None) -> str:
    """P&L% with intensity scaled to magnitude — big moves glow, small ones dim."""
    if value is None:
        return "—"
    mag = abs(value)
    if value >= 0:
        color = "bright_green" if mag >= 100 else "green" if mag >= 15 else "pale_green1"
    else:
        color = "bright_red" if mag >= 50 else "red" if mag >= 15 else "indian_red1"
    return f"[{color}]{'+' if value >= 0 else ''}{value:.1f}%[/{color}]"


def positions_table(
    positions: list[Position],
    title: str,
    sparklines: dict[str, list[float]] | None = None,
) -> Table:
    sparklines = sparklines or {}
    total_value = sum((p.market_value for p in positions if p.market_value is not None), Decimal(0))
    table = Table(title=title, title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Wt", justify="right")
    table.add_column("Qty", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("30d", justify="right")
    table.add_column("Value", justify="right")
    table.add_column("Day Δ%", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("P&L%", justify="right")

    total_cost = Decimal(0)
    total_day = Decimal(0)
    any_value = False
    for p in positions:
        symbol = p.instrument.symbol + (" [dim](stale)[/dim]" if p.price_stale else "")
        weight = (
            f"{p.market_value / total_value * 100:.0f}%"
            if p.market_value is not None and total_value
            else "—"
        )
        table.add_row(
            symbol,
            weight,
            fmt_qty(p.quantity),
            fmt_money(p.price),
            trend_change(sparklines.get(p.instrument.symbol, [])),
            fmt_money(p.market_value),
            fmt_signed_pct(p.day_change_pct),
            fmt_signed(p.unrealized_pl),
            heat_pct(p.unrealized_pl_pct),
        )
        total_cost += p.cost_basis
        if p.market_value is not None:
            any_value = True
        if p.day_change is not None:
            total_day += p.day_change

    if positions and any_value:
        total_pl = total_value - total_cost
        total_pl_pct = total_pl / total_cost * 100 if total_cost else None
        total_day_pct = (
            total_day / (total_value - total_day) * 100 if (total_value - total_day) else None
        )
        table.add_section()
        table.add_row(
            "[bold]Total[/bold]",
            "",
            "",
            "",
            "",
            f"[bold]{fmt_money(total_value)}[/bold]",
            fmt_signed_pct(total_day_pct),
            fmt_signed(total_pl),
            heat_pct(total_pl_pct),
        )
    return table


_EXIT_STATUS_LABEL = {
    ExitStatus.STOP_HIT: "[bold red]⚠ STOP HIT[/bold red]",
    ExitStatus.TARGET_HIT: "[bold green]✓ TARGET[/bold green]",
    ExitStatus.OK: "[dim]holding[/dim]",
    ExitStatus.NO_PRICE: "[yellow]no close — sync[/yellow]",
}


def exit_table(rows: list[ExitCheckRow], title: str, show_account: bool = True) -> Table:
    """Exit triggers vs the latest close: stop, cushion, target, room, and status."""
    table = Table(title=title, title_justify="left")
    if show_account:
        table.add_column("Account", style="dim")
    table.add_column("Symbol", style="bold")
    table.add_column("Last Close", justify="right")
    table.add_column("Stop", justify="right")
    table.add_column("Cushion", justify="right")
    table.add_column("Target", justify="right")
    table.add_column("Room", justify="right")
    table.add_column("Status")
    table.add_column("Note", style="dim")
    for row in rows:
        cells = [
            row.instrument.symbol,
            fmt_money(row.last_close),
            fmt_money(row.stop_price),
            fmt_signed_pct(row.stop_cushion_pct),
            fmt_money(row.target_price),
            fmt_signed_pct(row.target_upside_pct),
            _EXIT_STATUS_LABEL[row.status],
            row.note or "",
        ]
        if show_account:
            cells.insert(0, row.account)
        table.add_row(*cells)
    return table


def _fmt_year_range(pct: Decimal | None) -> str:
    if pct is None:
        return "—"
    color = "green" if pct >= 50 else "yellow" if pct >= 20 else "red"
    return f"[{color}]{pct:.0f}%[/{color}]"


def _fmt_volume_ratio(ratio: Decimal | None) -> str:
    if ratio is None:
        return "—"
    text = f"{ratio:.1f}x"
    return f"[bold yellow]{text}[/bold yellow]" if ratio >= Decimal("1.5") else text


def _fmt_earnings_date(when: date | None, today: date) -> str:
    if when is None:
        return "—"
    days = (when - today).days
    text = f"{when} ({days}d)"
    return f"[bold red]{text}[/bold red]" if days <= 7 else text


_TYPE_LABEL = {"etf": "ETF", "stock": "Stock", "crypto": "Crypto"}


def board_table(rows: list[BoardRow], title: str, show_list_column: bool) -> Table:
    today = date.today()
    table = Table(title=title, title_justify="left")
    if show_list_column:
        table.add_column("List", style="dim")
    table.add_column("Symbol", style="bold")
    table.add_column("Own", justify="center")
    table.add_column("Type", style="dim")
    table.add_column("Price", justify="right")
    table.add_column("Day Δ%", justify="right")
    table.add_column("52w Pos", justify="right")
    table.add_column("Vol/Avg", justify="right")
    table.add_column("Earnings", justify="right")
    for row in rows:
        quote = row.quote
        symbol = row.instrument.symbol + (" [dim](stale)[/dim]" if row.price_stale else "")
        cells = [
            symbol,
            "[green]●[/green]" if row.owned else "",
            _TYPE_LABEL.get(row.instrument.type.value, row.instrument.type.value),
            fmt_money(quote.price if quote else None),
            fmt_signed_pct(quote.day_change_pct if quote else None),
            _fmt_year_range(quote.year_range_pct if quote else None),
            _fmt_volume_ratio(quote.volume_ratio if quote else None),
            _fmt_earnings_date(row.next_earnings, today),
        ]
        if show_list_column:
            cells.insert(0, row.watchlist)
        table.add_row(*cells)
    return table


def lots_table(lots: list[LotPosition], title: str) -> Table:
    table = Table(title=title, title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Account", style="dim")
    table.add_column("Bought", justify="right")
    table.add_column("Qty", justify="right")
    table.add_column("Paid/sh", justify="right")
    table.add_column("Total Cost", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("Value", justify="right")
    table.add_column("Gain", justify="right")
    table.add_column("Gain%", justify="right")

    total_cost = Decimal(0)
    total_value = Decimal(0)
    any_value = False
    last_symbol = None
    for lot in lots:
        symbol = lot.instrument.symbol
        display = symbol if symbol != last_symbol else ""
        last_symbol = symbol
        if lot.price_stale and display:
            display += " [dim](stale)[/dim]"
        table.add_row(
            display,
            lot.account,
            str(lot.bought_at.date()),
            fmt_qty(lot.quantity),
            fmt_money(lot.price_paid),
            fmt_money(lot.cost),
            fmt_money(lot.price),
            fmt_money(lot.value),
            fmt_signed(lot.gain),
            fmt_signed_pct(lot.gain_pct),
        )
        total_cost += lot.cost
        if lot.value is not None:
            total_value += lot.value
            any_value = True

    if lots and any_value:
        total_gain = total_value - total_cost
        total_gain_pct = total_gain / total_cost * 100 if total_cost else None
        table.add_section()
        table.add_row(
            "[bold]Total[/bold]",
            "",
            "",
            "",
            "",
            f"[bold]{fmt_money(total_cost)}[/bold]",
            "",
            f"[bold]{fmt_money(total_value)}[/bold]",
            fmt_signed(total_gain),
            fmt_signed_pct(total_gain_pct),
        )
    return table


def indicator_panel(rows: list, symbol: str) -> Table:
    """Learning-mode panel: one row per followed indicator with a plain-English read."""
    table = Table(title=f"Indicators — {symbol}", title_justify="left")
    table.add_column("Indicator", style="bold")
    table.add_column("Params", style="dim")
    table.add_column("Value", justify="right")
    table.add_column("Reading")
    category_styles = {
        "trend": "cyan",
        "momentum": "magenta",
        "volatility": "yellow",
        "volume": "green",
    }
    last_category = None
    for row in rows:
        if row.category != last_category:
            style = category_styles.get(row.category, "white")
            table.add_section()
            table.add_row(f"[{style}]{row.category.upper()}[/{style}]", "", "", "")
            last_category = row.category
        params = ", ".join(f"{k}={v}" for k, v in row.config.params.items()) or "—"
        if not row.values:
            value_text = "—"
        elif len(row.values) == 1:
            v = next(iter(row.values.values()))
            value_text = f"{v:,.2f}" if v is not None else "—"
        else:
            value_text = " / ".join(
                f"{v:,.2f}" if v is not None else "—" for v in row.values.values()
            )
        table.add_row(f"  {row.name}", params, value_text, row.reading)
    return table


def earnings_table(events: list[EarningsEvent], days: int) -> Table:
    today = date.today()
    table = Table(title=f"Earnings — next {days} days", title_justify="left")
    table.add_column("Date")
    table.add_column("In", justify="right")
    table.add_column("Symbol", style="bold")
    table.add_column("Name")
    table.add_column("EPS Est", justify="right")
    for event in events:
        days_out = (event.date - today).days
        table.add_row(
            str(event.date),
            f"{days_out}d",
            event.instrument.symbol,
            event.instrument.name or "—",
            f"{event.eps_estimate:.2f}" if event.eps_estimate is not None else "—",
        )
    return table


def fmt_pct_float(value: float | None) -> str:
    """XIRR/CAGR are floats (signals, not ledger values)."""
    if value is None:
        return "—"
    color = "green" if value >= 0 else "red"
    return f"[{color}]{'+' if value >= 0 else ''}{value * 100:.2f}%[/{color}]"


def dca_summary_table(detail: PlanDetail) -> Table:
    status = detail.status
    plan = detail.plan
    table = Table(title=f"DCA — {plan.account.name}", title_justify="left")
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Strategy", plan.strategy_label)
    if plan.note:
        table.add_row("Goal", plan.note)
    day = f"the {plan.day_of_month}th" if plan.day_of_month else "—"
    table.add_row("Schedule", f"{fmt_money(plan.monthly_amount)}/month on {day}")
    table.add_row("State", "active" if plan.active else "[yellow]paused[/yellow]")
    table.add_row("Months invested", str(status.months_invested))
    table.add_row("Total invested", fmt_money(status.invested))
    table.add_row("Current value", fmt_money(status.value))
    table.add_row("P&L", fmt_signed(status.pl))
    table.add_row("P&L %", fmt_signed_pct(status.pl_pct))
    table.add_row("XIRR (annualized)", fmt_pct_float(detail.xirr))
    if status.benchmark_value is not None:
        table.add_row("SPY same dates", fmt_money(status.benchmark_value))
        table.add_row("vs SPY", fmt_signed(status.vs_benchmark))
    return table


def dca_symbols_table(detail: PlanDetail) -> Table:
    table = Table(title="Per symbol", title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Invested", justify="right")
    table.add_column("Qty", justify="right")
    table.add_column("Avg Cost", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("Value", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("P&L%", justify="right")
    table.add_column("Target", justify="right")
    table.add_column("Actual", justify="right")
    table.add_column("Drift", justify="right")
    for stat in detail.symbol_stats:
        drift = stat.drift
        drift_text = "—"
        if drift is not None:
            color = "yellow" if abs(drift) >= 5 else "dim"
            drift_text = f"[{color}]{'+' if drift >= 0 else ''}{drift:.1f}pp[/{color}]"
        table.add_row(
            stat.symbol,
            fmt_money(stat.invested),
            fmt_qty(stat.quantity),
            fmt_money(stat.avg_cost),
            fmt_money(stat.price),
            fmt_money(stat.value),
            fmt_signed(stat.pl),
            fmt_signed_pct(stat.pl_pct),
            f"{stat.target_weight.normalize():f}%" if stat.target_weight is not None else "—",
            f"{stat.actual_weight:.1f}%" if stat.actual_weight is not None else "—",
            drift_text,
        )
    return table


def dca_cadence_table(detail: PlanDetail) -> Table:
    cadence = detail.cadence
    table = Table(title="Cadence", title_justify="left")
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Streak", f"{cadence.streak} month(s)")
    missed = cadence.missed
    table.add_row("Missed months", f"[red]{missed}[/red]" if missed else "0")
    table.add_row("Last invested", str(cadence.last_invested) if cadence.last_invested else "—")
    table.add_row("Next due", str(cadence.next_due) if cadence.next_due else "—")
    return table


def dca_history_table(detail: PlanDetail, limit: int | None = None) -> Table:
    table = Table(title=f"Contributions — {detail.plan.account.name}", title_justify="left")
    table.add_column("Date")
    table.add_column("Symbol", style="bold")
    table.add_column("Qty", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("Amount", justify="right")
    events = detail.events
    if limit is not None:
        events = events[-limit:]
    for event in events:
        first = True
        for leg in event.legs:
            table.add_row(
                str(event.date) if first else "",
                leg.symbol,
                fmt_qty(leg.quantity),
                fmt_money(leg.price),
                fmt_money(leg.amount),
            )
            first = False
        table.add_row("", "", "", "[dim]total[/dim]", f"[bold]{fmt_money(event.total)}[/bold]")
        table.add_section()
    return table


def _fmt_f(value: float | None) -> str:
    return f"{value:,.0f}" if value is not None else "—"


def forecast_table(result: ForecastResult) -> Table:
    table = Table(
        title=f"Forecast — ${result.monthly:,.0f}/month for {result.months // 12} years",
        title_justify="left",
    )
    table.add_column("Year", justify="right")
    table.add_column("Contributed", justify="right")
    table.add_column("Expected", justify="right")
    table.add_column("Bad case (p10)", justify="right")
    table.add_column("Median (p50)", justify="right")
    table.add_column("Good case (p90)", justify="right")
    for band in result.years:
        table.add_row(
            str(band.year),
            _fmt_f(band.contributed),
            _fmt_f(band.deterministic),
            f"[red]{_fmt_f(band.p10)}[/red]",
            _fmt_f(band.p50),
            f"[green]{_fmt_f(band.p90)}[/green]",
        )
    return table


def backtest_table(result: BacktestResult, account: str) -> Table:
    table = Table(
        title=f"Backtest — {account}, {result.start} to {result.end}", title_justify="left"
    )
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Months invested", str(result.months))
    if result.skipped_months:
        table.add_row("Skipped months", f"[yellow]{result.skipped_months}[/yellow]")
    table.add_row("Invested", _fmt_f(result.invested))
    table.add_row("Ending value", _fmt_f(result.value))
    pl_pct = f" ({result.pl_pct:+.1f}%)" if result.pl_pct is not None else ""
    table.add_row("P&L", f"{result.pl:+,.0f}{pl_pct}")
    table.add_row("XIRR (annualized)", fmt_pct_float(result.xirr))
    table.add_row("SPY same cashflows", _fmt_f(result.spy_value))
    table.add_row("SPY XIRR", fmt_pct_float(result.spy_xirr))
    color = "green" if result.vs_spy >= 0 else "red"
    table.add_row("vs SPY", f"[{color}]{result.vs_spy:+,.0f}[/{color}]")
    return table


def _money0(value):
    return f"{value:,.0f}" if value is not None else "—"


def income_table(rows: list) -> Table:
    """Every payment received, oldest first, with a running total.

    Oldest first on purpose, unlike `trd history`: income is read to see whether
    it is growing, and a stream that compounds is a story told forwards.
    """
    table = Table(title="Income — cash your holdings paid", title_justify="left")
    table.add_column("Date")
    table.add_column("Symbol", style="bold")
    table.add_column("Kind")
    table.add_column("Amount", justify="right")
    table.add_column("Note", overflow="fold")
    total = Decimal(0)
    for entry, instrument in rows:
        total += entry.amount
        table.add_row(
            f"{entry.received_at:%Y-%m-%d}",
            instrument.symbol if instrument else "—",
            entry.kind.value.replace("_", " "),
            fmt_money(entry.amount),
            entry.note or "",
        )
    table.add_section()
    table.add_row("Total", "", "", f"[bold]{fmt_money(total)}[/bold]", "")
    return table


def dashboard_card(dash: Dashboard) -> Table:
    """The compact 'five metrics that matter' home view."""
    table = Table(title="Portfolio", title_justify="left", show_header=False)
    table.add_column("Metric", style="dim")
    table.add_column("Value", justify="right")
    table.add_row("Portfolio value", f"[bold]{fmt_money(dash.value)}[/bold]")
    table.add_row("Total return", fmt_signed_pct(dash.total_return_pct))
    table.add_row("XIRR (annualized)", fmt_pct_float(dash.xirr))
    if dash.alpha is not None:
        table.add_row("vs S&P 500", fmt_signed_pct(dash.alpha))
    table.add_section()
    table.add_row("Amount invested", fmt_money(dash.invested))
    table.add_row("Price gain", fmt_signed(dash.gains))
    # Only when there is some. A "Dividends 0.00" row on a book that has never
    # been paid one reads as a holding that yields nothing, rather than as a
    # column nobody has filled in.
    if dash.income:
        table.add_row("Dividends + interest", fmt_signed(dash.income))
    if dash.fees:
        table.add_row("Advisory fees (paid)", fmt_signed(-dash.fees))
    table.add_section()
    today = f"{fmt_signed(dash.today_change)} ({fmt_signed_pct(dash.today_change_pct)})"
    table.add_row("Today's change", today)
    if dash.spy_today_pct is not None:
        table.add_row("S&P 500 today", fmt_signed_pct(dash.spy_today_pct))
    table.add_section()
    top = dash.top_holding
    if top is not None:
        warn = "  [yellow]⚠ concentration[/yellow]" if dash.concentration_warning else ""
        table.add_row("Top holding", f"{top.symbol} ({top.weight:.1f}%){warn}")
    if dash.winners:
        w = dash.winners[0]
        table.add_row("Largest winner", f"{w.symbol} ({fmt_signed_pct(w.pl_pct)})")
    if dash.losers:
        x = dash.losers[0]
        table.add_row("Largest loser", f"{x.symbol} ({fmt_signed_pct(x.pl_pct)})")
    return table


def dashboard_allocation_table(dash: Dashboard) -> Table:
    table = Table(title="Allocation", title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Value", justify="right")
    table.add_column("Weight", justify="right")
    for h in dash.holdings:
        table.add_row(h.symbol, fmt_money(h.value), f"{h.weight:.1f}%")
    table.add_section()
    table.add_row("[dim]Top 5[/dim]", "", f"[dim]{dash.top5_weight:.1f}% of portfolio[/dim]")
    return table


def _movers_table(title: str, holdings: list[Holding]) -> Table:
    table = Table(title=title, title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Return", justify="right")
    table.add_column("P&L", justify="right")
    for h in holdings:
        table.add_row(h.symbol, fmt_signed_pct(h.pl_pct), fmt_signed(h.pl))
    return table


def dashboard_movers(dash: Dashboard) -> tuple[Table, Table]:
    return (
        _movers_table("Biggest winners", dash.winners),
        _movers_table("Biggest losers", dash.losers),
    )


# --- Equity curve -----------------------------------------------------------


def _fmt_pct_signed(value: float | None) -> str:
    if value is None:
        return "—"
    color = "green" if value >= 0 else "red"
    return f"[{color}]{'+' if value >= 0 else ''}{value:.2f}%[/{color}]"


def _downsample(values: list[float], width: int) -> list[float]:
    n = len(values)
    if n <= width:
        return values
    out: list[float] = []
    for i in range(width):
        s = int(i * n / width)
        e = max(int((i + 1) * n / width), s + 1)
        chunk = values[s:e]
        out.append(sum(chunk) / len(chunk))
    return out


def line_chart(
    values: list[float],
    start_label: str,
    end_label: str,
    width: int = 64,
    height: int = 12,
    baseline: float | None = None,
) -> Text:
    """A connected line chart of a value series.

    Box-drawing only, matching `trend_change`'s refusal to use block glyphs —
    they render inconsistently across fonts, and the Rich tables already depend
    on box-drawing so this adds no new risk.

    Two things the earlier scatter left invisible and this marks explicitly:
    where the series started, so above and below water is a glance rather than
    an arithmetic problem, and the deepest trough, which is the number that
    decides whether a curve was survivable rather than merely profitable.
    """
    if not values:
        return Text("")
    sampled = _downsample(values, width)
    lo, hi = min(sampled), max(sampled)
    if baseline is not None:
        lo, hi = min(lo, baseline), max(hi, baseline)
    span = (hi - lo) or 1.0

    def level(v: float) -> int:
        return round((v - lo) / span * (height - 1))

    grid = [[" "] * len(sampled) for _ in range(height)]
    if baseline is not None:
        row = height - 1 - level(baseline)
        grid[row] = ["┄"] * len(sampled)

    previous: int | None = None
    for col, v in enumerate(sampled):
        current = level(v)
        # Join to the previous point so the eye follows a line rather than
        # assembling one out of dots.
        if previous is not None:
            for between in range(min(previous, current) + 1, max(previous, current)):
                grid[height - 1 - between][col] = "│"
        grid[height - 1 - current][col] = "─"
        previous = current

    # Computed on the FULL series, then mapped to a column: measuring the
    # downsampled copy would smooth the true trough away and print a different
    # drawdown from the one the summary reports, for the same curve.
    peak, worst, trough_at = values[0], 0.0, None
    for idx, v in enumerate(values):
        peak = max(peak, v)
        drop = (v - peak) / peak * 100 if peak else 0.0
        if drop < worst:
            worst, trough_at = drop, idx
    trough_col = (
        round(trough_at / max(len(values) - 1, 1) * (len(sampled) - 1))
        if trough_at is not None
        else None
    )
    if trough_col is not None:
        grid[height - 1 - level(sampled[trough_col])][trough_col] = "▼"

    rising = values[-1] >= values[0]
    colour = "green" if rising else "red"
    lines: list[str] = []
    for r, row in enumerate(grid):
        if r == 0:
            axis = f"{hi:>12,.0f} "
        elif r == height - 1:
            axis = f"{lo:>12,.0f} "
        else:
            axis = " " * 13
        painted = "".join(row).replace("┄", f"[/{colour}][dim]┄[/dim][{colour}]")
        painted = painted.replace("▼", f"[/{colour}][bold red]▼[/bold red][{colour}]")
        lines.append(f"[dim]{axis}[/dim][{colour}]{painted}[/{colour}]")
    pad = max(len(sampled) - len(start_label) - len(end_label), 1)
    lines.append(f"{' ' * 13}[dim]{start_label}{' ' * pad}{end_label}[/dim]")
    if trough_col is not None and worst < -0.05:
        lines.append(
            f"{' ' * 13}[dim]▼ deepest drawdown {worst:.1f}%"
            + ("  ┄ starting value" if baseline is not None else "")
            + "[/dim]"
        )
    return Text.from_markup("\n".join(lines))


def equity_chart(curve: EquityCurve, width: int = 64, height: int = 12) -> Text:
    """Portfolio value over time, against where it started."""
    values = [float(p.value) for p in curve.points]
    return line_chart(
        values,
        str(curve.start_date),
        str(curve.end_date),
        width=width,
        height=height,
        baseline=values[0] if values else None,
    )


def _ranked(items: list, key, label, value, n: int = 3, best: bool = True) -> list[Row]:
    """The top (or bottom) `n` of `items` by `key`, as card rows. Items whose
    key is None are left out — an unknown is never ranked as zero."""
    known = [i for i in items if key(i) is not None]
    known.sort(key=key, reverse=best)
    return [(label(i), value(i)) for i in known[:n]]


def portfolio_summary(positions: list[Position], scope: str) -> RenderableType:
    """Holdings in one glance: worth, today, P&L, then today's movers, the
    best and worst since bought, and where the money sits."""
    value = sum((p.market_value for p in positions if p.market_value is not None), Decimal(0))
    cost = sum((p.cost_basis for p in positions), Decimal(0))
    day = sum((p.day_change for p in positions if p.day_change is not None), Decimal(0))
    prior = value - day
    day_line = Text.from_markup(
        f"[dim]today[/dim] [{tone(day)[0]}]{tone(day)[1]} {fmt_signed(day)}"
        + (f"  ({day / prior * 100:+.2f}%)" if prior else "")
        + f"[/{tone(day)[0]}]"
    )
    top = hero(
        scope.capitalize(),
        [change_line(cost, value, start_label="cost"), day_line],
        border=tone(value - cost)[0],
        subtitle=f"{len(positions)} holdings",
    )
    sym = lambda p: f"[bold]{p.instrument.symbol}[/bold]"  # noqa: E731
    today: list[Row] = _ranked(
        positions, lambda p: p.day_change_pct, sym, lambda p: fmt_signed_pct(p.day_change_pct)
    ) + _ranked(
        positions,
        lambda p: p.day_change_pct,
        sym,
        lambda p: fmt_signed_pct(p.day_change_pct),
        best=False,
    )
    since: list[Row] = [
        (f"🏆 {sym(p)}", f"{fmt_signed(p.unrealized_pl)} {fmt_signed_pct(p.unrealized_pl_pct)}")
        for p in sorted(
            (p for p in positions if p.unrealized_pl_pct is not None),
            key=lambda p: p.unrealized_pl_pct or Decimal(0),
            reverse=True,
        )[:3]
    ] + [
        (f"💀 {sym(p)}", f"{fmt_signed(p.unrealized_pl)} {fmt_signed_pct(p.unrealized_pl_pct)}")
        for p in sorted(
            (p for p in positions if p.unrealized_pl_pct is not None),
            key=lambda p: p.unrealized_pl_pct or Decimal(0),
        )[:3]
    ]
    weights: list[Row] = []
    if value > 0:
        for p in sorted(
            (p for p in positions if p.market_value is not None),
            key=lambda p: p.market_value or Decimal(0),
            reverse=True,
        )[:5]:
            share = float((p.market_value or Decimal(0)) / value)
            weights.append((sym(p), f"{gauge(share, 12, 'cyan')} {share * 100:.0f}%"))
    return dashboard(
        top,
        ("📈 Today", today, "green"),
        ("🏆 Since bought", since, "magenta"),
        ("🧩 Biggest", weights, "cyan"),
    )


def lots_summary(lots: list[LotPosition]) -> RenderableType:
    """What the lots add up to, and the best and worst purchases."""
    cost = sum((lot.cost for lot in lots), Decimal(0))
    priced = [lot for lot in lots if lot.value is not None]
    value = sum((lot.value or Decimal(0) for lot in priced), Decimal(0))
    symbols = {lot.instrument.symbol for lot in lots}
    first = min(lot.bought_at for lot in lots)
    top = hero(
        "Lots",
        [change_line(cost, value, start_label="paid") if priced else None],
        border=tone(value - cost)[0] if priced else "white",
        subtitle=f"{len(lots)} lots · {len(symbols)} symbols · since {first:%Y-%m-%d}",
    )

    def row(icon: str, lot: LotPosition) -> Row:
        return (
            f"{icon} [bold]{lot.instrument.symbol}[/bold] [dim]{lot.bought_at:%Y-%m-%d}[/dim]",
            f"{fmt_signed(lot.gain)} {fmt_signed_pct(lot.gain_pct)}",
        )

    ranked = sorted(
        (lot for lot in priced if lot.gain_pct is not None), key=lambda lot: lot.gain_pct or 0
    )
    best = [row("🏆", lot) for lot in reversed(ranked[-3:])]
    worst = [row("💀", lot) for lot in ranked[:3]] if len(ranked) > 3 else []
    return dashboard(top, ("🏆 Best buys", best, "green"), ("💀 Worst buys", worst, "red"))


def equity_summary(curve: EquityCurve) -> RenderableType:
    """The curve's numbers as a hero over Return and Risk cards."""
    values = [p.value for p in curve.points]
    peak_at = values.index(curve.peak_value) if values else None
    spark = sparkline(values, peak_at)
    days = (curve.end_date - curve.start_date).days
    spark.append(f"  {curve.start_date} → {curve.end_date} ({days}d)", style="dim")
    top = hero(
        f"Equity · {curve.account_label}",
        [change_line(curve.start_value, curve.end_value, start_label="start"), spark],
        border=tone(curve.end_value - curve.start_value)[0],
    )

    def pct(v: float | None) -> str:
        return fmt_signed_pct(Decimal(str(round(v, 4)))) if v is not None else "—"

    ret: list[Row] = [
        ("period return", pct(curve.period_return_pct)),
        ("unrealized P&L", pct(curve.pl_pct)),
        ("XIRR", pct(curve.xirr * 100) if curve.xirr is not None else "—"),
    ]
    dd_color = severity(curve.max_drawdown_pct, 5, 15)
    moves = [p for p in curve.points[1:] if p.day_pnl_pct is not None]
    risk: list[Row] = [
        ("peak", f"[gold1]{fmt_money(curve.peak_value)}[/gold1]"),
        (
            "max drawdown",
            f"{gauge(abs(curve.max_drawdown_pct) / 25, 10, dd_color)} "
            f"[{dd_color}]{curve.max_drawdown_pct:.1f}%[/{dd_color}]",
        ),
    ]
    if moves:
        best = max(moves, key=lambda p: p.day_pnl)
        worst = min(moves, key=lambda p: p.day_pnl)
        risk.append(("best day", f"{fmt_signed(best.day_pnl)} [dim]{best.date:%m-%d}[/dim]"))
        risk.append(("worst day", f"{fmt_signed(worst.day_pnl)} [dim]{worst.date:%m-%d}[/dim]"))
    return dashboard(top, ("📈 Return", ret, "magenta"), ("🌊 Risk", risk, "blue"))


def equity_curve_renderables(curve: EquityCurve) -> list[RenderableType]:
    out: list[RenderableType] = [
        Text.from_markup(f"[bold]Equity curve[/bold] — {curve.account_label}"),
        equity_chart(curve),
        equity_summary(curve),
    ]
    if curve.unpriced:
        out.append(
            Text.from_markup(
                f"[yellow]No price history for: {', '.join(curve.unpriced)} — "
                f"run 'trd sync --years N'. Excluded from the curve.[/yellow]"
            )
        )
    return out


# --- Sunday Prep ------------------------------------------------------------


def _fmt_level(value: Decimal | None) -> str:
    return f"{value:,.2f}" if value is not None else "—"


def _num_section(n: int, title: str) -> Text:
    return Text.from_markup(f"[bold cyan]{n}. {title}[/bold cyan]")


def sunday_prep_renderables(b: SundayPrepBriefing) -> list[RenderableType]:
    """The full Sunday Prep briefing as a sequence of Rich renderables."""
    out: list[RenderableType] = []

    week = f"{b.week_start:%b %d} - {b.week_end:%b %d, %Y}"
    header = Text.from_markup(
        f"[bold]TRD Sunday Prep[/bold]  [dim]· week of {week}[/dim]\n\n{b.tone}"
    )
    out.append(Panel(header, border_style="cyan"))
    if b.closures:
        rows = "\n".join(f"  {c.date:%m/%d} — market {closure_phrase(c)}" for c in b.closures)
        out.append(Text.from_markup(f"[bold yellow]Short week[/bold yellow]\n{rows}"))

    # 1. Futures
    ft = Table(title=None, expand=False)
    ft.add_column("Contract")
    ft.add_column("Last", justify="right")
    ft.add_column("Change", justify="right")
    for f in b.futures:
        change = fmt_signed_pct(f.change_pct)
        if f.unusual:
            change += " [yellow]⚠[/yellow]"
        ft.add_row(f.label, _fmt_level(f.price), change)
    out.append(Group(_num_section(1, "Futures Snapshot"), ft))

    # 1b. Commodities (oil + gold)
    if b.commodities:
        ct = Table(title=None, expand=False)
        ct.add_column("Commodity")
        ct.add_column("Last", justify="right")
        ct.add_column("Change", justify="right")
        for c in b.commodities:
            change = fmt_signed_pct(c.change_pct)
            if c.unusual:
                change += " [yellow]⚠[/yellow]"
            ct.add_row(c.label, _fmt_level(c.price), change)
        out.append(Group(Text.from_markup("[bold cyan]Commodities[/bold cyan]"), ct))

    # 2. Economic events
    if b.econ_events:
        et = Table()
        et.add_column("Day")
        et.add_column("Time")
        et.add_column("Event", style="bold")
        et.add_column("Why it matters")
        for e in b.econ_events:
            et.add_row(f"{e.day} {e.date:%m/%d}", e.time_et or "—", e.name, e.why)
        out.append(Group(_num_section(2, "Week's Major Events"), et))
    else:
        out.append(
            Group(
                _num_section(2, "Week's Major Events"), Text("  Quiet macro calendar.", style="dim")
            )
        )

    # 3. Earnings
    if b.earnings:
        ent = Table()
        ent.add_column("Day")
        ent.add_column("Symbol", style="bold")
        ent.add_column("Company")
        ent.add_column("Session")
        ent.add_column("Why it matters")
        for e in b.earnings:
            ent.add_row(f"{e.day} {e.date:%m/%d}", e.symbol, e.name, e.timing, e.why)
        out.append(Group(_num_section(3, "Earnings Calendar"), ent))
    else:
        out.append(
            Group(
                _num_section(3, "Earnings Calendar"),
                Text("  No tracked-universe names report this week.", style="dim"),
            )
        )

    # 4. Leadership
    lt = Table()
    lt.add_column("")
    lt.add_column("Sector", style="bold")
    lt.add_column("Week", justify="right")
    for mv in b.sector_leaders:
        lt.add_row("[green]▲[/green]", f"{mv.name} ({mv.symbol})", fmt_signed_pct(mv.week_pct))
    if b.sector_leaders and b.sector_laggards:
        lt.add_section()
    for mv in b.sector_laggards:
        lt.add_row("[red]▼[/red]", f"{mv.name} ({mv.symbol})", fmt_signed_pct(mv.week_pct))
    out.append(Group(_num_section(4, "Market Leadership"), lt))

    # 5. Volatility
    vix = b.volatility.vix
    vix_txt = f"[bold]{vix}[/bold]" if vix is not None else "—"
    out.append(
        Group(
            _num_section(5, "Volatility Check"),
            Text.from_markup(
                f"  VIX {vix_txt} — {b.volatility.band}\n  [dim]{b.volatility.note}[/dim]"
            ),
        )
    )

    # 6. Key levels
    kt = Table()
    kt.add_column("ETF", style="bold")
    kt.add_column("Price", justify="right")
    kt.add_column("50d", justify="right")
    kt.add_column("200d", justify="right")
    kt.add_column("52w Hi", justify="right")
    kt.add_column("52w Lo", justify="right")
    kt.add_column("ATR", justify="right")
    kt.add_column("Read")
    for lvl in b.key_levels:
        kt.add_row(
            lvl.symbol,
            _fmt_level(lvl.price),
            _fmt_level(lvl.sma50),
            _fmt_level(lvl.sma200),
            _fmt_level(lvl.high52),
            _fmt_level(lvl.low52),
            _fmt_level(lvl.atr),
            lvl.note,
        )
    out.append(Group(_num_section(6, "Key Levels"), kt))

    # 7. Themes
    theme_lines = "\n".join(f"  • [bold]{t.title}[/bold] — {t.why}" for t in b.themes)
    out.append(Group(_num_section(7, "Themes to Watch"), Text.from_markup(theme_lines)))

    # 8. Watchlist
    wt = Table()
    wt.add_column("Symbol", style="bold")
    wt.add_column("Rationale")
    wt.add_column("Catalyst")
    for w in b.watchlist:
        wt.add_row(w.symbol, w.rationale, w.catalyst)
    out.append(
        Group(
            _num_section(8, "Build a Watchlist"),
            wt,
            Text(
                "  Not recommendations — candidates to study before the open.", style="dim italic"
            ),
        )
    )

    # 9. Risks
    risk_lines = "\n".join(f"  • {r}" for r in b.risks)
    out.append(Group(_num_section(9, "Risk Assessment"), Text(risk_lines)))

    # 10. Mindset
    out.append(
        Panel(
            Text.from_markup(f"{b.mindset}\n\n[bold cyan]{b.prompt_question}[/bold cyan]"),
            title="10. Weekly Mindset",
            title_align="left",
            border_style="cyan",
        )
    )
    return out


def _md_pct(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{'+' if value >= 0 else ''}{value:.2f}%"


def sunday_prep_markdown(b: SundayPrepBriefing) -> str:
    """GitHub-flavored markdown of the briefing — the snapshot artifact a Claude
    session (or any reader) can narrate over."""
    lines: list[str] = []
    lines.append("## TRD Sunday Prep")
    lines.append(f"*Week of {b.week_start:%b %d} - {b.week_end:%b %d, %Y}*")
    lines.append("")
    lines.append(b.tone)
    lines.append("")
    if b.closures:
        lines.append("**Short week**")
        lines.extend(f"- {c.date:%m/%d}: market {closure_phrase(c)}" for c in b.closures)
        lines.append("")

    lines.append("### 1. Futures Snapshot")
    lines.append("| Contract | Last | Change |")
    lines.append("|---|--:|--:|")
    for f in b.futures:
        flag = " ⚠️" if f.unusual else ""
        lines.append(f"| {f.label} | {_fmt_level(f.price)} | {_md_pct(f.change_pct)}{flag} |")
    lines.append("")

    if b.commodities:
        lines.append("**Commodities**")
        lines.append("| Commodity | Last | Change |")
        lines.append("|---|--:|--:|")
        for c in b.commodities:
            flag = " ⚠️" if c.unusual else ""
            lines.append(f"| {c.label} | {_fmt_level(c.price)} | {_md_pct(c.change_pct)}{flag} |")
        lines.append("")

    lines.append("### 2. Week's Major Events")
    if b.econ_events:
        lines.append("| Day | Time | Event | Why |")
        lines.append("|---|---|---|---|")
        for e in b.econ_events:
            lines.append(f"| {e.day} {e.date:%m/%d} | {e.time_et or '—'} | {e.name} | {e.why} |")
    else:
        lines.append("Quiet macro calendar.")
    lines.append("")

    lines.append("### 3. Earnings Calendar")
    if b.earnings:
        lines.append("| Day | Symbol | Company | Session | Why |")
        lines.append("|---|---|---|---|---|")
        for e in b.earnings:
            lines.append(
                f"| {e.day} {e.date:%m/%d} | {e.symbol} | {e.name} | {e.timing} | {e.why} |"
            )
    else:
        lines.append("No tracked-universe names report this week.")
    lines.append("")

    lines.append("### 4. Market Leadership")
    for mv in b.sector_leaders:
        lines.append(f"- ▲ **{mv.name}** ({mv.symbol}) {_md_pct(mv.week_pct)}")
    for mv in b.sector_laggards:
        lines.append(f"- ▼ {mv.name} ({mv.symbol}) {_md_pct(mv.week_pct)}")
    lines.append("")

    lines.append("### 5. Volatility Check")
    vix = b.volatility.vix
    lines.append(
        f"VIX **{vix if vix is not None else '—'}** — {b.volatility.band}. {b.volatility.note}"
    )
    lines.append("")

    lines.append("### 6. Key Levels")
    lines.append("| ETF | Price | 50d | 200d | 52w Hi | 52w Lo | ATR | Read |")
    lines.append("|---|--:|--:|--:|--:|--:|--:|---|")
    for lvl in b.key_levels:
        lines.append(
            f"| {lvl.symbol} | {_fmt_level(lvl.price)} | {_fmt_level(lvl.sma50)} | "
            f"{_fmt_level(lvl.sma200)} | {_fmt_level(lvl.high52)} | {_fmt_level(lvl.low52)} | "
            f"{_fmt_level(lvl.atr)} | {lvl.note} |"
        )
    lines.append("")

    lines.append("### 7. Themes to Watch")
    for t in b.themes:
        lines.append(f"- **{t.title}** — {t.why}")
    lines.append("")

    lines.append("### 8. Build a Watchlist")
    lines.append("| Symbol | Rationale | Catalyst |")
    lines.append("|---|---|---|")
    for w in b.watchlist:
        lines.append(f"| {w.symbol} | {w.rationale} | {w.catalyst} |")
    lines.append("")
    lines.append("*Not recommendations — candidates to study before the open.*")
    lines.append("")

    lines.append("### 9. Risk Assessment")
    for r in b.risks:
        lines.append(f"- {r}")
    lines.append("")

    lines.append("### 10. Weekly Mindset")
    lines.append(b.mindset)
    lines.append("")
    lines.append(f"**{b.prompt_question}**")
    lines.append("")
    return "\n".join(lines)


def _md_sector(symbol: str | None, pct: float | None) -> str:
    if symbol is None:
        return "—"
    return f"{symbol} {pct:+.2f}%" if pct is not None else symbol


def prep_history_table(rows: list[PrepSnapshotRow]) -> Table:
    """Saved Sunday Prep briefings as a week-over-week trend."""
    table = Table(title="Sunday Prep history", title_justify="left")
    table.add_column("Date")
    table.add_column("Week of")
    table.add_column("VIX", justify="right")
    table.add_column("Regime")
    table.add_column("Breadth", justify="right")
    table.add_column("Top sector")
    table.add_column("Worst sector")
    table.add_column("FOMC", justify="center")
    table.add_column("Earn", justify="right")
    for r in rows:
        vix = f"{r.vix:.2f}" if r.vix is not None else "—"
        breadth = f"{r.avg_futures_pct:+.2f}%" if r.avg_futures_pct is not None else "—"
        table.add_row(
            str(r.snapshot_date),
            f"{r.week_start:%b %d}",
            vix,
            r.vix_band.split(" — ")[0],
            breadth,
            _md_sector(r.top_sector, r.top_sector_pct),
            _md_sector(r.worst_sector, r.worst_sector_pct),
            "●" if r.fomc_week else "",
            str(r.earnings_count),
        )
    return table


def equity_daily_table(curve: EquityCurve, limit: int = 30) -> Table:
    """Day-over-day flow-adjusted P&L (contributions stripped out), newest first."""
    table = Table(title=f"Daily P&L — {curve.account_label}", title_justify="left")
    table.add_column("Date")
    table.add_column("Value", justify="right")
    table.add_column("Day +/-", justify="right")
    table.add_column("Day %", justify="right")
    # Skip the first point (no prior day to diff against); show the most recent `limit`.
    rows = [p for p in curve.points[1:]][-limit:]
    for p in reversed(rows):
        table.add_row(
            str(p.date),
            fmt_money(p.value),
            fmt_signed(p.day_pnl),
            _fmt_pct_signed(p.day_pnl_pct),
        )
    return table


def movers_table(rows: list[MoverRow], title: str) -> Table:
    """Owned + watched names ranked by move. Owned carry P&L; watch-only show price/day."""
    table = Table(title=title, title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("", style="dim")  # own / watch tag
    table.add_column("Price", justify="right")
    table.add_column("Day Δ%", justify="right")
    table.add_column("Day $", justify="right")
    table.add_column("30d", justify="right")
    table.add_column("Value", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("P&L%", justify="right")
    for r in rows:
        if r.owned and r.watched:
            tag = "own+watch"
        elif r.owned:
            tag = "own"
        else:
            tag = "watch"
        table.add_row(
            r.symbol,
            tag,
            fmt_money(r.price),
            fmt_signed_pct(r.day_pct),
            fmt_signed(r.day_change),
            trend_change(r.spark),
            fmt_money(r.value),
            fmt_signed(r.pl),
            heat_pct(r.pl_pct),
        )
    return table


def plans_pnl_table(statuses: list[PlanStatus]) -> Table:
    """Every contribution plan with its value, P&L, and lead/lag vs SPY — the
    at-a-glance 'which plans are winning' board."""
    table = Table(title="DCA plans — P&L", title_justify="left")
    table.add_column("Account", style="bold")
    table.add_column("Type")
    table.add_column("Strategy")
    table.add_column("Mo", justify="right")
    table.add_column("Invested", justify="right")
    table.add_column("Value", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("P&L%", justify="right")
    table.add_column("vs SPY", justify="right")
    for s in statuses:
        table.add_row(
            s.plan.account.name,
            "paper" if s.plan.is_paper else "real",
            s.plan.strategy_label,
            str(s.months_invested),
            fmt_money(s.invested),
            fmt_money(s.value),
            fmt_signed(s.pl),
            heat_pct(s.pl_pct),
            fmt_signed(s.vs_benchmark),
        )
    return table


def _score_bar(score: float) -> str:
    """Confidence as five blocks. Only meaningful *between* same-bar candidates."""
    filled = max(1, min(5, round(score * 5)))
    color = "green" if score >= 0.6 else "yellow" if score >= 0.35 else "dim"
    return f"[{color}]{'█' * filled}{'·' * (5 - filled)}[/{color}] {score:.2f}"


def engine_scan_renderables(result: ScanResult) -> list[RenderableType]:
    """One scan pass, narrated: what closed, what opened, what merely fired."""
    out: list[RenderableType] = []
    stamp = result.at.strftime("%Y-%m-%d %H:%M:%S")
    if result.mode == EngineMode.LIVE:
        mode = "live: order intents" if result.paper else "live: signals only (no intents)"
    else:
        mode = "paper fills" if result.paper else "signals only (no fills)"
    header = (
        f"[bold]engine scan[/bold]  {stamp}  ·  {result.scanned} symbols  ·  {mode}\n"
        f"open {result.open_positions}  ·  room for {result.capacity} more"
    )
    if result.auto_halt:
        header += f"\n[bold red]HALTED by the loss stop this pass[/bold red] — {result.auto_halt}"
    elif result.halted:
        header += f"\n[bold red]HALTED[/bold red] — {result.halt_reason}"
    out.append(Panel(header, expand=False, border_style="cyan"))

    if result.closed:
        table = Table(title="Closed", title_justify="left")
        table.add_column("Symbol", style="bold")
        table.add_column("Strategy")
        table.add_column("Rule")
        table.add_column("Qty", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("P&L", justify="right")
        table.add_column("R", justify="right")
        table.add_column("Why", style="dim")
        for fill in result.closed:
            table.add_row(
                fill.symbol,
                fill.strategy,
                fill.rule or "—",
                fmt_qty(fill.quantity),
                fmt_money(fill.price),
                fmt_signed(fill.pnl),
                f"{fill.r_multiple:+.2f}R" if fill.r_multiple is not None else "—",
                fill.reason,
            )
        out.append(table)

    if result.opened:
        table = Table(title="Opened", title_justify="left")
        table.add_column("Symbol", style="bold")
        table.add_column("Strategy")
        table.add_column("Qty", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("Why", style="dim")
        for fill in result.opened:
            table.add_row(
                fill.symbol,
                fill.strategy,
                fmt_qty(fill.quantity),
                fmt_money(fill.price),
                fill.reason,
            )
        out.append(table)

    if result.intents:
        out.append(engine_intents_table(result.intents, title="Order intents"))

    unacted = [s for s in result.signals if not s.acted]
    if unacted:
        table = Table(title="Signals not taken", title_justify="left")
        table.add_column("Symbol", style="bold")
        table.add_column("Strategy")
        table.add_column("Score", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("Why", style="dim")
        for signal in unacted:
            table.add_row(
                signal.symbol,
                signal.strategy,
                _score_bar(signal.score),
                fmt_money(signal.price),
                signal.reason,
            )
        out.append(table)

    if result.skipped:
        out.append(
            Panel(
                "\n".join(f"· {line}" for line in result.skipped),
                title="Skipped",
                title_align="left",
                border_style="yellow",
                expand=False,
            )
        )

    if result.quiet:
        out.append(
            Text(
                "Nothing fired. A quiet scan is the normal case — "
                "most days no rule's conditions line up.",
                style="dim",
            )
        )
    return out


def engine_intents_table(rows: list[OrderIntentRow], title: str = "Order intents") -> Table:
    """Orders a live engine decided to place. Ref price is what the scan saw — a
    fill, when one arrives, is the broker's and is shown beside it."""
    table = Table(title=title, title_justify="left")
    table.add_column("Created", style="dim")
    table.add_column("Side")
    table.add_column("Symbol", style="bold")
    table.add_column("Strategy")
    table.add_column("Qty", justify="right")
    table.add_column("Ref price", justify="right")
    table.add_column("Notional", justify="right")
    table.add_column("Status")
    table.add_column("Fill", justify="right")
    table.add_column("Why", style="dim")
    for row in rows:
        intent = row.intent
        side = "[green]buy[/green]" if intent.side == Side.BUY else "[red]sell[/red]"
        status = intent.status.value
        if intent.is_open:
            status = f"[yellow]{status}[/yellow]"
        # Stored free text (a manual close's --reason, a broker error): escaped, so
        # a bracket prints as typed instead of being read as markup.
        why = escape(intent.reason if intent.rule is None else f"{intent.rule}: {intent.reason}")
        if intent.error:
            why = f"{why} [red]({escape(intent.error)})[/red]"
        table.add_row(
            intent.created_at.strftime("%m-%d %H:%M"),
            side,
            row.instrument.symbol,
            intent.strategy,
            fmt_qty(intent.quantity),
            fmt_money(intent.ref_price),
            fmt_money(intent.notional),
            status,
            fmt_money(intent.fill_price) if intent.fill_price is not None else "—",
            why,
        )
    return table


def outbox_table(outbox: Outbox) -> Table:
    """Pending orders for an agent to place. The JSON form is the one to act on;
    this is for a person checking what is about to be asked of them."""
    table = Table(title=f"Outbox — {outbox.account}", title_justify="left")
    table.add_column("ID", justify="right", style="dim")
    table.add_column("Created", style="dim")
    table.add_column("Side")
    table.add_column("Symbol", style="bold")
    table.add_column("Qty", justify="right")
    table.add_column("Ref price", justify="right")
    table.add_column("Notional", justify="right")
    table.add_column("Expires")
    table.add_column("Why", style="dim")
    for order in outbox.orders:
        side = "[green]buy[/green]" if order.side == Side.BUY else "[red]sell[/red]"
        expires = order.expires_at.strftime("%H:%M")
        if order.late:
            expires = f"[yellow]{expires} late[/yellow]"
        why = escape(order.reason if order.rule is None else f"{order.rule}: {order.reason}")
        table.add_row(
            str(order.intent_id),
            order.created_at.strftime("%m-%d %H:%M"),
            side,
            order.symbol,
            order.quantity,
            fmt_money(order.ref_price),
            fmt_money(order.notional),
            expires,
            why,
        )
    return table


def engine_signals_table(rows: list[SignalRow]) -> Table:
    """Signal history: every entry the rules saw, taken or passed over."""
    table = Table(title="Engine signals", title_justify="left")
    table.add_column("Fired", style="dim")
    table.add_column("Symbol", style="bold")
    table.add_column("Strategy")
    table.add_column("Score", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("Taken", justify="center")
    table.add_column("Why", style="dim")
    for row in rows:
        table.add_row(
            row.signal.fired_at.strftime("%m-%d %H:%M"),
            row.instrument.symbol,
            row.signal.strategy,
            _score_bar(row.signal.score),
            fmt_money(row.signal.price),
            "[green]✓[/green]" if row.signal.acted else "[dim]·[/dim]",
            row.signal.reason,
        )
    return table


def r_gauge(
    entry: Decimal,
    price: Decimal | None,
    stop: Decimal,
    target: Decimal,
    width: int = 11,
) -> str:
    """Where a trade sits between the stop it dies at and the target it takes.

    R is the engine's unit of account and is otherwise invisible as a shape:
    reading a position means holding four numbers in your head and doing the
    arithmetic. The gauge answers "where am I in this trade" at a glance.

    The scale is the trade's own risk, so the entry mark does not sit in the
    middle — on a 2R trade it sits a third of the way along, and seeing that is
    the point. Colour tracks distance above the stop rather than the sign of
    P&L: a trade barely above its stop needs attention whether or not it happens
    to be green.

    Box-drawing only. `trend_change` avoids block glyphs deliberately because
    they render inconsistently across fonts, and the Rich tables already depend
    on box-drawing, so this adds no new risk.
    """
    span = target - stop
    if price is None or span <= 0:
        return "[dim]" + "─" * width + "[/dim]"

    def slot(value: Decimal) -> int:
        fraction = float((value - stop) / span)
        return max(0, min(width - 1, round(fraction * (width - 1))))

    # One R above the stop is the entry, so this is "how many R of cushion".
    risk = entry - stop
    cushion = float((price - stop) / risk) if risk > 0 else 0.0
    if cushion <= 0.25:
        colour = "bright_red"
    elif cushion <= 0.5:
        colour = "red"
    elif cushion < 1.0:
        colour = "yellow"
    elif cushion < 2.0:
        colour = "green"
    else:
        colour = "bright_green"

    track = ["─"] * width
    track[slot(entry)] = "┼"
    cells = [f"[dim]{c}[/dim]" for c in track]

    # Outside the range is a real state — gapped through the stop, or past the
    # target between scans. Clamp the marker but say so, rather than drawing it
    # somewhere it is not.
    if price < stop:
        cells[0] = f"[{colour}]◀[/{colour}]"
    elif price > target:
        cells[width - 1] = f"[{colour}]▶[/{colour}]"
    else:
        cells[slot(price)] = f"[{colour}]●[/{colour}]"
    return "[dim]├[/dim]" + "".join(cells) + "[dim]┤[/dim]"


def _effective_stop(row: PositionRow) -> str:
    """The stop actually in force. An arrow marks the bars where the chandelier
    stop has overtaken the initial one — the trade can no longer give it all back."""
    initial = row.position.stop_price
    if row.stop_in_force > initial:
        return f"[green]↑{MONEY.format(row.stop_in_force)}[/green]"
    return fmt_money(initial)


def engine_positions_table(
    rows: list[PositionRow],
    title: str,
    show_exit: bool = False,
    max_positions: int | None = None,
    terminal_width: int | None = None,
) -> Table:
    """Open trades with live P&L and where the stop currently sits.

    `Opened` carries the time, not just the date: a day engine takes every entry
    intraday and must be flat by the bell, so the clock is the interesting part.
    The caption answers "is the book full?" — the fact that decides whether any
    new signal can be acted on at all, and previously only visible by counting
    rows by hand.
    """
    table = Table(title=title, title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Strategy")
    table.add_column("Opened", style="dim")
    table.add_column("Qty", justify="right")
    table.add_column("Entry", justify="right")
    table.add_column("Now", justify="right")
    table.add_column("Stop", justify="right")
    # Next to the stop it is derived from. Equal dollars committed do not mean
    # equal dollars risked, and this is the column where that becomes visible.
    table.add_column("Risk", justify="right")
    table.add_column("Target", justify="right")
    table.add_column("Bars", justify="right")
    table.add_column("P&L", justify="right")
    table.add_column("R", justify="right")
    # The gauge is the first thing to go when space runs short: it is a second
    # reading of numbers already in the row, and a truncated table loses data
    # silently, which is worse than losing decoration.
    show_gauge = terminal_width is None or terminal_width >= 160
    if show_gauge:
        table.add_column("stop → target", justify="center")
    if show_exit:
        table.add_column("Exit", style="dim")
    for row in rows:
        position, mark = row.position, row.mark
        r = position.r_multiple_at(mark)
        cells = [
            row.instrument.symbol,
            position.strategy,
            position.opened_at.strftime("%m-%d %H:%M"),
            fmt_qty(position.quantity),
            fmt_money(position.entry_price),
            fmt_money(mark),
            _effective_stop(row),
            fmt_money(row.risk_at_stop),
            fmt_money(position.target_price),
            str(position.bars_held),
            fmt_signed(position.pnl_at(mark)),
            f"{r:+.2f}R" if r is not None else "—",
        ]
        if show_gauge:
            cells.append(
                r_gauge(
                    position.entry_price,
                    mark,
                    # The stop actually in force, so the gauge shows the risk
                    # being run now rather than the one signed up for at entry.
                    max(position.stop_price, row.trail_stop),
                    position.target_price,
                )
            )
        if show_exit:
            cells.append(
                escape(position.exit_reason or "")
                if position.status == PositionStatus.CLOSED
                else "[green]open[/green]"
            )
        table.add_row(*cells)

    open_rows = [r for r in rows if r.position.status != PositionStatus.CLOSED]
    if open_rows:
        committed = sum((r.position.cost for r in open_rows), Decimal(0))
        pnl = sum((r.position.pnl_at(r.mark) or Decimal(0) for r in open_rows), Decimal(0))
        # Engine slots only; human slots (SB-1742) are counted beside them.
        engine_open = sum(1 for r in open_rows if not is_human(r.position.strategy))
        humans = len(open_rows) - engine_open
        held = (
            f"{engine_open} of {max_positions} open" if max_positions else f"{engine_open} open"
        ) + (f" + {humans} human" if humans else "")
        parts = [held]
        if max_positions is not None:
            room = max_positions - engine_open
            parts.append(
                "no capacity — nothing new can be taken" if room <= 0 else f"room for {room}"
            )
        parts.append(f"{fmt_money(committed)} committed")
        risk = sum((r.risk_at_stop or Decimal(0) for r in open_rows), Decimal(0))
        parts.append(f"{fmt_money(risk)} at risk")
        parts.append(f"{fmt_signed(pnl)} unrealized")
        table.caption = "  ·  ".join(parts)
        table.caption_justify = "left"
    return table


def engine_positions_summary(rows: list[PositionRow], max_positions: int | None) -> RenderableType:
    """The open book at a glance: slots, money in it, and the trades to watch —
    the leader and laggard in R, and whichever sits nearest its stop or target."""
    open_rows = [r for r in rows if r.position.status != PositionStatus.CLOSED]
    if not open_rows:
        return Text("")
    committed = sum((r.position.cost for r in open_rows), Decimal(0))
    pnl = sum((r.position.pnl_at(r.mark) or Decimal(0) for r in open_rows), Decimal(0))
    risk = sum((r.risk_at_stop or Decimal(0) for r in open_rows), Decimal(0))
    # Engine slots only; human slots (SB-1742) are counted beside them.
    engine_open = sum(1 for r in open_rows if not is_human(r.position.strategy))
    humans = len(open_rows) - engine_open
    slots = max_positions or max(engine_open, 1)
    full = engine_open >= slots
    color = "yellow" if full else "cyan"
    color_pnl, arrow = tone(pnl)
    top = hero(
        "Open book",
        [
            Text.from_markup(
                f"[dim]slots[/dim] {gauge(engine_open / slots, slots, color)} "
                f"[{color}]{engine_open}/{slots}[/{color}]"
                + (
                    "  [yellow]full[/yellow]"
                    if full
                    else f"  [dim]room for {slots - engine_open}[/dim]"
                )
                + (f"  [cyan]+ {humans} human[/cyan]" if humans else "")
            ),
            Text.from_markup(
                f"[dim]committed[/dim] {fmt_money(committed)}   [dim]unrealized[/dim] "
                f"[{color_pnl}]{arrow} {fmt_signed(pnl)}[/{color_pnl}]   "
                f"[dim]at risk[/dim] {fmt_money(risk)}"
            ),
        ],
        border=color_pnl,
    )

    def r_of(row: PositionRow) -> Decimal | None:
        return row.position.r_multiple_at(row.mark)

    def line(icon: str, row: PositionRow) -> Row:
        r = r_of(row)
        return (
            f"{icon} [bold]{row.instrument.symbol}[/bold]",
            f"{fmt_r(r)} {fmt_signed(row.position.pnl_at(row.mark))}",
        )

    by_r = sorted((r for r in open_rows if r_of(r) is not None), key=lambda r: r_of(r) or 0)
    leaders: list[Row] = []
    if by_r:
        leaders.append(line("🏆", by_r[-1]))
        if len(by_r) > 1:
            leaders.append(line("💀", by_r[0]))

    def gap(row: PositionRow, level: Decimal) -> Decimal | None:
        if row.mark is None or row.mark == 0:
            return None
        return (row.mark - level) / row.mark * 100

    watch: list[Row] = []
    near_stop = min(
        (r for r in open_rows if gap(r, r.stop_in_force) is not None),
        key=lambda r: gap(r, r.stop_in_force) or 0,
        default=None,
    )
    if near_stop is not None:
        d = gap(near_stop, near_stop.stop_in_force) or Decimal(0)
        c = severity(max(Decimal(0), 10 - d), 5, 8)
        watch.append((f"🛑 {near_stop.instrument.symbol}", f"[{c}]{d:.1f}% above stop[/{c}]"))
    near_target = min(
        (r for r in open_rows if gap(r, r.position.target_price) is not None),
        key=lambda r: -(gap(r, r.position.target_price) or 0),
        default=None,
    )
    if near_target is not None:
        d = -(gap(near_target, near_target.position.target_price) or Decimal(0))
        watch.append((f"🎯 {near_target.instrument.symbol}", f"[green]{d:.1f}% to target[/green]"))
    return dashboard(
        top, ("🏁 Leader / laggard", leaders, "magenta"), ("👀 Watch", watch, "yellow")
    )


def live_report_renderables(report: LiveReport, label: str) -> list[RenderableType]:
    """`trd engine live-report` in the terminal: the account hero, one card per
    position (stop → target gauge), and the day's activity. The Telegram
    message is the same report as HTML."""
    day = report.day
    lines: list[RenderableType | None] = []
    if day.live_worth is not None and day.capital is not None:
        lines.append(change_line(day.capital, day.live_worth, start_label="capital"))
    change, pct = report.today_change, report.today_change_pct
    if change is not None:
        c, arrow = tone(change)
        lines.append(
            Text.from_markup(
                f"[dim]today[/dim] [{c}]{arrow} {fmt_signed(change)}"
                + (f"  ({pct:+.2f}%)" if pct is not None else "")
                + f"[/{c}]"
            )
        )
    if report.temperature is not None:
        lines.append(Text(report.temperature.line(), style="dim"))
    if day.marks_are_stale:
        lines.append(Text.from_markup(f"[red]⚠ stale marks — as of {day.marked_at}[/red]"))
    if day.halted:
        lines.append(
            Text.from_markup(f"[bold red]HALTED[/bold red] [red]{day.halt_reason or ''}[/red]")
        )
    border = "red" if day.halted else tone(day.net)[0]
    top = hero(label, lines, border=border, subtitle=f"{report.on:%a %b %d}")

    account: list[Row] = [
        ("realized", fmt_signed(day.realized_all)),
        ("unrealized", fmt_signed(day.unrealized)),
        ("at risk", fmt_money(day.risk_at_stop)),
    ]
    if day.cash_settled is not None:
        account.append(("settled", fmt_money(day.cash_settled)))
    if day.cash_unsettled is not None:
        account.append(("unsettled", fmt_money(day.cash_unsettled)))
    if day.cash_bridge:
        account.append(
            (
                "bridge",
                f"{fmt_money(day.cash_bridge)} [dim]({fmt_money(day.cash_bridged)} used)[/dim]",
            )
        )
    if day.cash_next_settle is not None and day.cash_unsettled:
        account.append(
            ("next settles", f"{fmt_money(day.cash_next_amount)} {day.cash_next_settle}")
        )
    if day.cash_buying_power is not None:
        account.append(("buying power", f"[bold]{fmt_cash_floor(day.cash_buying_power)}[/bold]"))
    if day.cash_block is not None:
        account.append(("[yellow]short[/yellow]", f"[yellow]{day.cash_block.line()}[/yellow]"))
    if day.cash_refused_today:
        account.append(("passed for cash", ", ".join(r.symbol for r in day.cash_refused_today[:5])))
    if day.open_intents or day.awaiting_approval:
        account.append(("orders", f"{day.open_intents} open · {day.awaiting_approval} to approve"))

    activity: list[Row] = []
    for o in report.opened_today:
        activity.append(
            (f"🟢 bought {o.symbol}", f"{fmt_qty(o.quantity)} @ {fmt_money(o.entry_price)}")
        )
    for closed in report.closed_today:
        t = closed.trade
        activity.append(
            (
                f"{'✅' if t.pnl >= 0 else '🔴'} sold {t.symbol}",
                f"{fmt_signed(t.pnl)} {fmt_r(t.r_multiple)}",
            )
        )
    for u in report.unfilled_today:
        activity.append((f"⚪ {u.side.value} {u.symbol}", f"[dim]{u.status.value}[/dim]"))

    position_cards: list[tuple[str, list[Row], str]] = []
    for p in sorted(report.positions, key=lambda p: -(p.unrealized_pct or Decimal(-999))):
        rows: list[Row] = [
            ("P&L", f"{fmt_signed(p.unrealized)} {fmt_signed_pct(p.unrealized_pct)}"),
            ("R", fmt_r(p.r_now)),
            ("today", fmt_signed_pct(p.day_change_pct)),
            ("", r_gauge(p.entry_price, p.mark, p.stop_in_force, p.target)),
            (
                "stop" + (" ↑" if p.trailing else ""),
                f"{fmt_money(p.stop_in_force)} [dim]{p.stop_distance_pct or 0:.1f}% below[/dim]",
            ),
            ("target", f"{fmt_money(p.target)} [dim]{p.target_distance_pct or 0:.1f}% above[/dim]"),
        ]
        color = "green" if (p.unrealized or 0) >= 0 else "red"
        position_cards.append((f"{p.symbol} · {p.strategy}", rows, color))

    out: list[RenderableType] = [
        dashboard(top, ("💵 Account", account, "cyan"), ("📋 Today", activity, "yellow"))
    ]
    if position_cards:
        out.append(cards(*position_cards))
    return out


def fmt_cash_floor(value: Decimal | None) -> str:
    """Buying power floored to the cent: $19.9993 must not print as $20.00 over a
    slot it cannot fill (SB-1628)."""
    if value is None:
        return "—"
    return fmt_money(value.quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def fmt_r(value: Decimal | None) -> str:
    """An R-multiple, coloured by sign. The engine's own unit, so it appears
    everywhere a number is compared across differently sized trades."""
    if value is None:
        return "—"
    colour = "green" if value >= 0 else "red"
    return f"[{colour}]{value:+.2f}R[/]"


def engine_report_table(stats: list[StrategyStat]) -> Table:
    """The scorecard the dry run exists to produce. Read expectancy first: a 40%
    win rate with +0.5R expectancy beats a 70% win rate that gives it all back."""
    table = Table(title="Strategy scorecard — closed trades", title_justify="left")
    table.add_column("Strategy", style="bold")
    table.add_column("Trades", justify="right")
    table.add_column("Open", justify="right")
    table.add_column("Win%", justify="right")
    table.add_column("W/L", justify="right")
    table.add_column("Avg win", justify="right")
    table.add_column("Avg loss", justify="right")
    table.add_column("Expectancy", justify="right")
    table.add_column("P&L", justify="right")
    for stat in stats:
        expectancy = (
            f"[{'green' if stat.expectancy_r >= 0 else 'red'}]{stat.expectancy_r:+.2f}R[/]"
            if stat.expectancy_r is not None
            else "—"
        )
        table.add_row(
            stat.strategy,
            str(stat.trades),
            str(stat.open_trades),
            f"{stat.win_rate:.0f}%" if stat.win_rate is not None else "—",
            f"{stat.wins}/{stat.losses}",
            fmt_signed_pct(stat.avg_win_pct),
            fmt_signed_pct(stat.avg_loss_pct),
            expectancy,
            fmt_signed(stat.total_pnl),
        )
    return table


def engine_strategies_table(timeframe: str = DAILY) -> Table:
    """What each rule looks for, in plain English.

    Warmup is shown as the two series it actually needs. On a swing engine that
    collapses to one number; on a 5-minute engine "200d + 1561" is the honest
    statement — the trend filter reads 200 daily bars, the trigger reads 1561
    five-minute ones — where a single bar count would have to be either wrong
    about the trend or impossible to satisfy.
    """
    table = Table(title="Entry strategies", title_justify="left")
    table.add_column("Key", style="bold")
    table.add_column("Name")
    table.add_column("Warm-up", justify="right")
    table.add_column("Looks for", style="dim")
    for key in sorted(STRATEGIES):
        strategy = STRATEGIES[key]
        bars = strategy.warmup_bars(timeframe)
        daily = strategy.warmup_daily(timeframe)
        table.add_row(
            key,
            strategy.name,
            f"{daily}d + {bars}" if daily else str(bars),
            strategy.description,
        )
    return table


def engine_exits_table(params: dict[str, float] | None = None, timeframe: str = DAILY) -> Table:
    """Exit rules in the order they are checked, with the live parameters.

    Session-denominated params are shown resolved to this engine's bars as well as
    in sessions. On a swing engine the two are the same number and the suffix is
    omitted; on a 5-minute engine "10 sessions" is 780 bars, and a reader who
    cannot see that has no way to tell whether the rule can ever fire before the
    bell does.
    """
    table = Table(title="Exit rules (checked in this order)", title_justify="left")
    table.add_column("#", justify="right", style="dim")
    table.add_column("Key", style="bold")
    table.add_column("Name")
    table.add_column("How it works", style="dim")
    for i, rule in enumerate(EXIT_RULES, start=1):
        table.add_row(str(i), rule.key, rule.name, rule.description)
    if params:
        parts = []
        for key, value in sorted(params.items()):
            if key.endswith("_sessions") and timeframe != DAILY:
                parts.append(f"{key}={value:g} ({sessions_to_bars(timeframe, value)} bars)")
            else:
                parts.append(f"{key}={value:g}")
        table.caption = "  ".join(parts)
        table.caption_justify = "left"
    return table


def _r(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.3f}" if signed else f"{value:.3f}"


def sweep_renderables(result: SweepResult) -> list[RenderableType]:
    """One row per knob value against the baseline, with the two checks that
    decide whether a row means anything printed beside it."""

    def r(value: float | None) -> str:
        return f"{value:+.3f}" if value is not None else "—"

    table = Table(title=f"sweep {result.start} → {result.end}  ·  halves split at {result.split}")
    table.add_column("row")
    for name in ("trades", "exp R", "± se", "Δ", "t", "max DD", "capture", "1st half", "2nd half"):
        table.add_column(name, justify="right")
    table.add_column("")

    def add(row: SweepRow, style: str | None = None) -> None:
        t = row.diff_t
        verdict = (
            "[bold green]✓[/bold green]"
            if row.significant and (row.diff_r or 0) > 0
            else "[bold red]✗[/bold red]"
            if row.significant
            else "[yellow]halves disagree[/yellow]"
            if row.halves_disagree
            else ""
        )
        table.add_row(
            row.label,
            str(row.trades),
            r(row.expectancy_r),
            f"{row.se_r:.3f}" if row.se_r is not None else "—",
            r(row.diff_r) if row.diff_r is not None else "",
            f"{t:+.1f}" if t is not None else "",
            f"{row.max_drawdown_pct:.1f}%",
            f"{row.capture * 100:.0f}%" if row.capture is not None else "—",
            r(row.first_half_r),
            r(row.second_half_r),
            verdict,
            style=style,
        )

    add(result.baseline, style="bold")
    for row in result.rows:
        add(row)
    return [table, Text(result.caveat, style="dim")]


def activity_import_renderables(plan: ImportPlan) -> list[RenderableType]:
    """An activity import: what it adds, the FEES (always, even when nothing is
    new — they are the line a managed account most needs seen), then the
    positions reconciliation."""
    name = f"{plan.display_name} ({plan.account})" if plan.display_name else plan.account
    mode = (
        "[yellow]DRY RUN — nothing written[/yellow]" if plan.dry_run else "[green]imported[/green]"
    )
    span = f"{plan.first_date} → {plan.last_date}" if plan.first_date else "no rows"
    out: list[RenderableType] = [
        Text.from_markup(
            f"[bold]Activity import → {name}[/bold]  {mode}"
            + ("  [dim](new account)[/dim]" if plan.create_account else "")
        ),
        Text(
            f"{plan.rows} rows, {span} · {plan.new_writes} new · "
            f"{plan.already_imported} already imported"
        ),
    ]
    if plan.counts:
        counts = Table(title="New writes by kind", title_justify="left")
        counts.add_column("Kind")
        counts.add_column("Count", justify="right")
        for kind, n in plan.counts.items():
            counts.add_row(kind, str(n))
        out.append(counts)

    fees = Table(title="ADVISORY FEES in this file", title_justify="left")
    fees.add_column("Date")
    fees.add_column("Fee", justify="right")
    fees.add_column("")
    for fee in plan.fees:
        fees.add_row(
            f"{fee.on}",
            f"[bold red]{fmt_money(fee.amount)}[/bold red]",
            "already imported" if fee.already_imported else "new",
        )
    fees.add_section()
    fees.add_row("Total", f"[bold red]{fmt_money(plan.fees_total)}[/bold red]", "")
    out.append(fees if plan.fees else Text("No advisory fees in this file."))

    opening = [w for w in plan.writes if w.line is None and not w.already_imported]
    if opening:
        table = Table(title="Opening balance (seeded the day before)", title_justify="left")
        table.add_column("Kind")
        table.add_column("Symbol")
        table.add_column("Quantity", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("Amount", justify="right")
        for w in opening:
            table.add_row(
                w.kind,
                w.symbol or "",
                f"{w.quantity.normalize():f}" if w.quantity is not None else "",
                fmt_money(w.price) if w.price is not None else "",
                fmt_money(w.amount),
            )
        out.append(table)

    check = plan.positions
    if check is not None:
        title = "Positions check" + (" (projected: DB + this plan)" if check.projected else "")
        table = Table(title=title, title_justify="left")
        table.add_column("Symbol")
        table.add_column("trd", justify="right")
        table.add_column("Broker", justify="right")
        table.add_column("Diff", justify="right")
        for r in check.rows:
            bad = r.symbol in check.mismatched
            diff = f"{r.diff.normalize():f}"
            table.add_row(
                r.symbol,
                f"{r.trd.normalize():f}",
                f"{r.broker.normalize():f}",
                f"[red]{diff}[/red]" if bad else diff,
            )
        table.add_section()
        cash = f"{fmt_money(check.cash_trd - check.cash_broker)}"
        table.add_row(
            "cash",
            fmt_money(check.cash_trd),
            fmt_money(check.cash_broker),
            cash if check.cash_ok else f"[red]{cash}[/red]",
        )
        out.append(table)
        out.append(
            Text.from_markup(
                "[green]positions match[/green]"
                if check.ok
                else "[red]positions DO NOT match — exit 1[/red]"
            )
        )
        if check.note:
            out.append(Text(check.note, style="dim"))
    for warning in plan.warnings:
        out.append(Text.from_markup(f"[yellow]warning:[/yellow] {warning}"))
    if plan.refused:
        out.append(Text("The real import would be REFUSED:", style="bold red"))
        out.append(Text(plan.refused, style="red"))
    return out


def replay_match_renderables(result: ReplayMatchResult) -> list[RenderableType]:
    """How far the replay sits from the live book, split into named parts that
    sum to the gap. The parts are the point; the headline is only their total."""

    def mean(value: float | None) -> str:
        return f"{value:+.3f}R" if value is not None else "—"

    header = (
        f"[bold]replay match[/bold]  {result.start} → {result.end}  ·  {result.timeframe}"
        f"  ·  fill: {result.fill}\n"
        f"live {result.live_trades} trades at {mean(result.live_expectancy_r)}  ·  "
        f"replay {result.replay_trades} at {mean(result.replay_expectancy_r)}  ·  "
        f"{result.matched} matched (same name, same session)"
        + (
            f"\nmatched entries: live landed a median "
            f"{result.entry_offset_minutes_median:+.1f} min after the replay's bar; same "
            f"strategy {result.same_strategy_pct:.0f}%, same exit rule "
            f"{result.same_exit_rule_pct:.0f}%"
            if result.entry_offset_minutes_median is not None
            and result.same_strategy_pct is not None
            and result.same_exit_rule_pct is not None
            else ""
        )
    )
    table = Table(title=f"where the {result.gap_total_r:+.2f}R total gap comes from")
    table.add_column("part")
    table.add_column("trades", justify="right")
    table.add_column("total R", justify="right")
    table.add_column("per trade", justify="right")
    for part in result.parts:
        table.add_row(part.label, str(part.trades), f"{part.total_r:+.2f}", mean(part.mean_r))
    table.add_row("[dim]residual (must be 0)[/dim]", "", f"[dim]{result.residual_r:+.2f}[/dim]", "")
    unmatched = "  ·  ".join(
        f"{side}: " + ", ".join(f"{k} {v}" for k, v in counts.items())
        for side, counts in (
            ("live only", result.live_only_by_strategy),
            ("replay only", result.replay_only_by_strategy),
        )
        if counts
    )
    out: list[RenderableType] = [Panel(header, expand=False, border_style="cyan"), table]
    if unmatched:
        out.append(Text(unmatched))
    if result.excluded:
        out.append(
            Text(
                "left out: " + ", ".join(f"{n} {why}" for why, n in result.excluded.items()),
                style="dim",
            )
        )
    out.append(Text(result.caveat, style="dim"))
    return out


def exit_whatif_renderables(result: WhatIfResult) -> list[RenderableType]:
    """The exit what-if: one row per arm, paired difference against the baseline
    replay last, because that column is the only one a decision reads."""
    window = (
        f"{result.start or 'first'} → {result.end or 'last'}"
        if result.start or result.end
        else "every closed trade"
    )
    excluded = ", ".join(f"{n} {why}" for why, n in result.excluded.items())
    header = (
        f"[bold]exit what-if[/bold]  {window}  ·  {result.trades} live entries  ·  "
        f"{result.timeframe}  ·  fill: {result.fill}"
        + (f"\nleft out: {excluded}" if excluded else "")
        + (
            f"\nreplay error: the baseline replay sits {_r(result.replay_gap_r)}R from what "
            "the trades really booked"
            + (
                f"; same exit rule on {result.replay_same_rule_pct:.0f}% of trades that "
                "recorded one"
                if result.replay_same_rule_pct is not None
                else ""
            )
            if result.replay_gap_r is not None
            else ""
        )
    )
    table = Table(title="exits replayed on the live entries — R is the live trade's R")
    table.add_column("arm")
    for name in ("exp R", "± se", "win %", "capture", "Δ vs base", "± se", "t", "changed"):
        table.add_column(name, justify="right")
    table.add_column("exits")

    def row(arm: WhatIfArm, style: str | None = None) -> None:
        t = arm.diff_t
        verdict = "" if t is None else ("bold green" if t >= 2 else "bold red" if t <= -2 else "")
        table.add_row(
            arm.label,
            _r(arm.expectancy_r),
            _r(arm.se_r, signed=False),
            f"{arm.win_rate:.0f}" if arm.win_rate is not None else "—",
            f"{arm.capture * 100:.0f}%" if arm.capture is not None else "—",
            Text(_r(arm.diff_r), style=verdict) if arm.diff_r is not None else "",
            _r(arm.diff_se, signed=False) if arm.diff_se is not None else "",
            f"{t:+.1f}" if t is not None else "",
            str(arm.changed) if arm.changed is not None else "",
            " ".join(f"{k} {v}" for k, v in arm.rules.items()),
            style=style,
        )

    row(result.actual, style="dim")
    row(result.baseline, style="bold")
    for arm in result.variants:
        row(arm)
    return [
        Panel(header, expand=False, border_style="cyan"),
        table,
        Text(
            "Δ is variant minus baseline on the same trades (paired). |t| ≥ 2 is the bar "
            "for a live change; anything under it is noise whatever its sign. " + result.caveat,
            style="dim",
        ),
    ]


def engine_backtest_renderables(
    result: EngineBacktestResult, width: int | None = None
) -> list[RenderableType]:
    """A backtest run: the headline, the same scorecard the live report uses
    (that sameness is the point — one scale for both), and the caveat, which is
    not decoration: the number is an upper bound."""
    out: list[RenderableType] = []
    ret = result.total_return_pct
    header = (
        f"[bold]engine backtest[/bold]  {result.start} → {result.end}  ·  "
        f"{len(result.symbols)} symbols  ·  fill: {result.fill}\n"
        f"{len(result.trades)} closed trades  ·  {result.open_at_end} still open  ·  "
        + (
            f"earnings blackout {result.earnings_blackout_days}d "
            f"({result.blackout_blocked} signals blocked)"
            if result.earnings_blackout_days
            else "earnings blackout off"
        )
        + f"\nequity {fmt_money(result.start_value)} → {fmt_money(result.end_value)}"
        + (f" ({ret:+.1f}%)" if ret is not None else "")
        + f"  ·  max drawdown {result.max_drawdown_pct:.1f}%"
        + (
            f"\ncapture {result.capture * 100:.0f}% — booked R / offered R, pooled"
            if result.capture is not None
            else ""
        )
        + (
            "\noverrides: " + ", ".join(f"{k}={v:g}" for k, v in sorted(result.overrides.items()))
            if result.overrides
            else ""
        )
        # Only when it happened. Silence means the rules never argued with
        # themselves, and a permanent "0 passed over" would be noise.
        + (
            f"\n{result.reentry_blocked} signal(s) passed over: an exit had closed "
            "that name on the same bar"
            if result.reentry_blocked
            else ""
        )
        + (
            f"\nT+1 settlement on: {result.cash_blocked} entr"
            f"{'y' if result.cash_blocked == 1 else 'ies'} skipped waiting for proceeds "
            "to settle" + (f" (bridge {fmt_money(result.bridge)})" if result.bridge else "")
            if result.settlement
            else ""
        )
        + (
            f"\npyramiding: up to {result.max_per_symbol} positions per name — "
            f"{result.pyramided} entr{'y' if result.pyramided == 1 else 'ies'} "
            "into a name already held"
            if result.max_per_symbol > 1
            else ""
        )
        + (
            f"\nyoung-listing slice: entries only in the first {result.young_sessions} "
            f"sessions of {len(result.young_names)} names that listed inside the stored "
            f"history — n = {len(result.trades)} closed"
            if result.young_sessions
            else ""
        )
    )
    out.append(Panel(header, expand=False, border_style="cyan"))
    if result.equity:
        # The shape matters as much as the endpoint: two runs can finish at the
        # same number, one climbing steadily and the other lurching through
        # drawdowns nobody would have held through.
        out.append(
            line_chart(
                [float(p.value) for p in result.equity],
                str(result.start),
                str(result.end),
                width=width or 64,
                baseline=float(result.start_value),
            )
        )
        out.append(Text(""))
    if result.stats:
        out.append(engine_report_table(result.stats))
    else:
        out.append(Text("No completed trades in this window.", style="dim"))
    if len(result.windows) > 1:
        out.append(engine_backtest_windows_table(result))
    for note in result.skipped:
        out.append(Text(f"  {note}", style="dim"))
    if result.young_sessions:
        listed = ", ".join(f"{s} {d:%Y-%m}" for s, d in result.young_names)
        out.append(Text(f"  slice: {listed or 'no name listed inside the history'}", style="dim"))
        out.append(Panel(YOUNG_CAVEAT, border_style="yellow", title="Slice", title_align="left"))
    out.append(Panel(result.caveat, border_style="yellow", title="Caveat", title_align="left"))
    return out


def engine_backtest_windows_table(result: EngineBacktestResult) -> Table:
    """Expectancy by trailing window — the drift detector. Read across a row: a
    durable edge holds its grade in every column; a grade that fades toward the
    recent windows was earned in a market that may be gone. Cells under 30
    trades are dimmed: that is a vibe, not a measurement."""
    table = Table(title="Expectancy by window — does the edge still show up?", title_justify="left")
    table.add_column("Strategy", style="bold")
    for window in result.windows:
        table.add_column(window.label, justify="right")
    for key in sorted(result.strategies):
        cells = [key]
        for window in result.windows:
            stat = next((s for s in window.stats if s.strategy == key), None)
            if stat is None or stat.trades == 0 or stat.expectancy_r is None:
                cells.append("[dim]—[/dim]")
                continue
            grade = f"{stat.expectancy_r:+.2f}R ({stat.trades})"
            cells.append(f"[dim]{grade}[/dim]" if stat.trades < 30 else grade)
        table.add_row(*cells)
    table.caption = "trade counts in parentheses; dim = under 30 trades, read as noise"
    table.caption_justify = "left"
    return table


def engine_cash_renderables(cash: CashLedger | None) -> list[RenderableType]:
    """The settled-cash ledger: what may be spent now, and when the rest lands."""
    if cash is None:
        return [
            Text(
                "Cash ledger off — capacity is the slot count alone. "
                "'trd engine cash --set AMOUNT' turns it on.",
                style="dim",
            )
        ]
    table = Table(title="Cash (T+1)", title_justify="left", show_header=False, box=None)
    table.add_column(style="dim")
    table.add_column(justify="right")
    table.add_row("capital", fmt_money(cash.capital))
    table.add_row("[bold]settled[/bold]", f"[bold]{fmt_money(cash.settled)}[/bold]")
    table.add_row("unsettled", fmt_money(cash.unsettled))
    for when, amount in cash.pending:
        table.add_row(f"  settles {when}", fmt_money(amount))
    if cash.bridge > 0:
        table.add_row("bridge", fmt_money(cash.bridge))
        table.add_row("  in use", fmt_money(cash.bridged))
        table.add_row(
            "[bold]buying power[/bold]", f"[bold]{fmt_cash_floor(cash.buying_power)}[/bold]"
        )
        note = (
            "Buying power is settled cash plus the bridge's share of proceeds still "
            "settling: spare broker cash fronts a refill, and the next settle pays it "
            "back. The broker's own buying power is the authority — 'trd learn settlement'."
        )
    else:
        note = (
            "Settled is buying power. Sale proceeds settle one business day after the "
            "trade and cannot fund an entry before then — 'trd learn settlement'."
        )
    return [table, Text(note, style="dim")]


def _status_dashboard(status: EngineStatus, mode: str, trading: str) -> RenderableType:
    """The engine at a glance: what it is, how full, how it's doing, the
    market's temperature and when it last ran — then the book in cards."""
    live = status.mode == EngineMode.LIVE
    filled = status.open_positions / status.max_positions if status.max_positions else 0.0
    slot_color = "yellow" if status.capacity == 0 else "cyan"
    lines: list[RenderableType | None] = [
        Text.from_markup(f"{trading}  [dim]·  {mode}[/dim]"),
        Text.from_markup(
            f"[dim]slots[/dim] {gauge(filled, status.max_positions or 1, slot_color)} "
            f"[{slot_color}]{status.open_positions}/{status.max_positions}[/{slot_color}]"
            + (
                "  [yellow]full[/yellow]"
                if status.capacity == 0
                else f"  [dim]room for {status.capacity}[/dim]"
            )
            + f"   [dim]net[/dim] [{tone(status.net_pnl)[0]}]{tone(status.net_pnl)[1]} "
            f"{fmt_signed(status.net_pnl)}[/{tone(status.net_pnl)[0]}]"
        ),
    ]
    if status.temperature is not None:
        lines.append(Text(status.temperature.line(), style="dim"))
    if status.cash_block is not None:
        lines.append(Text(f"⚠ {status.cash_block.line()}", style="yellow"))
    if status.last_scan is None:
        lines.append(Text.from_markup("[yellow]⚠ never scanned — run 'trd engine scan'[/yellow]"))
    else:
        lines.append(
            Text.from_markup(
                f"[dim]last scan {status.last_scan:%Y-%m-%d %H:%M:%S} · "
                f"{status.scans_today} today · build {status.build}[/dim]"
            )
        )
    lines.append(Text(f"{status.db_path} · duckdb {status.duckdb_version}", style="dim"))
    if status.duckdb_written_by not in (None, status.duckdb_version):
        lines.append(
            Text(
                f"⚠ this home is written by duckdb {status.duckdb_written_by}: "
                "this trd may read it, not write it",
                style="yellow",
            )
        )
    border = "red" if status.halted or status.config_refused else ("bold red" if live else "cyan")
    top = hero(status.account, lines, border=border, subtitle="💵 live" if live else "paper")

    pnl: list[Row] = [
        (
            "realized",
            fmt_signed(status.realized)
            + (f" [dim]({status.closed_trades} closed)[/dim]" if status.closed_trades else ""),
        )
    ]
    if not status.open_positions:
        mark = ""
    elif status.marks_are_stale:
        mark = f" [red]STALE{' ' + str(status.marked_at) if status.marked_at else ''}[/red]"
    else:
        mark = f" [dim]{status.marked_at or ''}[/dim]"
    pnl.append(("unrealized", fmt_signed(status.unrealized) + mark))
    pnl.append(("[bold]net[/bold]", f"[bold]{fmt_signed(status.net_pnl)}[/bold]"))

    book: list[Row] = [("committed", fmt_money(status.committed))]
    if status.committed > 0:
        share = float(status.risk_at_stop / status.committed)
        color = severity(share * 100, 10, 20)
        book.append(
            (
                "at risk",
                f"{fmt_money(status.risk_at_stop)} {gauge(share * 5, 8, color)} "
                f"[{color}]{share * 100:.0f}%[/{color}] [dim]of committed[/dim]",
            )
        )
    else:
        book.append(("at risk", fmt_money(status.risk_at_stop)))
    if status.max_entries_per_day > 0:
        left = max(0, status.max_entries_per_day - status.entries_today)
        book.append(
            (
                "entries today",
                f"{status.entries_today}/{status.max_entries_per_day}"
                + ("  [yellow]spent[/yellow]" if left == 0 else f"  [dim]{left} left[/dim]"),
            )
        )
    if live:
        book.append(
            ("intents", f"{status.open_intents} open · {status.awaiting_approval} to approve")
        )
        if status.stuck_intents:
            book.append(
                ("[red]stuck[/red]", f"[red]{status.stuck_intents} — trd engine fills[/red]")
            )

    cash: list[Row] = []
    if status.capital is not None:
        cash = [
            ("capital", fmt_money(status.capital)),
            ("settled", fmt_money(status.cash_settled)),
            ("unsettled", fmt_money(status.cash_unsettled)),
        ]
        if status.cash_next_settle is not None:
            cash.append(("next settles", str(status.cash_next_settle)))
        if status.cash_bridge:
            cash.append(
                (
                    "bridge",
                    f"{fmt_money(status.cash_bridge)} "
                    f"[dim]({fmt_money(status.cash_bridged)} used)[/dim]",
                )
            )
        cash.append(
            (
                "[bold]buying power[/bold]",
                f"[bold]{fmt_cash_floor(status.cash_buying_power)}[/bold]",
            )
        )
        if status.cash_block is not None:
            cash.append(
                (
                    "[yellow]short[/yellow]",
                    f"[yellow]{fmt_money(status.cash_block.short)} of one entry[/yellow]",
                )
            )
        if status.cash_refused_today:
            cash.append(
                (
                    "passed for cash",
                    ", ".join(r.symbol for r in status.cash_refused_today[:5])
                    + (
                        f" +{len(status.cash_refused_today) - 5}"
                        if len(status.cash_refused_today) > 5
                        else ""
                    ),
                )
            )

    guard: list[Row] = []
    if live and status.guard is not None:
        g = status.guard
        guard = [
            ("per order", fmt_money(g.max_order) if g.max_order is not None else "off"),
            ("per day", fmt_money(g.max_daily) if g.max_daily is not None else "off"),
            ("positions", str(g.max_positions) if g.max_positions is not None else "off"),
            ("loss stop", fmt_money(g.max_loss) if g.max_loss is not None else "off"),
        ]
        if not g.stored:
            guard.append(("", "[dim](defaults)[/dim]"))
    return dashboard(
        top,
        ("💰 P&L", pnl, "green"),
        ("📦 Book", book, "magenta"),
        ("💵 Cash", cash, "cyan"),
        ("🛡 Guard", guard, "red"),
    )


def engine_status_renderables(status: EngineStatus) -> list[RenderableType]:
    """What this engine is and whether it is healthy, in one screen.

    Ordered by the questions people actually ask, hardest first: which code and
    which database (a stale rollout once ran month-old rules for a full session),
    then the rule set, then whether it can trade, then whether the data supports
    the rules, then whether it is actually running.
    """
    mode = (
        f"day — flat at {status.flat_at_minute // 100:02d}:{status.flat_at_minute % 100:02d}"
        if status.day_mode
        else "swing — carries overnight"
    )
    mode += f"  ·  {status.timeframe} bars"
    trading = (
        "[bold red]LIVE[/bold red] — real account, order intents"
        if status.mode == EngineMode.LIVE
        else "paper — simulated fills"
    )
    out: list[RenderableType] = [_status_dashboard(status, mode, trading)]

    # Directly under the header, before any number it invalidates. An engine in a
    # configuration `init` would refuse produces results that look like a flat
    # strategy rather than a broken one, so the scorecard below must not be read
    # before this is.
    if status.config_refused:
        out.append(
            Panel(
                f"[red]{status.config_refused}[/red]",
                title="[red]misconfigured[/red]",
                title_align="left",
                expand=False,
                border_style="red",
            )
        )
    # The kill switch, as loud as the misconfiguration above and for the same
    # reason: a halted engine writes no buys, and that reads as a quiet market.
    if status.halted:
        who = "its own loss stop" if status.halted_by == HaltCause.MAX_LOSS else "hand"
        when = f" at {status.halted_at:%Y-%m-%d %H:%M}" if status.halted_at else ""
        out.append(
            Panel(
                f"[bold red]HALTED[/bold red] by {who}{when}\n"
                f"[red]{escape(status.halt_reason or '')}[/red]\n"
                "No buy intents, and the outbox emits nothing except manual closes "
                "('trd engine close'). 'trd engine resume' to restart.",
                title="[red]kill switch on[/red]",
                title_align="left",
                expand=False,
                border_style="red",
            )
        )

    rules = Table(title="Rule set", title_justify="left", show_header=False, box=None)
    rules.add_column(style="dim")
    rules.add_column()
    rules.add_row("strategies", ", ".join(status.strategies))
    rules.add_row("universe", f"{len(status.universe)} — {', '.join(status.universe)}")
    rules.add_row("sizing", f"{fmt_money(status.position_size)} per trade")
    rules.add_row(
        "earnings blackout",
        f"{status.earnings_blackout_days}d" if status.earnings_blackout_days else "off",
    )
    # Loud on purpose. An engine that quietly refuses every entry looks exactly
    # like a quiet market, and the only way to tell used to be reading the config.
    if status.regime_gated:
        gates = []
        if status.regime_sma:
            gates.append(f"SPY below its {status.regime_sma}-day")
        if status.regime_vix_max:
            gates.append(f"VIX above {status.regime_vix_max:g}")
        rules.add_row(
            "[yellow]regime gate[/yellow]",
            f"[yellow]on — no entries while {' or '.join(gates)}[/yellow]",
        )
    else:
        rules.add_row("regime gate", "off")
    # SB-1941. A live engine with the knob set does NOT rotate (SB-1949), and
    # saying "on" there would describe a sale that never happens.
    if status.rotate_min_score <= 0:
        rules.add_row("rotation", "off")
    elif status.mode == EngineMode.LIVE:
        rules.add_row(
            "[yellow]rotation[/yellow]",
            f"[yellow]set ({status.rotate_min_score:g}) but NOT active — the live scan "
            "does not rotate yet (SB-1949)[/yellow]",
        )
    elif status.flat_at_minute > 0:
        rules.add_row(
            "[yellow]rotation[/yellow]",
            f"[yellow]set ({status.rotate_min_score:g}) but NOT active — a day engine's "
            "holdings are all from this session, which a rotation never sells[/yellow]",
        )
    else:
        rules.add_row(
            "rotation",
            f"on — a full book swaps its coldest holding for a signal scoring "
            f"≥ {status.rotate_min_score:g}, once a session",
        )
    if status.rotated_today:
        rules.add_row("rotated today", escape(status.rotated_today))
    out.append(rules)

    data = Table(title="Data", title_justify="left", show_header=False, box=None)
    data.add_column(style="dim")
    data.add_column()
    span = (
        f"{status.bars_first} → {status.bars_last}"
        if status.bars_first and status.bars_last
        else "none"
    )
    data.add_row("bars", f"{status.bars_total:,}  ·  {span}")
    if status.short_detail:
        for line in describe_short(status.short_detail):
            data.add_row("[yellow]short[/yellow]", f"[yellow]{line}[/yellow]")
        data.add_row(
            "",
            "[dim]"
            + (
                f"run 'trd sync --intraday {status.timeframe}'"
                if status.timeframe != "1d"
                else "run 'trd sync --years 10'"
            )
            + " to deepen history[/dim]",
        )
    else:
        data.add_row("history", f"every symbol clears the {status.warmup_bars}-bar warmup")
    for strategy, quiet in status.silent_strategies:
        data.add_row(
            "[yellow]silent[/yellow]",
            f"[yellow]{strategy}[/yellow] — no signal in {quiet} scanned sessions. A rule "
            "that cannot fire looks like a quiet market; 'trd engine signals -s "
            f"{strategy}' shows when it last did",
        )
    out.append(data)

    return out


def guard_caps_line(guard: EngineGuard) -> str:
    """The four caps on one line, in the order an order meets them."""

    def money(value: Decimal | None) -> str:
        return fmt_money(value) if value is not None else "off"

    return (
        f"order {money(guard.max_order)}  ·  day {money(guard.max_daily)}  ·  "
        f"positions {guard.max_positions if guard.max_positions is not None else 'off'}  ·  "
        f"loss stop {money(guard.max_loss)}" + ("" if guard.stored else " [dim](defaults)[/dim]")
    )


def engine_guard_renderables(guard: EngineGuard) -> list[RenderableType]:
    """`trd engine guard` with no flags: what the kill switch and caps are now."""
    table = Table(title="Guardrails", title_justify="left", show_header=False, box=None)
    table.add_column(style="dim")
    table.add_column()
    if guard.halted:
        who = "its own loss stop" if guard.halted_by == HaltCause.MAX_LOSS else "hand"
        table.add_row("kill switch", f"[bold red]HALTED[/bold red] by {who}: {guard.halt_reason}")
    else:
        table.add_row("kill switch", "off — trading")

    def money(value: Decimal | None) -> str:
        return fmt_money(value) if value is not None else "off"

    table.add_row("max order", f"{money(guard.max_order)}  [dim]one buy's notional[/dim]")
    table.add_row("max daily", f"{money(guard.max_daily)}  [dim]buying per session[/dim]")
    table.add_row(
        "max positions",
        f"{guard.max_positions if guard.max_positions is not None else 'off'}  "
        "[dim]open positions + open buys[/dim]",
    )
    table.add_row(
        "max loss",
        f"{money(guard.max_loss)}  [dim]realized + unrealized at which it halts itself[/dim]",
    )
    out: list[RenderableType] = [table]
    if not guard.stored:
        out.append(
            Text.from_markup(
                "[dim]Defaults derived from the config — nothing stored yet. Setting any "
                "cap stores all four.[/dim]"
            )
        )
    out.append(Text.from_markup("[dim]Caps apply to buys only: an exit is never withheld.[/dim]"))
    return out


def outbox_renderables(outbox: Outbox) -> list[RenderableType]:
    """The outbox for a person: halted, the orders an agent would place, and what
    was withheld and why."""
    if outbox.halted:
        halted: list[RenderableType] = [
            Text.from_markup(
                f"[bold red]HALTED[/bold red] on [bold]{outbox.account}[/bold] — only manual "
                f"closes are handed over. {escape(outbox.halt_reason or '')}"
            )
        ]
        if outbox.orders:
            halted.append(outbox_table(outbox))
        halted.extend(_queued_table(outbox))
        return halted
    out: list[RenderableType] = []
    if outbox.orders:
        out.append(outbox_table(outbox))
    else:
        out.append(
            Text.from_markup(
                f"Outbox empty on [bold]{outbox.account}[/bold]: nothing pending to place."
            )
        )
    if outbox.withheld:
        table = Table(title="Withheld — not to be placed", title_justify="left")
        table.add_column("ID", justify="right", style="dim")
        table.add_column("Side")
        table.add_column("Symbol", style="bold")
        table.add_column("Notional", justify="right")
        table.add_column("Why withheld", style="yellow")
        for held in outbox.withheld:
            table.add_row(
                str(held.order.intent_id),
                held.order.side.value,
                held.order.symbol,
                fmt_money(held.order.notional),
                held.reason,
            )
        out.append(table)
    out.extend(_queued_table(outbox))
    return out


def _queued_table(outbox: Outbox) -> list[RenderableType]:
    """Orders queued for a session that has not opened (SB-1964): not placed yet,
    but they will be — an empty outbox must not read as nothing to come."""
    if not outbox.queued:
        return []
    table = Table(title="Queued for the open — placed then", title_justify="left")
    table.add_column("ID", justify="right", style="dim")
    table.add_column("Side")
    table.add_column("Symbol", style="bold")
    table.add_column("Qty", justify="right")
    table.add_column("Notional", justify="right")
    table.add_column("From", style="cyan")
    for order in outbox.queued:
        table.add_row(
            str(order.intent_id),
            order.side.value,
            order.symbol,
            order.quantity,
            fmt_money(order.notional),
            f"{order.not_before:%a %b %-d %H:%M}" if order.not_before else "—",
        )
    return [table]


def _fmt_qty_signed(value: Decimal | None) -> str:
    """A share-count delta at full precision. Money formatting would round a
    0.0004-share break to 0.00 and print it as if the books agreed."""
    if value is None or value == 0:
        return ""
    color = "green" if value > 0 else "red"
    return f"[{color}]{'+' if value > 0 else '-'}{fmt_qty(abs(value))}[/{color}]"


_RECONCILE_LABELS = {
    ReconcileStatus.OK: "[green]ok[/green]",
    ReconcileStatus.QUANTITY: "[red]QUANTITY[/red]",
    ReconcileStatus.MISSING_AT_BROKER: "[red]MISSING AT BROKER[/red]",
    ReconcileStatus.UNTRACKED: "[yellow]UNTRACKED[/yellow]",
}


def reconcile_renderables(result: Reconciliation) -> list[RenderableType]:
    """What the broker holds against what trd believes it holds.

    Problems sort to the top, because the reason to run this is to find them. A
    clean book still prints every row: "checked and matched" is the answer being
    asked for, and an empty screen does not distinguish it from "nothing ran".
    """
    header = (
        f"[bold]{result.account}[/bold] vs {result.source}\n"
        f"broker read at {result.as_of:%Y-%m-%d %H:%M}"
    )
    verdict = (
        "[green]in sync[/green]"
        if result.in_sync
        else f"[red]{result.mismatches} of {result.symbols_compared} disagree[/red]"
    )
    out: list[RenderableType] = [Panel(f"{header}\n{verdict}", expand=False, border_style="cyan")]

    table = Table(title="Positions", title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Broker qty", justify="right")
    table.add_column("trd qty", justify="right")
    table.add_column("Δ qty", justify="right")
    table.add_column("Broker px", justify="right")
    # trd's mark and the session it came from. A price gap next to matching share
    # counts is a stale-bar problem, and only the date tells the two apart.
    table.add_column("trd px", justify="right")
    table.add_column("Δ px", justify="right")
    table.add_column("Status")
    for row in result.rows:
        mark = fmt_money(row.trd_price)
        if row.trd_price_date is not None:
            mark += f" [dim]{row.trd_price_date}[/dim]"
        table.add_row(
            row.symbol,
            fmt_qty(row.broker_quantity) if row.broker_quantity is not None else "—",
            fmt_qty(row.trd_quantity) if row.trd_quantity is not None else "—",
            _fmt_qty_signed(row.quantity_delta),
            fmt_money(row.broker_price),
            mark,
            fmt_signed_pct(row.price_delta_pct),
            _RECONCILE_LABELS[row.status],
        )
    out.append(table)

    if result.cash is not None:
        check = result.cash
        verdict = "[green]ok[/green]" if check.matched else "[red]CASH MISMATCH[/red]"
        line = (
            f"cash  settled broker {fmt_money(check.broker_settled)} vs trd "
            f"{fmt_money(check.trd_settled)}"
        )
        if check.broker_unsettled is not None:
            line += (
                f"  ·  unsettled broker {fmt_money(check.broker_unsettled)} vs trd "
                f"{fmt_money(check.trd_unsettled)}"
            )
        out.append(
            Text.from_markup(f"{line}  ·  {verdict} [dim](tolerance {check.tolerance})[/dim]")
        )
    elif result.broker_cash is not None:
        # Reported, not diffed, unless asked: the broker account often holds more
        # than the engine's capital, and that surplus is not a mismatch.
        out.append(
            Text.from_markup(
                f"[dim]broker cash {fmt_money(result.broker_cash)} — not compared; pass "
                "--compare-cash when this account's cash is the engine's alone[/dim]"
            )
        )
    return out


def fill_ingest_renderables(result: FillIngestResult) -> list[RenderableType]:
    """What a broker snapshot changed: intents resolved, positions booked, and
    anything trd refused to apply. Conflicts lead, because they are why the
    command exits non-zero and the only part that needs a person."""
    read = f"{result.orders_read} order(s), {result.approvals_read} approval(s)"
    when = f" taken {result.taken_at:%Y-%m-%d %H:%M}" if result.taken_at else ""
    verdict = (
        "[green]applied cleanly[/green]"
        if result.ok
        else f"[red]{len(result.conflicts)} conflict(s) — not applied[/red]"
    )
    out: list[RenderableType] = [
        Panel(
            f"[bold]{result.account}[/bold] — broker snapshot{when}\n{read}\n{verdict}",
            expand=False,
            border_style="cyan",
        )
    ]

    if result.conflicts:
        table = Table(title="Conflicts", title_justify="left", border_style="red")
        table.add_column("Intent", justify="right")
        table.add_column("Symbol", style="bold")
        table.add_column("Broker id", style="dim")
        table.add_column("Problem")
        for c in result.conflicts:
            table.add_row(
                f"#{c.intent_id}" if c.intent_id is not None else "—",
                c.symbol or "—",
                c.order_id or c.approval_id or "—",
                c.message,
            )
        out.append(table)

    changes = [*result.applied, *result.expired]
    if changes:
        table = Table(title="Intents", title_justify="left")
        table.add_column("Intent", justify="right")
        table.add_column("Side")
        table.add_column("Symbol", style="bold")
        table.add_column("Qty", justify="right")
        table.add_column("Fill", justify="right")
        table.add_column("Status")
        table.add_column("Note", style="dim")
        for a in changes:
            table.add_row(
                f"#{a.intent_id}",
                "[green]buy[/green]" if a.side == Side.BUY else "[red]sell[/red]",
                a.symbol,
                fmt_qty(a.quantity),
                fmt_money(a.price),
                f"{a.from_status.value} → {a.to_status.value}",
                a.note or "",
            )
        out.append(table)

    booked = (
        [("opened", p) for p in result.opened]
        + [("closed", p) for p in result.closed]
        + [("trimmed", p) for p in result.trimmed]
    )
    if booked:
        table = Table(title="Positions", title_justify="left")
        table.add_column("Action")
        table.add_column("Symbol", style="bold")
        table.add_column("Strategy")
        table.add_column("Qty", justify="right")
        table.add_column("Price", justify="right")
        table.add_column("Stop", justify="right")
        table.add_column("Target", justify="right")
        table.add_column("P&L", justify="right")
        table.add_column("R", justify="right")
        for action, p in booked:
            table.add_row(
                action,
                p.symbol,
                p.strategy,
                fmt_qty(p.quantity),
                fmt_money(p.price),
                fmt_money(p.stop_price),
                fmt_money(p.target_price),
                fmt_signed(p.pnl),
                f"{p.r_multiple:+.2f}R" if p.r_multiple is not None else "—",
            )
        out.append(table)

    if result.unmatched:
        # Counted, not listed: an order history read returns every order the
        # account has ever placed, and nearly all of them predate the engine.
        kinds = ", ".join(
            f"{sum(1 for u in result.unmatched if u.kind == k)} {k}(s)"
            for k in ("order", "approval")
            if any(u.kind == k for u in result.unmatched)
        )
        out.append(
            Text.from_markup(
                f"[dim]{kinds} matched no intent — manual trades or history; left alone "
                "(--json lists them)[/dim]"
            )
        )
    if not changes and not booked and result.ok:
        out.append(Text("Nothing to change: every intent already reads as the broker says."))
    return out


def engine_runs_table(runs: list[EngineRun]) -> Table:
    """Scan history, newest first, with the interval between consecutive scans.

    The gaps are the point. A CronJob that stopped, a pod that failed, a scan
    that never fired — none of that shows up anywhere else, and "the engine did
    nothing" is indistinguishable from "the engine never ran" until you can see
    the cadence. Intervals more than double the usual one are called out.
    """
    table = Table(title="Engine scans — newest first", title_justify="left")
    table.add_column("Started", style="bold")
    table.add_column("Since prev", justify="right")
    table.add_column("Scanned", justify="right")
    table.add_column("Signals", justify="right")
    table.add_column("Opened", justify="right")
    table.add_column("Closed", justify="right")
    table.add_column("Mode", style="dim")

    gaps = [
        (runs[i].started_at - runs[i + 1].started_at).total_seconds() for i in range(len(runs) - 1)
    ]
    typical = sorted(gaps)[len(gaps) // 2] if gaps else 0.0

    flagged = False
    for i, run in enumerate(runs):
        if i + 1 < len(runs):
            seconds = (run.started_at - runs[i + 1].started_at).total_seconds()
            text = f"{seconds / 60:.0f}m" if seconds >= 60 else f"{seconds:.0f}s"
            # A gap of more than twice the usual cadence means scans went missing.
            if typical and seconds > typical * 2:
                since, flagged = f"[yellow]{text} ⚠[/yellow]", True
            else:
                since = text
        else:
            since = "—"
        table.add_row(
            run.started_at.strftime("%m-%d %H:%M:%S"),
            since,
            str(run.scanned),
            str(run.signals),
            f"[green]{run.opened}[/green]" if run.opened else "0",
            f"[red]{run.closed}[/red]" if run.closed else "0",
            "paper" if run.paper else "signals only",
        )
    # Only explain the marker when one is actually on screen.
    if flagged:
        table.caption = f"usual cadence {typical / 60:.0f}m — ⚠ marks scans that went missing"
        table.caption_justify = "left"
    return table


def history_table(result: HistoryResult) -> Table:
    """What was bought and sold, newest first, and whether the period made money.

    Sells carry their realized result; buys do not, because a buy has not
    produced anything yet — its outcome lives in `trd portfolio` as unrealized
    P&L until the day it is sold.
    """
    window = f"since {result.since}" if result.since else "all time"
    table = Table(title=f"Transaction history — {window}", title_justify="left")
    table.add_column("Date", style="bold")
    table.add_column("Account", style="dim")
    table.add_column("Side")
    table.add_column("Symbol", style="bold")
    table.add_column("Qty", justify="right")
    table.add_column("Price", justify="right")
    table.add_column("Total", justify="right")
    table.add_column("Realized", justify="right")
    table.add_column("Note", style="dim")

    for row in result.rows:
        txn = row.txn
        buy = txn.side == Side.BUY
        realized = "—"
        if row.realized_pnl is not None:
            pct = f" ({row.realized_pct:+.1f}%)" if row.realized_pct is not None else ""
            realized = f"{fmt_signed(row.realized_pnl)}{pct}"
        table.add_row(
            txn.executed_at.strftime("%Y-%m-%d %H:%M"),
            row.account,
            "[green]buy[/green]" if buy else "[red]sell[/red]",
            row.instrument.symbol,
            fmt_qty(txn.quantity),
            fmt_money(txn.price),
            fmt_money(row.gross),
            realized,
            (txn.note or "")[:40],
        )

    parts = [f"{len(result.rows)} transactions"]
    parts.append(f"bought {fmt_money(result.bought)}")
    parts.append(f"sold {fmt_money(result.sold)}")
    if result.sells_with_result:
        pct = f" ({result.realized_pct:+.1f}%)" if result.realized_pct is not None else ""
        parts.append(f"realized {fmt_signed(result.realized_pnl)}{pct}")
    else:
        # Saying "realized 0.00" would read as breaking even rather than as
        # never having closed anything.
        parts.append("[dim]nothing sold — no realized result yet[/dim]")
    if result.fees:
        parts.append(f"fees {fmt_money(result.fees)}")
    table.caption = "  ·  ".join(parts)
    table.caption_justify = "left"
    return table


def engine_why_renderables(why: TradeExplanation) -> list[RenderableType]:
    """Why a trade was taken, what its vocabulary means, and where it gets out.

    Ordered for someone still learning the indicators: what happened, then the
    words needed to read what happened, then what would end it. The reason text
    is the one recorded at entry — it says what the rule saw that day, not what
    the same rule would say about today.
    """
    r = f"{why.r_multiple:+.2f}R" if why.r_multiple is not None else "—"
    header = (
        f"[bold]{why.symbol}[/bold] bought by [bold]{why.strategy_name}[/bold]  ·  "
        f"{why.opened_at.strftime('%Y-%m-%d %H:%M')}\n"
        f"{fmt_qty(why.quantity)} @ {fmt_money(why.entry_price)}"
        + (f"  ·  now {fmt_money(why.price)}  ·  {r}" if why.price is not None else "")
        + f"  ·  1R = {fmt_money(why.risk_per_share)}/share"
        + f"  ·  held {why.bars_held} {'bar' if why.bars_held == 1 else 'bars'}"
    )
    out: list[RenderableType] = [Panel(header, expand=False, border_style="cyan")]

    out.append(
        Panel(
            f"[bold]What fired it[/bold]\n{why.reason}"
            + (
                f"\n\n[dim]score {why.score:.2f} — ranks same-bar candidates only[/dim]"
                if why.score is not None
                else ""
            ),
            border_style="green",
            title="Why this trade",
            title_align="left",
        )
    )
    if why.strategy_description:
        out.append(Text(f"  {why.strategy_description}", style="dim"))

    if why.glossary:
        terms = Table(
            title="What those words mean", title_justify="left", show_header=False, box=None
        )
        terms.add_column(style="bold cyan", no_wrap=True)
        terms.add_column()
        for key, term, definition in why.glossary:
            # Name the lookup key, not just the prose term: the next step is
            # `trd learn <key>`, and guessing the key from "R-multiple (R)" is
            # exactly the friction this view exists to remove.
            terms.add_row(term, definition.split("\n\n")[0] + f"\n[dim]trd learn {key}[/dim]")
        terms.caption = "each line ends with the command for the full formula and a worked example"
        terms.caption_justify = "left"
        out.append(terms)

    exits = Table(title="How it ends", title_justify="left")
    exits.add_column("Rule", style="bold")
    exits.add_column("Level", justify="right")
    exits.add_column("What it waits for", style="dim")
    for e in why.exits:
        name = f"[green]{e.name} ←[/green]" if e.in_force else e.name
        exits.add_row(name, fmt_money(e.level) if e.level is not None else "—", e.detail)
    exits.caption = "← marks the stop actually protecting the trade right now"
    exits.caption_justify = "left"
    out.append(exits)

    live = next((e.level for e in why.exits if e.in_force and e.level is not None), None)
    target = next((e.level for e in why.exits if e.rule == "target"), None)
    if live is not None and target is not None:
        gauge = r_gauge(why.entry_price, why.price, live, target, width=31)
        out.append(
            Text.from_markup(
                f"  {fmt_money(live)}  {gauge}  {fmt_money(target)}\n"
                "  [dim]│ the stop in force, where price sits now, and the target — "
                "┼ marks your entry[/dim]"
            )
        )
    return out


def engine_monitor_view(
    rows: list[PositionRow],
    max_positions: int,
    scans: int,
    last_scan: datetime,
    next_in: int,
    activity: list[str],
    build: str,
    label: str,
    day_mode: bool,
    terminal_width: int | None = None,
) -> RenderableType:
    """The screen you leave open while the market is on.

    A monitor that reprints a whole scan every pass makes you re-read
    everything to find the one thing that changed. This keeps the book still and
    lets the clock, the capacity and the activity feed move — so a fill is
    something you notice rather than something you scroll back to find.
    """
    open_rows = [r for r in rows if r.position.status != PositionStatus.CLOSED]
    capacity = max_positions - len(open_rows)
    room = "[yellow]full[/yellow]" if capacity <= 0 else f"[green]room for {capacity}[/green]"
    header = (
        f"[bold]{label}[/bold]  ·  {'day' if day_mode else 'swing'}  ·  [dim]{build}[/dim]\n"
        f"{last_scan.strftime('%H:%M:%S')}  ·  scan #{scans}  ·  next in {next_in}s  ·  "
        f"{len(open_rows)} of {max_positions} open  ·  {room}"
    )
    parts: list[RenderableType] = [Panel(header, expand=False, border_style="cyan")]

    if open_rows:
        parts.append(
            engine_positions_table(
                open_rows, "Open", max_positions=max_positions, terminal_width=terminal_width
            )
        )
    else:
        parts.append(Text("  flat — no open positions", style="dim"))

    feed = Table(title="Activity", title_justify="left", show_header=False, box=None)
    feed.add_column(style="dim", no_wrap=True)
    feed.add_column()
    if activity:
        for line in activity[:8]:
            stamp, _, rest = line.partition("|")
            feed.add_row(stamp, rest)
    else:
        # Quiet is the normal state — say so, rather than leaving a blank that
        # reads as something being broken.
        feed.add_row("", "[dim]nothing yet — most scans are quiet[/dim]")
    parts.append(feed)
    return Group(*parts)


def outcome_summary_renderables(summary: OutcomeSummary) -> list:
    """What the trades did while they were on, and what the passed signals did next.

    Two tables, deliberately separate. The first is about trades that happened
    and answers "did we enter early, did we exit early". The second is about
    signals — taken beside passed — and is the only place that can say whether
    the rules filter junk or discard winners.
    """
    out: list = []
    t = summary.trades
    capture = float(t.capture_pooled) if t.capture_pooled is not None else None
    cap_color = severity(100 - (capture or 0) * 100, 50, 75)
    top = hero(
        "Trade outcomes",
        [
            Text.from_markup(
                f"[dim]capture[/dim] {gauge(capture or 0, 20, cap_color)} "
                + (
                    f"[{cap_color}]{capture * 100:.0f}%[/{cap_color}]"
                    if capture is not None
                    else "—"
                )
                + " [dim]of what was offered was booked[/dim]"
            ),
            Text.from_markup(
                f"[dim]exited early[/dim] {t.exited_early}/{t.count}"
                if t.count
                else "[dim]exited early —[/dim]"
            ),
        ],
        border="cyan",
        subtitle=f"{t.count} of {summary.closed_trades} closed trades · R on {summary.timeframe}",
    )
    measures: list[Row] = [
        ("MAE (heat taken)", fmt_r(t.avg_mae_r), "[dim]how far underwater before it worked[/dim]"),
        ("MFE (best offered)", fmt_r(t.avg_mfe_r), "[dim]how much was ever on the table[/dim]"),
        ("Exit", fmt_r(t.avg_exit_r), "[dim]what was actually booked[/dim]"),
        (
            f"Follow-through (+{summary.follow_through_bars})",
            fmt_r(t.avg_follow_through_r),
            "[dim]where it went after we left[/dim]",
        ),
    ]
    out.append(dashboard(top, ("📏 Averages per trade", measures, "magenta")))

    signals = Table(
        title=f"Signals — what the ones we passed over did next ({summary.horizon_bars} bars)",
        title_justify="left",
    )
    signals.add_column("Population", style="bold")
    signals.add_column("Signals", justify="right")
    signals.add_column("MAE", justify="right")
    signals.add_column("MFE", justify="right")
    signals.add_column("At horizon", justify="right")
    signals.add_column("2R first", justify="right")
    signals.add_column("1R stop first", justify="right")
    for group in (summary.taken, summary.passed, summary.passed_takeable):
        resolved = group.target_first + group.stop_first + group.unresolved
        signals.add_row(
            group.label,
            str(group.count),
            fmt_r(group.avg_mae_r),
            fmt_r(group.avg_mfe_r),
            fmt_r(group.avg_follow_through_r),
            f"{group.target_first} ({group.target_first_pct:.0f}%)"
            if group.target_first_pct is not None
            else "—",
            f"{group.stop_first}"
            + (f" ({group.stop_first / resolved * 100:.0f}%)" if resolved else ""),
        )
    out.append(signals)

    # Printed, not documented: a number that quietly assumes a fill it never got
    # is worse than no number, because it reads as a measurement.
    for caveat in summary.caveats:
        out.append(f"[dim]· {caveat}[/dim]")
    return out


# Below this much favourable excursion, a per-trade capture ratio is noise: a
# trade offered +0.02R and stopped at -1R reads as -4054%, which says nothing
# about the exit rule and swamps the column it sits in. The row still carries the
# raw value — this is a display floor, not a change to the measurement.
MIN_MFE_FOR_CAPTURE = Decimal("0.25")


def fmt_capture(outcome: TradeOutcome) -> str:
    if outcome.capture is None or outcome.mfe_r is None or outcome.mfe_r < MIN_MFE_FOR_CAPTURE:
        return "—"
    return f"{float(outcome.capture) * 100:.0f}%"


def outcome_trades_table(rows: list[tuple[TradeOutcome, EnginePosition, Instrument]]) -> Table:
    """Per-trade shape, newest first. The bar indices are the point: an MFE on
    bar 2 of a forty-bar hold is an exit rule that is too slow, and the same MFE
    on the last bar is one that is not."""
    table = Table(title="Trade outcomes — per trade", title_justify="left")
    table.add_column("Symbol", style="bold")
    table.add_column("Strategy")
    table.add_column("Bars", justify="right")
    table.add_column("MAE", justify="right")
    table.add_column("MFE", justify="right")
    table.add_column("@bar", justify="right")
    table.add_column("Exit", justify="right")
    table.add_column("Capture", justify="right")
    table.add_column("After", justify="right")
    for outcome, position, instrument in rows:
        table.add_row(
            instrument.symbol,
            position.strategy,
            str(outcome.bars_seen),
            fmt_r(outcome.mae_r),
            fmt_r(outcome.mfe_r),
            str(outcome.mfe_bar or "—"),
            fmt_r(outcome.exit_r),
            fmt_capture(outcome),
            fmt_r(outcome.follow_through_r) if outcome.follow_through_seen else "—",
        )
    return table


def agenda_renderables(built) -> list:
    """What to file, what to watch, what has gone quiet.

    READY first and shortest: it is the only section that asks for work. QUIET
    is last but never dropped — a finding that stopped firing is the only
    evidence in trd that a change to the rules did anything, and it is invisible
    everywhere else.
    """
    out: list = [
        f"[bold]Review agenda[/bold]  [dim]· {built.sessions_read} stored session"
        f"{'' if built.sessions_read == 1 else 's'} · "
        f"{built.min_sessions} needed to file[/dim]",
    ]
    for caveat in built.caveats:
        out.append(f"[yellow]·[/yellow] {caveat}")

    if not built.histories:
        out.append(
            "\n[dim]No stored reviews to read. Run 'trd engine review --snapshot' "
            "(the nightly CronJob does).[/dim]"
        )
        return out

    ready = built.ready
    out.append(
        f"\n[green bold]READY TO FILE[/green bold]  [dim]({len(ready)})[/dim]"
        if ready
        else "\n[bold]READY TO FILE[/bold]  [dim]nothing has cleared both bars yet[/dim]"
    )
    for history in ready:
        out.append(_agenda_entry(history, built))

    watching = built.watching
    if watching:
        out.append(f"\n[yellow bold]WATCHING[/yellow bold]  [dim]({len(watching)})[/dim]")
        for history in watching:
            out.append(_agenda_entry(history, built))

    quiet = built.quiet
    if quiet:
        out.append(
            f"\n[bold]GONE QUIET[/bold]  [dim]({len(quiet)}) — fired in the window, "
            "absent from the newest session[/dim]"
        )
        for history in quiet:
            out.append(_agenda_entry(history, built))

    out.append(
        "\n[dim]--json emits a ticket title and body for every READY finding. "
        "A finding that stops firing is a change that worked.[/dim]"
    )
    return out


def _agenda_entry(history, built) -> RenderableType:
    """One finding: what it says, how long it has said it, and why it is here."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=2)
    grid.add_column(overflow="fold")
    grid.add_row("", f"[bold]{history.headline}[/bold]")
    grid.add_row(
        "",
        f"[dim]{history.engine} · {history.key} · fired {history.sessions}/"
        f"{built.sessions_read} sessions ({history.first_seen} → {history.last_seen}) · "
        f"n={history.n}{' · HYPOTHESIS' if history.hypothesis else ''}[/dim]",
    )
    if history.state(built.min_sessions).value == "WATCHING":
        grid.add_row("", f"[dim]waiting: {_why_waiting(history, built.min_sessions)}[/dim]")
    return Padding(grid, (0, 0, 1, 2))


def _why_waiting(history, min_sessions: int) -> str:
    """Naming what is missing, not just that something is. "Not enough trades"
    and "not enough nights" are different waits with different ends."""
    reasons = []
    if history.hypothesis:
        reasons.append(f"only {history.n} closed trades behind it")
    if history.sessions < min_sessions:
        short = min_sessions - history.sessions
        reasons.append(f"{short} more session{'' if short == 1 else 's'} of firing")
    return ", ".join(reasons) or "nothing — this should be ready"


VERDICT_STYLE = {
    "GOOD": "green",
    "ROUGH": "yellow",
    "WEAK": "yellow",
    "BAD": "red",
    "EARLY": "yellow",
    "LATE": "yellow",
    "OK": "dim",
    "UNKNOWN": "dim",
}


def trade_verdict_lines(pack: EnginePack) -> list:
    """Every closed trade in two sentences: what the buy found, what the exit kept.

    Under the table rather than inside it on purpose. The table is for scanning
    ten trades at once and its columns are R-multiples; this is for reading one
    trade and understanding it without knowing what an R is. Both describe the
    same rows, and neither judges whether the trade should have been taken —
    that claim needs a population and lives in the findings below.

    Each trade is a `Table.grid` rather than a string so a sentence that runs
    past the terminal wraps *under itself* instead of back to column zero, where
    the second half of a note reads as a line of its own.
    """
    out: list = ["", "[bold]Trade by trade — what the buy found, what the exit kept[/bold]"]
    for trade in pack.trades:
        verdict = trade.verdict
        money = f"{float(trade.pnl):+,.2f}" if trade.pnl is not None else "—"
        head = f"\n[bold]{trade.symbol}[/bold]  {money}  ({fmt_r(trade.r_multiple)})"
        if trade.rule_name:
            head += f"  [dim]· {trade.rule_name}[/dim]"
        out.append(head)
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=5)
        grid.add_column(width=7)
        grid.add_column(overflow="fold")
        if verdict is None:
            grid.add_row("", "", "[dim]not measured yet — 'trd engine outcomes --backfill'[/dim]")
            out.append(Padding(grid, (0, 0, 0, 2)))
            continue
        for label, value, note in (
            ("Buy", verdict.entry.value, verdict.entry_note),
            ("Exit", verdict.exit.value, verdict.exit_note),
        ):
            style = VERDICT_STYLE.get(value, "dim")
            grid.add_row(label, f"[{style}]{value}[/{style}]", note)
        out.append(Padding(grid, (0, 0, 0, 2)))
    # The unit every sentence above is denominated in, spelled out once. Saying
    # "+2.50R" to someone who has to go and look up what an R is costs the line
    # its meaning; repeating the definition on every line costs the block its
    # readability.
    out.append(
        "\n[dim]R = the dollars this trade had at risk between its entry and its stop. "
        "+2R means it made twice what it stood to lose. The grades describe what price did, "
        "not whether the trade should have been taken.[/dim]"
    )
    return out


def review_renderables(result: ReviewResult, packs: list[EnginePack]) -> list:
    """The review as a human reads it: what happened, then what it means.

    "Nothing conclusive" is rendered as a real answer rather than an empty
    table. It is the expected output on most days, and a page that looks broken
    when nothing was found trains its reader to distrust the days it does find
    something.
    """
    out: list = []
    for pack in packs:
        header = Table(
            title=f"{pack.engine} — {pack.on:%a %b %-d} · {pack.config.timeframe} · "
            f"{len(pack.trades)} closed, {len(pack.signals)} signals fired",
            title_justify="left",
        )
        header.add_column("Symbol", style="bold")
        header.add_column("Strategy")
        header.add_column("R", justify="right")
        header.add_column("MAE", justify="right")
        header.add_column("MFE", justify="right")
        header.add_column("Kept", justify="right")
        header.add_column("After", justify="right")
        header.add_column("Exit rule")
        for trade in pack.trades:
            outcome = trade.outcome
            header.add_row(
                trade.symbol,
                trade.strategy,
                fmt_r(trade.r_multiple),
                fmt_r(outcome.mae_r) if outcome else "—",
                fmt_r(outcome.mfe_r) if outcome else "—",
                fmt_capture(outcome) if outcome else "—",
                fmt_r(outcome.follow_through_r) if outcome and outcome.follow_through_seen else "—",
                trade.rule_name or "—",
            )
        if pack.trades:
            out.append(header)
            out += trade_verdict_lines(pack)
        else:
            out.append(f"[bold]{pack.engine}[/bold] — no trades closed on {pack.on}")

    if result.quiet:
        # Deliberately a sentence, not an empty table. Most days are like this.
        out.append(
            "\n[bold]Nothing conclusive.[/bold] No population crossed a threshold on the "
            f"{packs[0].window_days if packs else 30}-day window."
        )
    else:
        for finding in result.findings:
            label = (
                "[yellow]HYPOTHESIS[/yellow]" if finding.hypothesis else "[green]FINDING[/green]"
            )
            lines = [
                f"\n{label} [bold]{finding.headline}[/bold]",
                f"  {finding.engine} · {finding.scope}: {finding.subject} · "
                f"n={finding.n} over {finding.window_days}d",
                f"  {finding.detail}",
            ]
            if finding.evidence:
                lines.append(
                    "  evidence: "
                    + " · ".join(f"{k} {v}" for k, v in sorted(finding.evidence.items()))
                )
            if finding.test:
                lines.append(f"  test: [cyan]{finding.test}[/cyan]")
            if finding.hypothesis:
                lines.append(
                    f"  [dim]Fewer than the {MIN_TRADES_FOR_FINDING} trades this would need to "
                    "act on. Run the test before believing it.[/dim]"
                )
            out.append("\n".join(lines))

    for caveat in result.caveats:
        out.append(f"[dim]· {caveat}[/dim]")
    return out


def ai_review_renderables(run) -> list:
    """The model's read of the day, printed after the arithmetic it was given.

    Deliberately below the deterministic findings and visually separate: what a
    detector computed and what a model concluded are different kinds of claim,
    and a reader has to be able to tell which is which at a glance.
    """
    review = run.review
    out: list = [
        "",
        f"[bold]The model's read[/bold]  [dim]({run.usage.model})[/dim]",
        review.summary,
    ]
    if review.nothing_conclusive and not review.findings:
        out.append("[dim]Nothing conclusive today.[/dim]")
    for finding in review.findings:
        label = "[yellow]HYPOTHESIS[/yellow]" if finding.hypothesis else "[green]FINDING[/green]"
        lines = [
            f"\n{label} [bold]{finding.headline}[/bold]",
            f"  {finding.engine} · {finding.scope}: {finding.subject} · n={finding.trades}",
            f"  {finding.rationale}",
        ]
        if finding.rests_on:
            lines.append("  rests on: " + " · ".join(finding.rests_on))
        lines.append(f"  test: [cyan]{finding.test}[/cyan]")
        out.append("\n".join(lines))
    if review.watch_next:
        out.append("\n[bold]Watch next[/bold]\n" + "\n".join(f"  · {w}" for w in review.watch_next))
    usage = run.usage
    cost = usage.cost_usd
    # The cache split is printed, not folded into the total: the cost argument
    # rests on it, and a run reading zero from the cache is paying full price
    # for its own history whatever the settings say.
    out.append(
        f"[dim]{usage.input_tokens:,} in ({usage.cache_read_tokens:,} cached, "
        f"{usage.cache_write_tokens:,} written to cache) / {usage.output_tokens:,} out over "
        f"{usage.requests} request(s)"
        + (f" · ${float(cost):.4f}" if cost is not None else " · set TRD_AI_PRICE_IN/_OUT for cost")
        + "[/dim]"
    )
    return out


def _edge_cell(m: Measure, unit: str = "R", places: int = 2) -> str:
    """An edge with its standard error; bold when it clears 2 SE."""
    if m.edge is None:
        return "—"
    se = f" ±{m.edge_se:.{places}f}" if m.edge_se is not None else ""
    text = f"{m.edge:+.{places}f}{unit}{se}"
    return f"[bold]{text}[/bold]" if m.significant else f"[dim]{text}[/dim]"


def _expectancy(value: Decimal | None) -> str:
    if value is None:
        return "—"
    color = "green" if value >= 0 else "red"
    return f"[bold {color}]{value:+.2f}R[/bold {color}]"


def engine_report_summary(stats: list[StrategyStat]) -> RenderableType:
    """The scorecard as a hero (all strategies) over one card per strategy.
    Under MIN_TRADES_FOR_FINDING closed trades a number is labelled a hypothesis."""
    trades = sum(s.trades for s in stats)
    wins = sum(s.wins for s in stats)
    losses = sum(s.losses for s in stats)
    pnl = sum((s.total_pnl for s in stats), Decimal(0))
    weighted = [(s.avg_r, s.trades) for s in stats if s.avg_r is not None and s.trades]
    overall = (
        sum((r * n for r, n in weighted), Decimal(0)) / sum(n for _, n in weighted)
        if weighted
        else None
    )
    label, bar = win_loss(wins, losses, 16)
    lines: list[RenderableType | None] = [
        Text.from_markup(f"{label}  {bar}"),
        Text.from_markup(
            f"[dim]expectancy[/dim] {_expectancy(overall)} [dim]per trade[/dim]   "
            f"[dim]P&L[/dim] {fmt_signed(pnl)}"
        ),
    ]
    if trades < MIN_TRADES_FOR_FINDING:
        lines.append(
            Text.from_markup(
                f"[yellow]⚠ {trades} closed trades — under {MIN_TRADES_FOR_FINDING}, "
                "read every number as a hypothesis[/yellow]"
            )
        )
    top = hero("Scorecard", lines, border=tone(pnl)[0], subtitle=f"{trades} closed trades")
    specs: list[tuple[str, list[Row], str]] = []
    for s in sorted(stats, key=lambda s: -(s.expectancy_r or Decimal(-99))):
        wl = win_loss(s.wins, s.losses, 10)
        rows: list[Row] = [
            wl,
            ("expectancy", _expectancy(s.expectancy_r)),
            (
                "avg win / loss",
                f"{fmt_signed_pct(s.avg_win_pct)} / {fmt_signed_pct(s.avg_loss_pct)}",
            ),
            ("P&L", fmt_signed(s.total_pnl)),
            ("open", str(s.open_trades)),
        ]
        color = "green" if (s.expectancy_r or 0) >= 0 else "red"
        specs.append((s.strategy, rows, color))
    return dashboard(top, *specs)


def _edge_verdict(m: Measure) -> str:
    if m.edge is None:
        return "[dim]not enough to measure[/dim]"
    if not m.significant:
        return "[yellow]≈ no edge over random[/yellow]"
    return (
        "[bold green]✓ beats random[/bold green]"
        if m.edge > 0
        else "[bold red]✗ worse than random[/bold red]"
    )


def edge_summary(report: EdgeReport) -> RenderableType:
    """Do the entries beat chance? One verdict, then one card per strategy."""
    o = report.overall
    top = hero(
        "Entry edge vs random",
        [
            Text.from_markup(f"[dim]net[/dim] {_edge_cell(o.net_r)}   {_edge_verdict(o.net_r)}"),
            Text.from_markup(
                f"[dim]{report.measured} taken signals x {report.samples} random entries, "
                f"{report.horizon_bars} bars ahead on {report.timeframe}[/dim]"
            ),
        ],
        border="green" if o.net_r.significant and (o.net_r.edge or 0) > 0 else "yellow",
    )
    specs: list[tuple[str, list[Row], str]] = []
    for g in report.by_strategy:
        specs.append(
            (
                g.label,
                [
                    ("n", str(g.signals)),
                    ("net", _edge_cell(g.net_r)),
                    ("2R first", _edge_cell(g.target_first_pct, unit="pt", places=1)),
                    ("", _edge_verdict(g.net_r)),
                ]
                + (
                    [("", f"[yellow]n < {MIN_TRADES_FOR_FINDING}: a hypothesis[/yellow]")]
                    if g.signals < MIN_TRADES_FOR_FINDING
                    else []
                ),
                "green" if g.net_r.significant and (g.net_r.edge or 0) > 0 else "blue",
            )
        )
    return dashboard(top, *specs)


def edge_table(report: EdgeReport) -> Table:
    """Taken entries beside random entries in the same name and session.

    Every edge is paired — taken minus the mean of that signal's own draws — and
    printed with its standard error. Bold clears 2 SE; dim does not, and dim is
    the expected answer for a rule with no edge.
    """
    table = Table(
        title=(
            f"Entry edge vs random — {report.measured} taken signals x {report.samples} "
            f"random entries each, {report.horizon_bars} bars ahead on {report.timeframe}"
        ),
        title_justify="left",
        caption="Each cell: taken minus random, ±1 SE. net = MFE + MAE. Bold = past 2 SE. "
        "Both sides' means: --json. 'trd learn entry-edge'",
        caption_justify="left",
    )
    table.add_column("Slice", style="bold", no_wrap=True)
    table.add_column("n", justify="right")
    table.add_column("Net", justify="right")
    table.add_column("MFE", justify="right")
    table.add_column("MAE", justify="right")
    table.add_column("2R first", justify="right")
    table.add_column("1R stop first", justify="right")
    table.add_column("At horizon", justify="right")

    def add(group: EdgeGroup) -> None:
        table.add_row(
            group.label,
            str(group.signals),
            _edge_cell(group.net_r),
            _edge_cell(group.mfe_r),
            _edge_cell(group.mae_r),
            _edge_cell(group.target_first_pct, unit="pt", places=1),
            _edge_cell(group.stop_first_pct, unit="pt", places=1),
            _edge_cell(group.forward_r),
        )

    add(report.overall)
    table.add_section()
    for group in report.by_strategy:
        add(group)
    if report.by_time:
        table.add_section()
        for group in report.by_time:
            add(group)
    return table


def _rotation_cell(stat: Stat) -> str:
    if stat.mean_edge_pct is None:
        return "—"
    se = f" ±{stat.se_pct:.2f}" if stat.se_pct is not None else ""
    text = f"{stat.mean_edge_pct:+.2f}%{se}"
    return f"[bold]{text}[/bold]" if stat.significant else f"[dim]{text}[/dim]"


def rotation_table(report: RotationReport, rows: int = 10) -> Table:
    """The full-book swap study: each slice's mean edge, then the newest swaps."""
    counts = ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in sorted(report.counts.items()))
    table = Table(
        title=(
            f"Rotation — {report.blocked_sessions} full-book sessions on {report.timeframe} "
            f"({report.max_positions} slots), {report.horizon_bars} bars ahead ({counts})"
        ),
        title_justify="left",
        caption=(
            f"Edge = candidate % - keep % - {report.cost_pct}% cost, ±1 SE. Bold = past 2 SE. "
            "Under 20 swaps = hypothesis. 'trd learn rotation'"
        ),
        caption_justify="left",
    )
    table.add_column("Slice", style="bold", no_wrap=True)
    table.add_column("n", justify="right")
    table.add_column("Edge (mean)", justify="right")
    table.add_column("Median", justify="right")
    table.add_column("Swap won", justify="right")
    table.add_column("Candidate", justify="right")
    table.add_column("Kept", justify="right")

    def add(stat: Stat) -> None:
        label = stat.label + (" [dim](hypothesis)[/dim]" if stat.hypothesis and stat.n else "")
        table.add_row(
            label,
            str(stat.n),
            _rotation_cell(stat),
            f"{stat.median_edge_pct:+.2f}%" if stat.median_edge_pct is not None else "—",
            f"{stat.wins}/{stat.n}" if stat.n else "—",
            f"{stat.mean_candidate_pct:+.2f}%" if stat.mean_candidate_pct is not None else "—",
            f"{stat.mean_keep_pct:+.2f}%" if stat.mean_keep_pct is not None else "—",
        )

    add(report.overall)
    if report.by_strategy:
        table.add_section()
        for stat in report.by_strategy:
            add(stat)
    if report.halves:
        table.add_section()
        for stat in report.halves:
            add(stat)
    return table


def rotation_rows_table(report: RotationReport, limit: int = 10) -> Table:
    table = Table(title="Newest full-book sessions", title_justify="left")
    for col in ("Session", "Signal", "Sold (R, held)", "Candidate", "Kept", "Edge", "Status"):
        table.add_column(col, justify="right" if col in ("Candidate", "Kept", "Edge") else "left")
    for row in sorted(report.rows, key=lambda r: r.session, reverse=True)[:limit]:
        sold = (
            f"{row.sold.symbol} ({row.sold.r_now:+.2f}R, {row.sold.sessions_held})"
            if row.sold
            else "—"
        )
        table.add_row(
            row.session.isoformat(),
            f"{row.symbol} {row.strategy}",
            sold,
            f"{row.candidate_pct:+.2f}% {row.candidate_exit}"
            if row.candidate_pct is not None
            else "—",
            f"{row.keep_pct:+.2f}%" if row.keep_pct is not None else "—",
            f"{row.edge_pct:+.2f}%" if row.edge_pct is not None else "—",
            row.status.replace("_", " "),
        )
    return table


def _lag_cell(stat: LagStat) -> str:
    if stat.mean_pct is None:
        return "—"
    se = f" ±{stat.se_pct:.2f}" if stat.se_pct is not None else ""
    text = f"{stat.mean_pct:+.2f}%{se}"
    return f"[bold]{text}[/bold]" if stat.significant else f"[dim]{text}[/dim]"


def _pct_cell(value: float | None) -> str:
    return f"{value:+.2f}%" if value is not None else "—"


def laggard_table(report: LaggardReport) -> Table:
    """The hot-day laggard study: per gap, the sell edge and laggards vs keepers."""
    table = Table(
        title=(
            f"Laggards on hot days — {report.start} to {report.end}, {report.trades} trades, "
            f"{report.hot_sessions} hot sessions, {report.any_hot.n} trades held through one"
        ),
        title_justify="left",
        caption=(
            f"Sell edge = minus what holding to the real exit did, minus {report.cost_pct}% "
            "cost, ±1 SE. Bold = past 2 SE. ✓ = past 2 SE with both halves agreeing. "
            "Vs keepers = laggards' hold minus keepers' hold (negative = laggards did worse). "
            "Under 20 = hypothesis."
        ),
        caption_justify="left",
    )
    table.add_column("Behind SPY", style="bold", no_wrap=True)
    table.add_column("n", justify="right")
    table.add_column("Sell edge", justify="right")
    table.add_column("Median", justify="right")
    table.add_column("Sale won", justify="right")
    table.add_column("Halves", justify="right")
    table.add_column("Vs keepers", justify="right")
    table.add_column("", justify="center")

    def row(label: str, stat: LagStat, halves: str = "", vs: str = "", ok: str = "") -> None:
        table.add_row(
            label + (" [dim](hypothesis)[/dim]" if stat.hypothesis and stat.n else ""),
            str(stat.n),
            _lag_cell(stat),
            _pct_cell(stat.median_pct),
            f"{stat.wins}/{stat.n}" if stat.n else "—",
            halves,
            vs,
            ok,
        )

    row("any hot day", report.any_hot)
    table.add_section()
    for s in report.slices:
        halves = " / ".join(_pct_cell(h.mean_pct) for h in s.halves) or "—"
        vs = "—"
        if s.diff_pct is not None:
            se = f" ±{s.diff_se_pct:.2f}" if s.diff_se_pct is not None else ""
            text = f"{s.diff_pct:+.2f}%{se}"
            vs = f"[bold]{text}[/bold]" if s.diff_significant else f"[dim]{text}[/dim]"
        row(f"≥ {s.gap_pts} pts", s.laggards, halves, vs, "✓" if s.significant else "")
    return table


def laggard_rows_table(report: LaggardReport, limit: int = 10) -> Table:
    table = Table(title="Biggest laggards", title_justify="left")
    for col in ("Session", "Name", "Day", "SPY", "Gap", "Then held", "Exit"):
        table.add_column(col, justify="left" if col in ("Session", "Name", "Exit") else "right")
    for r in sorted(report.rows, key=lambda r: r.gap_pts)[:limit]:
        table.add_row(
            r.session.isoformat(),
            f"{r.symbol} {r.strategy}",
            f"{r.day_pct:+.2f}%",
            f"{r.spy_pct:+.2f}%",
            f"{r.gap_pts:+.2f}",
            f"{r.hold_pct:+.2f}%",
            f"{r.exit_rule} {r.exit_date}",
        )
    return table


# ------------------------------------------------------------- allocation plan


def _pp(value: Decimal | None) -> str:
    if value is None:
        return "—"
    color = "green" if abs(value) < 1 else "yellow"
    return f"[{color}]{'+' if value >= 0 else ''}{value:.1f}pp[/{color}]"


def cash_flows_table(flows: list[CashFlow], balance: CashBalance) -> RenderableType:
    table = Table(title=f"Cash — {balance.account}", title_justify="left")
    table.add_column("Date")
    table.add_column("Kind")
    table.add_column("Amount", justify="right")
    table.add_column("Note")
    for f in flows:
        label = CASH_FLOW_LABELS[f.kind]
        if f.kind == CashFlowKind.FEE:
            label = f"[bold red]{label}[/bold red]"
        table.add_row(f"{f.occurred_at:%Y-%m-%d}", label, fmt_signed(f.signed), f.note or "")
    summary = Text.from_markup(
        f"deposits {fmt_money(balance.deposits)} · withdrawals {fmt_money(balance.withdrawals)}"
        + (
            f" · [bold red]advisory fees {fmt_money(balance.fees)}[/bold red]"
            if balance.fees
            else ""
        )
        + f" · bought {fmt_money(balance.bought)} · sold {fmt_money(balance.sold)}"
        f" · income {fmt_money(balance.income)}\n"
        f"[bold]cash {fmt_money(balance.cash)}[/bold]"
        + ("  [red]negative — a deposit is missing?[/red]" if balance.cash < 0 else "")
    )
    return Group(table, summary)


def _alloc_cash_rows(view: AllocView) -> list[Row]:
    """What the waiting cash earns, and what is set aside for paced buys."""
    plan = view.plan
    cash: list[Row] = []
    cy = plan.cash_yield
    if cy is not None:
        age = (view.as_of.date() - cy.as_of).days
        cash.append((f"in {cy.fund}", f"[green]{cy.yield_pct:.2f}%[/green]"))
        cash.append(("≈ a month", fmt_signed(view.cash_monthly_interest)))
        cash.append(("earned so far", fmt_money(view.cash_interest_earned)))
        cash.append(
            ("rate as of", f"[yellow]{cy.as_of} ({age}d)[/yellow]" if age > 35 else str(cy.as_of))
        )
    if view.reserved_cash:
        names = ", ".join(p.symbol for p in view.paced)
        cash.append((f"set aside {names}", fmt_money(view.reserved_cash)))
    return cash


def _alloc_next_rows(view: AllocView) -> list[Row]:
    """The next paced instalment(s) and the next live tranche, with days to go."""
    nxt: list[Row] = []
    today = view.as_of.date()
    for p in view.paced:
        if p.next_date is not None:
            nxt.append(
                (
                    f"🚀 {p.symbol}",
                    f"{fmt_money(p.instalment)} [dim]{p.next_date:%b %d} · "
                    f"{(p.next_date - today).days}d[/dim]",
                )
            )
    upcoming = next(
        (p for p in view.progress if p.state in ("planned", "partial", "overdue", "postponed")),
        None,
    )
    if upcoming is not None:
        m = upcoming.milestone
        days = (m.due_date - today).days
        label = "initial" if m.seq == 0 else f"#{m.seq}"
        when = (
            f"[red]overdue {-days}d[/red]"
            if days < 0
            else f"[dim]{m.due_date:%b %d} · {days}d[/dim]"
        )
        nxt.append((f"🗓 tranche {label}", f"{fmt_money(m.amount)} {when}"))
    return nxt


def alloc_view_summary(view: AllocView) -> RenderableType:
    """Where the plan stands in one glance: a hero (deposits → worth, vs SPY,
    how much is deployed) over Money, Cash, Drift and Next cards."""
    plan = view.plan
    kind = " · ".join(x for x in (plan.account_kind, plan.brokerage) if x)
    subtitle = plan.account + (f" · {kind}" if kind else "")
    deposits = view.cash.net_deposits
    worth = view.total_value

    lines: list[RenderableType | None] = []
    if worth is None:
        lines.append(
            Text.from_markup(
                f"[bold red]value unknown[/bold red] — no price for {', '.join(view.unpriced)} "
                "[dim](never counted as zero)[/dim]"
            )
        )
        border = "red"
    else:
        lines.append(
            change_line(deposits, worth, pct=view.simple_return_pct, start_label="deposited")
        )
        spy_pct = (
            (view.benchmark_value - deposits) / deposits * 100
            if view.benchmark_value is not None and deposits
            else None
        )
        lines.append(versus("SPY", view.simple_return_pct, spy_pct))
        border, _ = tone(view.gain)
    in_funds = view.deployed
    to_go = view.remaining_to_deploy
    total = in_funds + to_go
    if total > 0:
        share = float(in_funds / total)
        lines.append(
            Text.from_markup(
                f"[dim]deployed[/dim] {gauge(share, 24, 'cyan')} [cyan]{share * 100:.0f}%[/cyan]"
                f"  [dim]{fmt_money(in_funds)} in funds · {fmt_money(to_go)} still to invest[/dim]"
            )
        )
    top = hero(plan.name, lines, border=border, subtitle=subtitle)

    money: list[Row] = []
    if worth is not None:
        money.append(("worth", f"[bold]{fmt_money(worth)}[/bold]"))
    money.append(("deposited", fmt_money(deposits)))
    if view.holdings_value is not None:
        money.append(("in funds", fmt_money(view.holdings_value)))
    money.append(("cash", fmt_money(view.cash.cash)))
    if view.gain is not None:
        money.append(("gain", fmt_signed(view.gain)))
    if view.day_change is not None:
        money.append(("today", fmt_signed(view.day_change)))
    if view.xirr is not None:
        money.append(("XIRR", f"{view.xirr * 100:+.2f}%/yr"))

    cash = _alloc_cash_rows(view)

    drift: list[Row] = []
    for r in view.rows:
        if r.drift_pp is None:
            continue
        color = severity(r.drift_pp, float(plan.drift_threshold) / 2, float(plan.drift_threshold))
        drift.append(
            (
                r.symbol,
                f"{gauge(float(abs(r.drift_pp)) / float(plan.drift_threshold), 8, color)} "
                f"[{color}]{r.drift_pp:+.1f}pp[/{color}]",
            )
        )
    if drift:
        worst = max(abs(r.drift_pp) for r in view.rows if r.drift_pp is not None)
        drift.append(
            (
                "",
                f"[green]✓ all within ±{plan.drift_threshold:g}pp[/green]"
                if worst < plan.drift_threshold
                else "[red]✗ rebalance due[/red]",
            )
        )

    nxt = _alloc_next_rows(view)

    return dashboard(
        top,
        ("💰 Money", money, "cyan"),
        ("💵 Cash", cash, "green"),
        ("🎯 Drift", drift, "magenta"),
        ("⏭ Next", nxt, "blue"),
    )


def _day_verdict(pct: Decimal) -> tuple[str, str]:
    """(label, colour) for the day — the same thresholds as the Telegram report."""
    if pct <= -ALLOC_BIG_PCT:
        return "🩸 BAD DAY", "bold red"
    if pct <= -ALLOC_FLAT_PCT:
        return "🔴 DOWN DAY", "red"
    if pct < ALLOC_FLAT_PCT:
        return "⚪ FLAT DAY", "white"
    if pct < ALLOC_BIG_PCT:
        return "🟢 GOOD DAY", "green"
    return "🚀 GREAT DAY", "bold green"


def alloc_report_renderables(report: AllocReport) -> list[RenderableType]:
    """`trd alloc report` in the terminal: the day's verdict and the scoreboard
    as panels. The Telegram message is the same report as HTML; --json is the model."""
    view = report.view
    spy = next((b for b in report.benchmarks if b.symbol == "SPY"), None)
    lines: list[RenderableType | None] = []
    change, pct = view.day_change, report.account.today_pct
    border = "yellow"
    if change is None or pct is None:
        lines.append(
            Text.from_markup(
                "[yellow]⚠ can't score today — a holding has no previous close[/yellow]"
            )
        )
    else:
        label, style = _day_verdict(pct)
        border, arrow = tone(change)
        lines.append(
            Text.from_markup(
                f"[{style}]{label}   {arrow} {fmt_signed(change)}  ({pct:+.2f}%)[/{style}]"
            )
        )

    def against(prefix: str, own: Decimal | None, bench: Decimal | None, name: str) -> Text | None:
        verdict = versus(name, own, bench)
        if verdict is None:
            return None
        return Text.from_markup(f"[dim]{prefix}[/dim] {fmt_signed_pct(own)}  ").append_text(verdict)

    if spy is not None:
        lines.append(
            against(
                "your funds", report.invested.today_pct, spy.invested.today_pct, "S&P 500 today"
            )
        )
    if report.account.value is not None:
        lines.append(
            change_line(
                report.account.base,
                report.account.value,
                pct=report.account.return_pct,
                start_label="since funding",
            )
        )
    if spy is not None:
        lines.append(
            against(
                "funds since bought", report.invested.return_pct, spy.invested.return_pct, "S&P 500"
            )
        )
    top = hero(view.plan.name, lines, border=border, subtitle=f"{report.today:%a %b %d}")

    funds: list[Row] = [("", "[dim]today[/dim]", "[dim]since bought[/dim]", "[dim]weight[/dim]")]
    for f in report.funds:
        weight = (
            "—"
            if f.weight_pct is None
            else "<1%"
            if 0 < f.weight_pct < 1
            else f"{f.weight_pct:.0f}%"
        )
        funds.append(
            (
                f"🚀 {f.symbol}" if f.paced else f.symbol,
                fmt_signed_pct(f.today_pct),
                fmt_signed_pct(f.gain_pct),
                f"[dim]{weight}[/dim]",
            )
        )

    board: list[tuple[str, Decimal | None]] = [
        ("You (all)", report.account.return_pct),
        ("You (invested)", report.invested.return_pct),
    ] + [(b.short, b.invested.return_pct) for b in report.benchmarks]
    known = [v for _, v in board if v is not None]
    best = max(known) if known else None
    scoreboard: list[Row] = [
        (
            ("🏆 " if v is not None and v == best else "") + name,
            fmt_signed_pct(v),
        )
        for name, v in board
    ]

    markets: list[Row] = [
        (b.short, fmt_signed_pct(b.invested.today_pct))
        for b in report.benchmarks
        if b.symbol is not None
    ]
    cash = _alloc_cash_rows(view)
    if report.cash_pct is not None:
        cash.insert(0, ("share of account", f"{report.cash_pct:.0f}%"))
    out: list[RenderableType] = [
        dashboard(
            top,
            ("📊 Funds", funds, "cyan"),
            ("🏁 Since you started", scoreboard, "magenta"),
            ("🌍 Markets today", markets, "blue"),
        ),
        cards(("💵 Cash", cash, "green"), ("⏭ Next", _alloc_next_rows(view), "yellow")),
        Text.from_markup(
            "[dim]Scoreboard: the same dollars on the same days in each index. "
            "Planning aid, not advice.[/dim]"
        ),
    ]
    return out


def alloc_view_renderables(view: AllocView) -> list[RenderableType]:
    stale = (
        f"[dim]as of {view.as_of:%Y-%m-%d %H:%M}"
        + (f" · [yellow]stale prices: {', '.join(view.stale)}[/yellow]" if view.stale else "")
        + "[/dim]"
    )
    table = Table(title="Allocation", title_justify="left")
    for col, just in [
        ("Symbol", "left"),
        ("Target", "right"),
        ("Target $", "right"),
        ("Shares", "right"),
        ("Value", "right"),
        ("Gain", "right"),
        ("Of funds", "right"),
        ("Target", "right"),
        ("Drift", "right"),
        ("", "left"),
    ]:
        table.add_column(col, justify="right" if just == "right" else "left")
    paced = {p.symbol for p in view.paced}
    for r in view.rows + view.other_holdings:
        in_plan = r in view.rows
        if r.symbol == "CASH":
            value = fmt_money(view.cash.cash)
        else:
            value = (
                fmt_money(r.value)
                if r.value is not None or r.quantity == 0
                else "[red]no price[/red]"
            )
        table.add_row(
            r.symbol + (" [yellow](not in plan)[/yellow]" if not in_plan else ""),
            f"{r.target_pct.normalize():f}%" if in_plan else "—",
            fmt_money(r.target_value) if in_plan else "—",
            fmt_qty(r.quantity) if r.quantity else "—",
            value,
            fmt_signed(r.gain),
            f"{r.invested_pct:.1f}%" if r.invested_pct is not None else "—",
            f"{r.invested_target_pct:.1f}%" if r.invested_target_pct is not None else "—",
            _pp(r.drift_pp),
            "[cyan]paced[/cyan]"
            if r.symbol in paced
            else {
                "underweight": "[yellow]under[/yellow]",
                "overweight": "[yellow]over[/yellow]",
            }.get(r.action or "", "[green]ok[/green]" if r.action else ""),
        )
    sched = Table(title="Deployment schedule", title_justify="left")
    for col in ("#", "Due", "Planned", "Into funds", "Invested", "State", "Note"):
        sched.add_column(
            col, justify="right" if col in ("Planned", "Into funds", "Invested") else "left"
        )
    colors = {"completed": "green", "partial": "yellow", "overdue": "red", "cancelled": "dim"}
    for p in view.progress:
        m = p.milestone
        c = colors.get(p.state, "white")
        sched.add_row(
            "initial" if m.seq == 0 else str(m.seq),
            f"{m.due_date:%Y-%m-%d}",
            fmt_money(m.amount),
            fmt_money(p.fund_target),
            fmt_money(p.invested_toward),
            f"[{c}]{p.state}[/{c}]",
            m.note or "",
        )
    out: list[RenderableType] = [alloc_view_summary(view), Text.from_markup(stale), table]
    if view.paced:
        pt = Table(title="Paced (bought monthly, outside the tranches)", title_justify="left")
        for col in (
            "Symbol",
            "Earmark",
            "Each",
            "Due so far",
            "Bought",
            "Behind",
            "Reserved",
            "Next",
        ):
            pt.add_column(col, justify="left" if col == "Symbol" else "right")
        for row in view.paced:
            pt.add_row(
                row.symbol,
                fmt_money(row.earmark),
                fmt_money(row.instalment),
                f"{fmt_money(row.due_to_date)} ({row.instalments_due}/{row.months})",
                fmt_money(row.invested),
                f"[yellow]{fmt_money(row.behind)}[/yellow]" if row.behind else "—",
                fmt_money(row.reserved),
                f"{row.next_date:%Y-%m-%d}" if row.next_date else "—",
            )
        out.append(pt)
        for row in view.paced:
            if row.offset:
                out.append(
                    Text.from_markup(
                        f"[dim]{row.symbol}: {fmt_money(row.offset)} bought before it was "
                        "re-paced counts as done; the instalments spread the rest.[/dim]"
                    )
                )
    if view.progress:
        out.append(sched)
        if view.plan.scheduled != view.plan.capital:
            out.append(
                Text.from_markup(
                    f"[yellow]schedule totals {fmt_money(view.plan.scheduled)}, capital is "
                    f"{fmt_money(view.plan.capital)}[/yellow]"
                )
            )
    else:
        out.append(Text.from_markup("[dim]no schedule yet — trd alloc schedule[/dim]"))
    out.append(
        Text.from_markup(
            "[dim]Of funds = share of the money in funds; drift is measured there, against the "
            "targets renormalised without CASH, so cash waiting to be deployed is not "
            "'underweight everything'. Planning aid, not advice.[/dim]"
        )
    )
    return out


def proposal_renderables(p: Proposal) -> list[RenderableType]:
    table = Table(
        title=f"Proposal — {fmt_money(p.amount)} ({p.mode}) · a suggestion, not an order",
        title_justify="left",
    )
    for col in ("Fund", "Amount", "≈ Shares", "@ Price", "Of funds now", "After", "Target"):
        table.add_column(col, justify="left" if col == "Fund" else "right")
    for leg in p.legs:
        table.add_row(
            leg.symbol,
            fmt_money(leg.amount),
            fmt_qty(leg.shares) if leg.shares is not None else "—",
            fmt_money(leg.price),
            f"{leg.weight_before:.1f}%" if leg.weight_before is not None else "—",
            f"{leg.weight_after:.1f}%" if leg.weight_after is not None else "—",
            f"{leg.target_pct:.1f}%" if leg.target_pct is not None else "—",
        )
    lines = [f"cash recorded: {fmt_money(p.cash_available)}"] + [f"• {n}" for n in p.notes]
    out: list[RenderableType] = [table]
    if p.paced_due:
        due = Table(title="Paced instalments due — buy alongside", title_justify="left")
        for col in ("Symbol", "Amount", "≈ Shares", "@ Price"):
            due.add_column(col, justify="left" if col == "Symbol" else "right")
        for leg in p.paced_due:
            due.add_row(
                leg.symbol,
                fmt_money(leg.amount),
                fmt_qty(leg.shares) if leg.shares is not None else "—",
                fmt_money(leg.price),
            )
        out.append(due)
    lines.append(
        "[dim]Shares are estimates at the quote shown; the fill decides. Edit any leg with "
        "--set SYMBOL=AMOUNT. Record what you actually bought with 'trd buy'.[/dim]"
    )
    return [*out, Text.from_markup("\n".join(lines))]


def performance_summary(perf: EnginePerformance) -> RenderableType:
    """The lifetime summary: a headline panel over Money, Trades and Risk cards."""
    color, _ = tone(perf.net)
    spark = None
    if perf.sessions:
        worths = [s.worth for s in perf.sessions]
        above = perf.peak > perf.capital
        peak_at = next((i for i, w in enumerate(worths) if w == perf.peak), None)
        spark = sparkline(worths, peak_at if above else None)
        spark.append(
            f"  {perf.sessions[0].date:%m-%d} → {perf.sessions[-1].date:%m-%d}", style="dim"
        )
        if above:
            spark.append(f"   ★ peak {fmt_money(perf.peak)} {perf.peak_date:%m-%d}", style="gold1")
    top = hero(
        "Since the start",
        [
            change_line(perf.capital, perf.worth, pct=perf.return_pct),
            versus(perf.benchmark, perf.return_pct, perf.benchmark_return_pct),
            spark,
        ],
        border=color,
        subtitle=str(perf.started),
    )

    money: list[Row] = [
        ("capital", fmt_money(perf.capital)),
        ("worth", f"[bold]{fmt_money(perf.worth)}[/bold]"),
        ("booked", fmt_signed(perf.realized)),
        ("still open", fmt_signed(perf.unrealized)),
    ]

    trades: list[Row] = [win_loss(perf.won, perf.lost)]
    for label, trade, icon in (("best", perf.best_trade, "🏆"), ("worst", perf.worst_trade, "💀")):
        if trade is None:
            continue
        r = f" {trade.r:+.1f}R" if trade.r is not None else ""
        trades.append((f"{icon} {label}", f"[bold]{trade.symbol}[/bold] {fmt_signed(trade.pnl)}"))
        trades.append(
            (
                "",
                f"{fmt_signed_pct(trade.pnl_pct)}[dim]{r} · "
                f"{trade.opened:%m-%d}→{trade.closed:%m-%d}"
                + (f" · {trade.exit_rule}" if trade.exit_rule else "")
                + "[/dim]",
            )
        )

    dd_color = severity(perf.max_drawdown_pct, 5, 15)
    risk: list[Row] = [
        (
            "peak",
            f"[gold1]{fmt_money(perf.peak)}[/gold1] [dim]{perf.peak_date:%m-%d}[/dim]"
            if perf.peak > perf.capital
            else "[dim]never above capital[/dim]",
        ),
        (
            "max drawdown",
            f"{gauge(float(abs(perf.max_drawdown_pct)) / 25, 10, dd_color)} "
            f"[{dd_color}]{perf.max_drawdown_pct:.1f}%[/{dd_color}]",
        ),
    ]
    if perf.best is not None and perf.worst is not None:
        risk.append(
            ("best day", f"{fmt_signed(perf.best.day_change)} [dim]{perf.best.date:%m-%d}[/dim]")
        )
        risk.append(
            ("worst day", f"{fmt_signed(perf.worst.day_change)} [dim]{perf.worst.date:%m-%d}[/dim]")
        )
    return dashboard(
        top,
        ("💰 Money", money, "cyan"),
        ("🎯 Trades", trades, "magenta"),
        ("🌊 Risk", risk, "blue"),
    )


def engine_performance_renderables(
    perf: EnginePerformance, days: int | None = None
) -> list[RenderableType]:
    """An engine's worth session by session, then the lifetime summary.

    The table is what moved; the summary is where that leaves the money. The
    summary is lifetime whatever `days` trims from the table, because a return
    quoted over a window the reader did not choose is a different number.
    """
    sessions = perf.sessions
    if days is not None:
        cutoff = date.today() - timedelta(days=days)
        sessions = [s for s in sessions if s.date >= cutoff]
    table = Table(
        title=f"Engine performance — {perf.account} ({perf.mode}) · ${perf.capital:,.2f} capital",
        title_justify="left",
    )
    table.add_column("Session")
    table.add_column("Worth", justify="right")
    table.add_column("Day", justify="right")
    table.add_column("Day %", justify="right")
    table.add_column("Since start", justify="right")
    table.add_column(perf.benchmark, justify="right")
    table.add_column("Drawdown", justify="right")
    table.add_column("Booked", justify="right")
    table.add_column("Trades", justify="right")
    table.add_column("Held")
    for s in sessions:
        trades = " ".join(
            part
            for part in (f"{s.buys}B" if s.buys else "", f"{s.sells}S" if s.sells else "")
            if part
        )
        table.add_row(
            f"{s.date:%a %m-%d}" + (" [yellow]*[/yellow]" if s.provisional else ""),
            fmt_money(s.worth),
            fmt_signed(s.day_change),
            fmt_signed_pct(s.day_change_pct),
            fmt_signed_pct(s.since_start_pct),
            fmt_signed_pct(s.benchmark_since_start_pct),
            f"{s.drawdown_pct:.1f}%" if s.drawdown_pct < 0 else "[dim]peak[/dim]",
            fmt_signed(s.realized) if s.sells else "[dim]—[/dim]",
            trades or "[dim]—[/dim]",
            " ".join(s.held),
        )

    summary = performance_summary(perf)
    out: list[RenderableType] = [table, summary]
    if any(s.provisional for s in sessions):
        out.append(
            Text(
                "* today: marked at the latest stored bar — final after the close sync (16:05).",
                style="yellow",
            )
        )
    if perf.unpriced:
        out.append(
            Text(
                f"Left out: sessions holding {', '.join(perf.unpriced)} with no stored close "
                "('trd sync').",
                style="yellow",
            )
        )
    out.append(
        Text(
            "Worth = capital replayed through every fill + holdings at the close, so a sale "
            "never moves it. 'trd learn engine-performance'.",
            style="dim",
        )
    )
    return out


# ----------------------------------------------------------- human slots (SB-1742)


def human_renderables(view: HumanView) -> list[RenderableType]:
    """`trd engine human`: the sleeve in one glance, its cash, then its positions."""
    sleeve = view.sleeve
    if sleeve is None:
        return [
            Text(
                "No human slots on this engine. Create them: "
                "trd engine human set --slots 2 --capital C"
            )
        ]
    free = max(0, sleeve.slots - view.used - view.open_buys)
    net = view.realized + view.unrealized
    lines: list[RenderableType | None] = [
        Text.from_markup(
            f"slots [bold]{gauge(view.used / sleeve.slots if sleeve.slots else 0, sleeve.slots)}"
            f"[/bold] {view.used}/{sleeve.slots} held"
            + (f" · {view.open_buys} buy(s) in flight" if view.open_buys else "")
            + f" · room for {free}"
        ),
        Text.from_markup(
            f"realized {fmt_signed(view.realized)}   unrealized {fmt_signed(view.unrealized)}"
            f"   net [{tone(net)[0]}]{tone(net)[1]} {fmt_signed(net)}[/]"
        ),
        Text.from_markup("[red bold]HALTED[/red bold] " + escape(sleeve.halt_reason or ""))
        if sleeve.halted
        else None,
    ]
    top = hero("Human slots", lines, border="red" if sleeve.halted else "cyan")
    money: list[Row] = [
        ("capital (human)", fmt_money(sleeve.capital)),
        ("per slot", fmt_money(sleeve.size)),
        ("engine sleeve", fmt_money(view.engine_capital)),
        ("total capital", fmt_money(view.capital_total)),
    ]
    cash_rows: list[Row] = []
    if view.cash is not None:
        cash = view.cash
        cash_rows = [
            ("buying power", fmt_money(cash.buying_power.quantize(Decimal("0.01"), ROUND_DOWN))),
            ("settled", fmt_money(cash.settled)),
            ("unsettled", fmt_money(cash.unsettled)),
            ("bridge", fmt_money(cash.bridge) if cash.bridge else "off"),
        ]
    pct = sleeve.percent_exits()
    guard_rows: list[Row] = [
        (
            "exits",
            f"stop -{pct[0].normalize():f}% · target +{pct[1].normalize():f}%"
            if pct is not None
            else "engine plan (ATR)",
        ),
        (
            "hot day",
            (
                f"target at least +{sleeve.hot_target().normalize():f}%"
                if sleeve.hot_target() > 0
                else "off"
            )
            + "".join(
                f" · {sym} {f'+{pct.normalize():f}%' if pct > 0 else 'off'}"
                for sym, pct in sorted(view.hot_targets.items())
            ),
        ),
        ("loss stop", f"-{fmt_money(sleeve.max_loss)}" if sleeve.max_loss else "off"),
        ("status", "[red]halted[/red]" if sleeve.halted else "[green]buying[/green]"),
    ]
    card = view.scorecard
    score_rows: list[Row] = (
        [
            ("trades", str(card.trades)),
            win_loss(card.wins, card.losses, 10),
            ("avg win", fmt_signed(card.avg_win) if card.avg_win is not None else "—"),
            ("avg loss", fmt_signed(card.avg_loss) if card.avg_loss is not None else "—"),
            ("net", f"[{tone(card.net)[0]}]{fmt_signed(card.net)}[/]"),
        ]
        if card.trades
        else [("trades", "none closed yet")]
    )
    out: list[RenderableType] = [
        dashboard(
            top,
            ("💰 Sleeve", money, "cyan"),
            ("💵 Cash", cash_rows, "green"),
            ("🛑 Guard", guard_rows, "yellow"),
            ("🎯 Scorecard", score_rows, "magenta"),
        )
    ]
    if view.positions:
        table = Table(title="Human positions — the engine runs the exits", title_justify="left")
        for col, just in (
            ("Symbol", "left"),
            ("Opened", "left"),
            ("Qty", "right"),
            ("Entry", "right"),
            ("Now", "right"),
            ("Stop", "right"),
            ("Target", "right"),
            ("P&L", "right"),
            ("R", "right"),
            ("Let run", "center"),
        ):
            table.add_column(col, justify=just)  # type: ignore[arg-type]
        for row in view.positions:
            p = row.position
            pnl = p.pnl_at(row.price)
            r = p.r_multiple_at(row.price)
            running = row.instrument.symbol in view.let_run
            table.add_row(
                row.instrument.symbol,
                f"{p.opened_at:%m-%d %H:%M}",
                fmt_qty(p.remaining_quantity),
                fmt_money(p.entry_price),
                fmt_money(row.price),
                fmt_money(p.stop_price),
                "[dim]off[/dim]" if running else fmt_money(p.target_price),
                fmt_signed(pnl),
                f"{r:+.2f}R" if r is not None else "—",
                "🏃 yes" if running else "—",
            )
        out.append(table)
    return out


def order_shape(intent: OrderIntent) -> str:
    """What kind of order an intent is, for the line that states it (SB-1964)."""
    if intent.limit_price is not None:
        session = "overnight" if intent.market_hours == ALL_DAY_HOURS else "after-hours"
        return f"an {session} LIMIT order at {fmt_money(intent.limit_price)}, whole shares"
    return "the order is market"


def order_timing_line(intent: OrderIntent) -> str:
    """When the runner places an intent and when it lapses (SB-1964)."""
    if intent.limit_price is not None:
        return (
            "Nothing is traded yet. The live runner places it on its next pass; then "
            "[bold]approve it in your broker app[/bold]. Unfilled by "
            f"{intent.lapses_at:%H:%M} ET it lapses. Outside the session the book is thin and "
            "nothing watches the stop until the 09:30 scan."
        )
    if intent.not_before is not None:
        when = f"{intent.not_before:%a %b %-d %H:%M}"
        lapses = f"{intent.lapses_at:%H:%M}"
        return (
            f"Queued for the open: the live runner places it at {when} ET as a market "
            "order (fractional shares trade in the regular session only). "
            "[bold]Approve it in your broker app[/bold] then. "
            f"It lapses at {lapses} ET that day; the open may differ from the price seen now."
        )
    return (
        "Nothing is traded yet. The live runner places it on its next pass; then "
        "[bold]approve it in your broker app[/bold]. It expires at "
        f"{intent.lapses_at:%H:%M} ET today."
    )


def human_buy_lines(result: HumanBuy) -> list[str]:
    intent = result.intent.intent
    lines = [
        f"Queued [bold]BUY {result.symbol} {intent.quantity.normalize():f}[/bold] sh "
        f"(~{fmt_money(intent.notional)} @ {fmt_money(intent.ref_price)}, a reference — "
        f"{order_shape(intent)}) as intent #{intent.id}, human slot.",
        f"Plan: stop {fmt_money(intent.stop_price)} · target {fmt_money(intent.target_price)} — "
        "the engine manages the exit from the fill on (stop and target re-derived from it).",
        order_timing_line(intent),
    ]
    lines.append(
        "[dim]Unplaced 30 minutes after it becomes actionable it goes stale and is withheld.[/dim]"
    )
    if result.atr_sessions < ATR_PERIOD:
        lines.append(
            f"[yellow]Young listing: the stop is sized off ATR over {result.atr_sessions} "
            f"sessions, not {ATR_PERIOD} — a short, noisy average.[/yellow]"
        )
    if result.backfilled:
        lines.append(f"[dim]Pulled {result.backfilled} bars of history for {result.symbol}.[/dim]")
    return lines


# ----------------------------------------------------- human-slot brief (SB-1754)

_STATE_MARK = {
    True: "[green]✓ on[/green]",
    False: "[dim]✗ off[/dim]",
    None: "[yellow]? unknown[/yellow]",
}


def _pct(value: Decimal | None) -> str:
    return "—" if value is None else f"{value:+.1f}%"


def human_brief_renderables(brief: HumanBrief) -> list[RenderableType]:
    """`trd engine human brief`: market state, then stretched names that turned."""
    state = brief.state
    if state.as_of is None:
        return [Text("No S&P 500 bars stored in this home — run 'trd sync' first.")]
    known = state.known_count
    sleeve = brief.sleeve
    if not sleeve.configured:
        slots = "[dim]no human slots on this engine[/dim]"
    elif sleeve.halted:
        slots = "[red bold]human sleeve HALTED[/red bold] " + escape(sleeve.halt_reason or "")
    else:
        slots = (
            f"human slots: room for [bold]{sleeve.free}[/bold] of {sleeve.slots}"
            f" · {fmt_money(sleeve.size)} per slot"
        )
    share = state.on_count / known if known else 0
    lines: list[RenderableType | None] = [
        Text.from_markup(
            f"bounce signals on [bold]{gauge(share, max(known, 1))}[/bold] "
            f"{state.on_count} of {known}"
            + (f" · {len(state.signals) - known} unknown" if known < len(state.signals) else "")
        ),
        Text.from_markup(
            f"S&P 500 {fmt_money(state.spy_close)} · {_pct(state.spy_vs_200_pct)} vs 200-day"
            f" · {_pct(state.spy_off_high_pct)} off high"
            + (f" · VIX {state.vix:.1f}" if state.vix is not None else "")
        ),
        Text.from_markup(slots),
    ]
    out: list[RenderableType] = [
        Text(""),
        hero(
            "Human-slot brief",
            lines,
            border="green" if state.on_count >= 4 else "yellow" if state.on_count >= 2 else "cyan",
            subtitle=f"as of {state.as_of:%a %b %-d}",
        ),
    ]

    signals = Table(title="🧭 Market state — is a bounce confirmed?", title_justify="left")
    signals.add_column("Signal", style="bold")
    signals.add_column("State")
    signals.add_column("What the bars show")
    signals.add_column("Meaning", style="dim")
    for sig in state.signals:
        signals.add_row(sig.name, _STATE_MARK[sig.on], escape(sig.detail), escape(sig.meaning))
    out.append(signals)

    title = (
        f"🔎 Stretched and turned — {len(brief.candidates)} shown, "
        f"{brief.stretched} of {brief.screened} names stretched"
    )
    if brief.candidates:
        table = Table(title=title, title_justify="left")
        table.add_column("Symbol", style="bold")
        table.add_column("Close", justify="right")
        table.add_column("vs 200d", justify="right")
        table.add_column("Off high", justify="right")
        table.add_column("Stop", justify="right")
        table.add_column("Target", justify="right")
        table.add_column("Risk", justify="right")
        table.add_column("Earnings")
        table.add_column("Why")
        for c in brief.candidates:
            earnings = "—"
            if c.earnings_on is not None:
                earnings = f"{c.earnings_on:%b %-d}"
                if c.earnings_in_window:
                    earnings = f"[yellow]⚠ {earnings} (in the hold)[/yellow]"
            table.add_row(
                c.symbol,
                fmt_money(c.close),
                _pct(c.stretch_200_pct),
                _pct(c.off_high_pct),
                fmt_money(c.stop_price),
                fmt_money(c.target_price),
                fmt_money(c.risk) if c.risk is not None else "—",
                earnings,
                escape(c.reason),
            )
        out.append(table)
    else:
        out.append(Text.from_markup(f"[bold]{title}[/bold]\n  [dim]None has turned yet.[/dim]"))

    if brief.watching:
        watch = Table(title="👀 Stretched, not turned — waiting", title_justify="left")
        watch.add_column("Symbol", style="bold")
        watch.add_column("Close", justify="right")
        watch.add_column("vs 200d", justify="right")
        watch.add_column("Off high", justify="right")
        for w in brief.watching:
            watch.add_row(
                w.symbol, fmt_money(w.close), _pct(w.stretch_200_pct), _pct(w.off_high_pct)
            )
        out.append(watch)

    if brief.excluded:
        rows = "\n".join(f"  {escape(x.symbol)} — {escape(x.why)}" for x in brief.excluded)
        out.append(Text.from_markup(f"[bold]Set aside[/bold]\n[dim]{rows}[/dim]"))
    out.extend(green_dots_renderables(brief.dots))
    notes = [*brief.caveats]
    if brief.short_history:
        notes.append(
            f"{brief.short_history} name(s) lack 200 sessions of bars and were not screened."
        )
    if brief.candidates:
        notes.append("To act on one: trd engine human buy SYM (session hours only).")
    out.append(Text.from_markup("\n".join(f"[dim]· {escape(n)}[/dim]" for n in notes)))
    return out


def green_dots_renderables(dots: GreenDots) -> list[RenderableType]:
    """The green-dot table (SB-2302): the brief's section and `human dots`."""
    title = f"🟢 Green dots — {dots.fired} of {dots.screened} names"
    if dots.as_of is not None:
        title += f" · {dots.as_of:%a %b %-d}"
    out: list[RenderableType] = []
    if dots.dots:
        table = Table(title=title, title_justify="left")
        table.add_column("Symbol", style="bold")
        table.add_column("Close", justify="right")
        table.add_column("vs 200d", justify="right")
        table.add_column("Stop", justify="right")
        table.add_column("Target", justify="right")
        table.add_column("Risk", justify="right")
        table.add_column("Earnings")
        table.add_column("Note")
        for d in dots.dots:
            earnings = "—"
            if d.earnings_on is not None:
                earnings = f"{d.earnings_on:%b %-d}"
                if d.earnings_in_window:
                    earnings = f"[yellow]⚠ {earnings} (in the hold)[/yellow]"
            table.add_row(
                d.symbol,
                fmt_money(d.close),
                _pct(d.above_200_pct),
                fmt_money(d.stop_price),
                fmt_money(d.target_price),
                fmt_money(d.risk) if d.risk is not None else "—",
                earnings,
                f"[dim]{escape(d.owner)}[/dim]" if d.owner else "",
            )
        out.append(table)
    else:
        out.append(Text.from_markup(f"[bold]{title}[/bold]\n  [dim]None fired.[/dim]"))
    notes = []
    if dots.provisional:
        notes.append(
            "Provisional: today's bar is the morning price — a dot can vanish by the close."
        )
    if dots.flush:
        notes.append(
            f"Dots on {dots.fired} of {dots.screened} names at once: a market-wide dip and "
            "bounce, when one dot means least."
        )
    if dots.fired > len(dots.dots):
        notes.append(f"+{dots.fired - len(dots.dots)} more, weaker.")
    notes.append(dots.note)
    out.append(Text.from_markup("\n".join(f"[dim]· {escape(n)}[/dim]" for n in notes)))
    return out


def _paired_row(p: Paired) -> tuple[str, str, str, str, str]:
    mean = "—" if p.mean is None else f"{p.mean:+.3f}R"
    return (
        p.label,
        str(p.count),
        mean,
        "—" if p.se is None else f"±{p.se:.3f}",
        "—" if p.t is None else f"{p.t:+.2f}",
    )


def human_study_renderables(report: StudyReport) -> list[RenderableType]:
    """`trd engine human study`: the candidate rule against random names, paired."""
    edge = report.edge
    if not report.rule.count:
        return [Text("\n".join(report.caveats))]
    verdict = (
        "[green bold]an edge[/green bold] (|t| >= 2, both halves agree)"
        if report.significant
        else "[yellow bold]no measured edge[/yellow bold]"
    )
    lines: list[RenderableType | None] = [
        Text.from_markup(
            f"{verdict} — rule minus random name, same session: "
            f"[bold]{_paired_row(edge)[2]}[/bold] {_paired_row(edge)[3]} (t {_paired_row(edge)[4]})"
        ),
        Text.from_markup(
            f"{report.rule.count:,} fresh firings · {report.names} names · "
            f"{report.first:%Y-%m-%d} → {report.last:%Y-%m-%d} · {report.horizon}-session hold · "
            f"{report.samples} random names each (seed {report.seed})"
        ),
    ]
    out: list[RenderableType] = [
        Text(""),
        hero(
            "Stretched-and-turned study", lines, border="green" if report.significant else "yellow"
        ),
    ]
    arms = Table(title="What each side did", title_justify="left")
    for col in ("Side", "n", "Forward R", "MFE", "MAE", "2R first", "1R stop first"):
        arms.add_column(col, justify="left" if col == "Side" else "right")
    for label, arm in (("the rule", report.rule), ("random name", report.control)):
        arms.add_row(
            label,
            f"{arm.count:,}",
            f"{arm.forward_r:+.3f}" if arm.forward_r is not None else "—",
            f"{arm.mfe_r:+.3f}" if arm.mfe_r is not None else "—",
            f"{arm.mae_r:+.3f}" if arm.mae_r is not None else "—",
            f"{arm.target_first_pct:.1f}%" if arm.target_first_pct is not None else "—",
            f"{arm.stop_first_pct:.1f}%" if arm.stop_first_pct is not None else "—",
        )
    out.append(arms)
    pairs = Table(title="Paired edge (rule minus control)", title_justify="left")
    for col in ("Slice", "n", "Edge", "SE", "t"):
        pairs.add_column(col, justify="left" if col == "Slice" else "right")
    for p in (edge, report.net_edge, *report.halves, *report.by_trigger, *report.four_year):
        pairs.add_row(*_paired_row(p))
    out.append(pairs)
    out.append(Text.from_markup("\n".join(f"[dim]· {escape(c)}[/dim]" for c in report.caveats)))
    return out

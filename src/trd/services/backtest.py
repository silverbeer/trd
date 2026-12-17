"""Backtest: replay the engine's rules against stored history.

The live engine has zero completed trades, and at ~39 per strategy per year it
would take four years before `trd engine report` could tell an edge from noise.
Replaying ten years of daily bars produces that sample in one run.

This is a *driver* around the same pure rules the live engine runs — the
strategy registry for entries, `evaluate_exits` for exits, `plan_entry` for
sizing. If this module ever needs its own copy of a rule, the design has gone
wrong. Nothing here touches the database or writes a row: positions are
in-memory `EnginePosition` objects, so all the P&L and R-multiple math is the
model's own.

What a daily bar cannot express, this module decides explicitly:

- Entries fill at the signal bar's close — the settled equivalent of the live
  engine acting intraday on the forming bar.
- Exits get two fidelities. Price-level rules (stop, trail, target) can be
  checked against the bar's open/low/high: a gap through the level fills at the
  open (the trade loses more than 1R, exactly the risk the earnings blackout
  exists to limit), an intrabar touch fills at the level, and when one bar
  touches both stop and target the stop wins — pessimistic, same order the live
  rules run in. Path-dependent rules (indicator, time) run once per bar at the
  close, on settled data. `--fill close` collapses everything to close-only.
- Which of the two is the DEFAULT depends on the timeframe, because it is a claim
  about how the live engine fills. A daily engine scans on the forming bar all
  session and a stop fires near its level: intrabar. An intraday engine scans
  once per bar and honours a stop only at the next scan, five minutes on: close.
  Measured 2026-09-08 on the day engine, 105 live stop exits averaged -1.34R with
  24% worse than -1.5R; the close-fill replay of the same rules gave -1.32R and
  21%, the intrabar replay -1.02R and 2%. Intrabar on 5-minute bars is a fill
  the day engine has never once received (SB-1030).
- Day-mode configs need an intraday timeframe. The walk is keyed on each bar's
  *instant*, so on a 5-minute series `now` carries a real clock and session_close
  fires at the bell exactly as it does live. On daily bars there is no clock, so
  a day-mode config is still refused: it would either silently backtest as a
  swing engine or produce zero trades, and an explicit error beats a silent lie.
"""

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum

import duckdb
from pydantic import BaseModel, computed_field

from trd.engine import REGISTRY as STRATEGIES
from trd.engine import evaluate_exits, regime
from trd.engine.bars import DAILY, BarSource
from trd.engine.base import StrategyContext
from trd.engine.exits import (
    DEFAULT_EXIT_PARAMS,
    ROTATE_EXIT_RULE,
    RULES,
    ExitDecision,
    exit_quantity,
    fractional_params,
)
from trd.engine.laggard import day_moves, day_pct, gap_param, hot_sessions, laggard_exit
from trd.engine.settlement import settles_on
from trd.errors import TrdError
from trd.models import (
    Bar,
    DailyBar,
    EnginePosition,
    IntradayBar,
    PositionStatus,
    SizingMode,
    StrategyStat,
)
from trd.repos import EarningsRepo, InstrumentRepo, PriceRepo, WatchlistRepo
from trd.repos.engine import EngineConfigRepo
from trd.services.engine import (
    entry_cutoff,
    entry_opens_at,
    plan_entry,
    strategy_stats,
)
from trd.services.outcomes import excursion, pooled_capture

# ROTATE_KEYS and RotationSettings live in services/rotation.py (SB-1941) so the
# paper scan shares them; re-exported here so existing imports keep working.
from trd.services.rotation import (
    ROTATE_KEYS as ROTATE_KEYS,
)
from trd.services.rotation import (
    Holding,
    coldest,
    rotation_rule,
    rotation_settings,
)
from trd.services.rotation import (
    RotationSettings as RotationSettings,
)
from trd.timeframes import SESSION_OPEN_MINUTE

YOUNG_CAVEAT = (
    "A listing's first sessions carry what no other stretch of its chart does: IPO "
    "lockup expiries, a thin float and no analyst "
    "coverage yet. Only names still listed today were synced, so the young listings "
    "that failed are missing from the slice — survivorship flatters it more than "
    "the full-history replay. The regime gate reads SPY/VIX, not the name."
)
CAVEAT = (
    "Backtests flatter: today's universe is the names that survived, fills pay no "
    "spread or slippage, entries fill at the signal bar's close, and stored prices "
    "are retroactively split-adjusted. Every number here is an upper bound, not a "
    "forecast."
)

# Rules that compare price to a level the position already carries. These are the
# only rules that can honestly be checked against a bar's open/low/high — OHLC
# says a level traded, but not what the indicators looked like when it did.
# The rules that fire at a PRICE, and so can be probed against a bar's extremes
# rather than only its close. `scale_out` belongs here for the same reason
# `target` does — it triggers at the target level — and leaving it out made the
# whole feature a no-op in the backtest: the target fired on the high probe and
# closed the trade before the close probe could ever see the scale-out. Three
# runs at 0%, 50% and 70% came back byte-identical, which is the only reason it
# was caught.
_LEVEL_RULES = ("stop", "trail", "scale_out", "target")

# A daily bar has no clock of its own. Noon for evaluation, the bell for fills —
# far enough apart that a same-bar entry and exit still order correctly. Intraday
# bars carry their own instant and use it instead.
_EVAL_TIME = time(12, 0)
_FILL_TIME = time(16, 0)


class FillMode(StrEnum):
    INTRABAR = "intrabar"
    CLOSE = "close"


class EntryFill(StrEnum):
    """Where a replayed entry fills, and what the rule saw when it decided.

    CLOSE: the rule reads the signal bar complete and fills at its close. The
    original model, and still the only one a daily bar can express.

    OPEN: the rule reads the settled bars plus the next bar *just opened* — a
    forming bar whose open, high, low and close are all its open price and whose
    volume is unknown, exactly the bar `BarSource.with_live_bar` builds for a scan
    — and fills at that open. It is the live engine's view a moment into a bucket.

    Measured 2026-10-16 on the day engine (SB-1342): on 138 trades the replay and
    the engine both took, the CLOSE replay bought +0.35R above the live fill (median
    +0.15R). It read a bar three minutes further on than the engine ever had, and a
    momentum signal keeps running in those three minutes, so CLOSE scored the same
    trades 0.56R worse each.
    """

    CLOSE = "close"
    OPEN = "open"


def default_entry_fill(timeframe: str) -> EntryFill:
    """OPEN on intraday bars, where the live engine acts inside the bar; CLOSE on
    daily bars, where there is no 'just opened' bar to read."""
    return EntryFill.OPEN if BarSource.stamper(timeframe).is_intraday else EntryFill.CLOSE


def default_fill(timeframe: str) -> FillMode:
    """The fill model that reproduces how the live engine on this timeframe
    actually fills. Daily: intrabar. Intraday: close, because a stop is honoured
    at the next scan, not at the level — see the module docstring for the
    measurement. Pass `--fill` to override either way; the result records which."""
    return FillMode.CLOSE if BarSource.stamper(timeframe).is_intraday else FillMode.INTRABAR


class BacktestTrade(BaseModel):
    """One completed round trip, with both halves of its story."""

    symbol: str
    strategy: str
    # Instants, not dates: a day-mode run can take two trades in the same name on
    # the same session, and a date alone cannot tell them apart or say which exit
    # came first.
    entry_at: datetime
    entry_price: Decimal
    quantity: Decimal
    entry_reason: str
    exit_at: datetime
    exit_price: Decimal
    rule: str
    exit_reason: str
    pnl: Decimal
    r_multiple: Decimal | None = None
    # The path the trade lived through, in R — the same walk `trd engine outcomes`
    # does on live trades, so a backtest capture and a live one are one unit.
    mae_r: Decimal | None = None
    mfe_r: Decimal | None = None

    # computed_field, not a plain property: these are part of the --json contract
    # and a property would quietly vanish from the document.
    @computed_field
    @property
    def entry_date(self) -> date:
        return self.entry_at.date()

    @computed_field
    @property
    def exit_date(self) -> date:
        return self.exit_at.date()


class EquityPoint(BaseModel):
    date: date
    value: Decimal


class WindowStats(BaseModel):
    """The scorecard recomputed over a trailing slice of the run — the drift
    detector. A strategy whose lifetime grade was earned years ago shows a
    strong 'full' column and an empty recent one."""

    key: str
    label: str
    start: date
    stats: list[StrategyStat]


class BacktestResult(BaseModel):
    start: date
    end: date
    fill: FillMode
    entry_fill: EntryFill = EntryFill.CLOSE
    earnings_blackout_days: int
    symbols: list[str]
    strategies: list[str]
    position_size: Decimal
    max_positions: int
    sizing_mode: SizingMode = SizingMode.EXPOSURE
    stats: list[StrategyStat]
    trades: list[BacktestTrade]
    open_at_end: int
    blackout_blocked: int
    # Bars on which the regime gate refused new entries. 0 when the gate is off.
    regime_blocked: int = 0
    # Ranked signals passed over because an exit closed that name on the same
    # bar. Counted rather than silently dropped: a non-zero number here is the
    # rules arguing with themselves, which is worth seeing.
    reentry_blocked: int = 0
    # Whether exit proceeds waited T+1 before they could fund an entry, and how
    # many ranked entries were skipped for want of settled cash. 0 when off.
    settlement: bool = False
    cash_blocked: int = 0
    # Full-book swaps taken by the rotation param (SB-1539); 0 with it off.
    rotations: int = 0
    # Pyramiding (SB-1655): positions one name may hold at once, and how many
    # entries were taken into a name already held. 1 / 0 = the live rule.
    max_per_symbol: int = 1
    pyramided: int = 0
    # The settlement bridge the replay ran with (SB-1445). None = none.
    bridge: Decimal | None = None
    equity: list[EquityPoint]
    start_value: Decimal
    end_value: Decimal
    max_drawdown_pct: float
    windows: list[WindowStats] = []
    skipped: list[str] = []
    # The young-listing slice (SB-1434): entries only in a name's first
    # `young_sessions` sessions, and only on names whose first stored bar is a
    # listing rather than the backfill horizon. 0 = off. `young_names` is the
    # population the slice could trade, with each one's first bar.
    young_sessions: int = 0
    young_names: list[tuple[str, date]] = []
    # Exit params this run replaced on the stored config — what a sweep varied.
    overrides: dict[str, float] = {}
    caveat: str = CAVEAT

    @computed_field  # type: ignore[prop-decorator]
    @property
    def capture(self) -> Decimal | None:
        """Booked R / offered R, pooled — what an exit sweep is scored on."""
        return pooled_capture((t.mfe_r, t.r_multiple) for t in self.trades)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total_return_pct(self) -> Decimal | None:
        if self.start_value == 0:
            return None
        return (self.end_value - self.start_value) / self.start_value * 100


def _level_decision(
    position: EnginePosition,
    bars: list[Bar],
    price: Decimal,
    params: dict[str, float],
    now: datetime,
    timeframe: str,
) -> ExitDecision | None:
    """First price-level rule to fire at a probe price, in the live order
    (stop before trail before target), skipping the path-dependent rules."""
    for rule in RULES:
        if rule.key not in _LEVEL_RULES:
            continue
        # Level rules ignore the settled series by design — a stop reads the live
        # price, which at a probe is the price being probed.
        decision = rule.check(position, bars, bars, price, params, now, timeframe)
        if decision is not None:
            return decision
    return None


def _level_price(
    decision: ExitDecision, position: EnginePosition, params: dict[str, float]
) -> Decimal:
    """Where the fill lands when a level was touched intrabar: at the level.

    The level comes from the decision itself — the rule that fired is the thing
    that knows where it fired. This used to recompute it here, which meant the
    trailing stop's chandelier arithmetic existed twice and could drift.
    """
    if decision.level is not None:
        return decision.level
    return position.target_price


def _check_exit(
    position: EnginePosition,
    bars: list[Bar],
    i: int,
    params: dict[str, float],
    now: datetime,
    fill: FillMode,
    timeframe: str,
) -> tuple[Decimal, ExitDecision] | None:
    """Run one bar through the exit rules; return (fill price, decision) or None.

    Intrabar order is deliberately pessimistic: the open first (a gap through any
    level fills at the open, not at the level it jumped), then the low (stop and
    trail fill at their level), then the high (target fills at its level), then
    the close for the path-dependent rules. Level probes see only settled bars
    through yesterday and yesterday's trail high — nothing today's close knows.
    """
    bar = bars[i]
    if fill == FillMode.INTRABAR:
        prior = bars[:i]
        for probe_price in (bar.open, bar.low, bar.high):
            decision = _level_decision(position, prior, probe_price, params, now, timeframe)
            if decision is not None:
                price = (
                    bar.open
                    if probe_price == bar.open
                    else _level_price(decision, position, params)
                )
                return price, decision
    # The close probe mirrors a live end-of-day scan: today's bar is settled and
    # the trail high has absorbed today's close before the rules read it.
    probe = position.model_copy(update={"trail_high": max(position.trail_high, bar.close)})
    # Both series are the same here, and that is the point: a replay only ever
    # holds settled bars, so the close probe is already the settled reading the
    # live engine now takes. This is why the backtest never showed the forming-bar
    # exit — it could not.
    decision = evaluate_exits(
        probe, bars[: i + 1], bars[: i + 1], bar.close, params, now, timeframe
    )
    if decision is not None:
        return bar.close, decision
    return None


def step_exit(
    position: EnginePosition,
    bars: list[Bar],
    i: int,
    params: dict[str, float],
    now: datetime,
    fill: FillMode,
    timeframe: str,
) -> tuple[list[tuple[Decimal, Decimal]], ExitDecision | None]:
    """One bar of an open position's life under the exit rules.

    Returns the (price, quantity) fills booked on this bar and, when the trade
    ended on it, the decision that ended it. Shared by `simulate` and the exit
    what-if (SB-1343), so a replayed exit on a live entry and a backtested one
    are the same walk — a second copy of the scale-out handling below is how the
    two would quietly stop agreeing.
    """
    bar = bars[i]
    hit = _check_exit(position, bars, i, params, now, fill, timeframe)
    if hit is None:
        position.trail_high = max(position.trail_high, bar.close)
        return [], None
    exit_price, decision = hit
    # Booked through the model so the backtest and the live engine score a
    # trade the same way — including a scaled-out one, where R must weigh
    # each piece against the size taken at entry. The size comes from the
    # same helper the live scanner calls, for the same reason.
    sold = exit_quantity(position, decision)
    position.book_exit(sold, exit_price)
    fills = [(exit_price, sold)]
    if decision.partial:
        # A runner: cash and part of the R are booked, the trade stays open on
        # its original stop and trail, and it keeps its slot. It is not a closed
        # trade and must not be scored as one — doing so would let a scale-out
        # inflate the trade count and report each piece as a separate win.
        position.trail_high = max(position.trail_high, bar.close)
        # The runner is then re-probed against the SAME bar. Deliberately
        # pessimistic, in keeping with the rest of the fill model: bar data
        # cannot say whether the spike into the target came before or after a
        # reversal through the stop, and a study of whether runners pay must not
        # resolve that ambiguity in the runner's favour. `scale_out` and `target`
        # both decline a partial position, so only a stop, trail, thesis or time
        # exit can fire.
        again = _check_exit(position, bars, i, params, now, fill, timeframe)
        if again is None:
            return fills, None
        exit_price, decision = again
        sold = exit_quantity(position, decision)
        position.book_exit(sold, exit_price)
        fills.append((exit_price, sold))
    return fills, decision


def _window_stats(
    closed: list[EnginePosition], trading_start: date, end: date
) -> list[WindowStats]:
    """Regrade the closed trades over trailing slices of the run, newest-biased.

    One simulation, many report cards: a trade lands in a window when its exit
    date does. Windows whose cutoff falls at or before the run's start are
    dropped — they would just repeat the full column."""
    spans = [
        ("5y", "5y", end - timedelta(days=round(365.25 * 5))),
        ("3y", "3y", end - timedelta(days=round(365.25 * 3))),
        ("1y", "1y", end - timedelta(days=365)),
        ("6m", "6mo", end - timedelta(days=182)),
        ("ytd", "YTD", date(end.year, 1, 1)),
    ]
    out = [WindowStats(key="full", label="full", start=trading_start, stats=strategy_stats(closed))]
    for key, label, cutoff in spans:
        if cutoff <= trading_start:
            continue
        subset = [p for p in closed if p.closed_at is not None and p.closed_at.date() >= cutoff]
        out.append(WindowStats(key=key, label=label, start=cutoff, stats=strategy_stats(subset)))
    return out


def _in_blackout(earnings: list[date] | None, today: date, days: int) -> bool:
    """Same window as EngineService._earnings_blackout, checked in memory."""
    if not earnings or days <= 0:
        return False
    return any(0 <= (event - today).days <= days for event in earnings)


def simulate(
    bars_by_symbol: Mapping[str, Sequence[Bar]],
    *,
    strategies: list[str],
    position_size: Decimal,
    max_positions: int,
    max_entries_per_day: int = 0,
    exit_params: dict[str, float],
    earnings_by_symbol: dict[str, list[date]] | None = None,
    earnings_blackout_days: int = 0,
    sizing_mode: SizingMode = SizingMode.EXPOSURE,
    capital: Decimal | None = None,
    fill: FillMode = FillMode.INTRABAR,
    entry_fill: EntryFill = EntryFill.CLOSE,
    start: date | None = None,
    end: date | None = None,
    timeframe: str = DAILY,
    regime_bars: Mapping[str, Sequence[DailyBar]] | None = None,
    daily_by_symbol: Mapping[str, Sequence[DailyBar]] | None = None,
    settlement: bool = False,
    bridge: Decimal | None = None,
    young_sessions: int = 0,
    young_after: date | None = None,
    rotate_vix_max: float | None = None,
) -> BacktestResult:
    """Walk history forward and run the live rules at every step.

    Dates walk the union of all symbols' bar dates — never per-symbol indexes,
    because two symbols' "bar 200" are different days and a per-symbol loop would
    silently break `max_positions`. At date *t* a strategy sees exactly the bars
    up to and including *t*; the prefix slice is the whole lookahead guarantee.
    `start` gates when trading may begin — earlier bars still feed the
    indicators as warmup.

    `settlement` runs the cash account's T+1 rule: exit proceeds wait for
    `settles_on` before they can fund an entry, the same rule the live scan
    applies through `trd.engine.settlement`, so the two skip the same refills.
    `bridge` lets spare cash front up to that much of the proceeds still pending,
    as the live ledger's `buying_power` does (SB-1445).

    `young_sessions` restricts ENTRIES to the first N sessions of names whose
    first daily bar falls after `young_after` (the stored history's horizon, so
    a name that merely predates the backfill is not mistaken for a listing).
    Exits run as ever: a trade opened young is managed to its own end.

    `rotate_vix_max` is the rotation's VIX ceiling when it must differ from
    `regime_vix_max` — a --no-regime run zeroes that for the entry gate only.
    None reads `regime_vix_max`.
    """
    source = BarSource.stamper(timeframe)
    if entry_fill is EntryFill.OPEN and not source.is_intraday:
        raise TrdError(
            "Entry fill 'open' needs an intraday timeframe: a daily bar has no "
            "'just opened' moment to read. Use --entry-fill close."
        )
    flat_at = int(exit_params.get("flat_at_minute", 0))
    if flat_at > 0 and not source.is_intraday:
        raise TrdError(
            "Day-mode engines (flat_at_minute set) cannot be backtested on daily "
            "bars: the session-close exit needs an intraday clock the bars don't "
            "have. Re-run the engine on an intraday timeframe, or backtest a swing "
            "configuration instead."
        )
    # Mirrors the live opening delay, through the same helper.
    entry_opens = entry_opens_at(exit_params) if source.is_intraday else None
    unknown = [k for k in strategies if k not in STRATEGIES]
    if unknown:
        raise TrdError(f"Unknown strategies: {', '.join(unknown)}")

    series = {
        symbol.upper(): [b for b in bars if end is None or source.session(b) <= end]
        for symbol, bars in bars_by_symbol.items()
    }
    series = {s: bars for s, bars in series.items() if bars}
    if not series:
        raise TrdError("No price history to backtest. Run 'trd sync --years 10' first.")

    # The trend filter's series, kept apart from the engine's own bars. On a swing
    # run they are the same list; on an intraday one they have to be supplied,
    # because 200 sessions of 5-minute bars is 15,600 of them and the provider
    # serves about 4,600. See StrategyContext.
    if source.is_intraday:
        if not daily_by_symbol:
            raise TrdError(
                "An intraday backtest needs daily bars for the trend filter as well "
                "as its own. Run 'trd sync --years 10' so the daily history exists."
            )
        daily_series = {s.upper(): list(b) for s, b in daily_by_symbol.items()}
    else:
        daily_series = {
            s: [b for b in bars if isinstance(b, DailyBar)] for s, bars in series.items()
        }
    # Precomputed so each step can bisect instead of re-filtering: a ten-year
    # 5-minute walk takes ~200k steps, and a scan per step per symbol would
    # dominate the run.
    daily_dates = {s: [b.date for b in bars] for s, bars in daily_series.items()}
    young = {
        s: dates_[0]
        for s, dates_ in daily_dates.items()
        if young_sessions > 0 and dates_ and (young_after is None or dates_[0] > young_after)
    }

    skipped: list[str] = []
    # The command that would actually deepen *this* engine's series. Sending a
    # 5-minute engine after 'sync --years 10' asks for bars nobody keeps.
    deepen = "trd sync" if source.is_intraday else "trd sync --years 10"
    # Per rule, as the walk gates below: a name short of the 200-day rules is
    # still replayed by every rule it clears, so the line names which (SB-1433).
    for symbol in sorted(series):
        n, n_daily = len(series[symbol]), len(daily_series.get(symbol, []))
        need = {
            k: STRATEGIES[k].warmup_bars(timeframe)
            for k in strategies
            if n < STRATEGIES[k].warmup_bars(timeframe)
        }
        thin = {
            k: STRATEGIES[k].warmup_daily(timeframe)
            for k in strategies
            if k not in need and n_daily < STRATEGIES[k].warmup_daily(timeframe)
        }
        if not need and not thin:
            continue
        clears = [k for k in strategies if k not in need and k not in thin]
        tail = (
            f"replayed by {', '.join(clears)} only"
            if clears
            else "not replayed — no rule clears it"
        )
        if need:
            rules = ", ".join(f"{k} needs {v}" for k, v in need.items())
            skipped.append(f"{symbol}: only {n} bars — {rules}; {tail} (run '{deepen}')")
        if thin:
            rules = ", ".join(f"{k} needs {v}" for k, v in thin.items())
            skipped.append(
                f"{symbol}: only {n_daily} daily bars for the trend filter — {rules}; "
                f"{tail} (run 'trd sync --years 10')"
            )

    # Keyed on each bar's instant, not its date: on an intraday series a session
    # holds dozens of bars, and a date key would collapse them into one step.
    stamps = sorted({source.stamp(bar) for bars in series.values() for bar in bars})
    first_session = stamps[0].date()
    last_session = stamps[-1].date()
    # Everything before `start` is warmup: the indicators see it, the report and
    # the equity curve begin where trading may.
    trading_start = max(start, first_session) if start is not None else first_session
    index = {s: {source.stamp(bar): i for i, bar in enumerate(bars)} for s, bars in series.items()}
    instrument_ids = {s: n for n, s in enumerate(sorted(series), start=1)}
    earnings = {s.upper(): dates_ for s, dates_ in (earnings_by_symbol or {}).items()}

    # Starting cash. `position_size x max_positions` is only the right default
    # under EXPOSURE sizing, where position_size IS the capital committed per
    # slot. Under RISK sizing position_size is the amount *lost at the stop*, so
    # that formula would start the account at a few hundred dollars while taking
    # thousand-dollar positions — silent leverage that flatters the returns
    # beyond recognition. Comparing the two modes therefore requires stating the
    # capital explicitly.
    start_value = capital if capital is not None else position_size * max_positions
    cash = start_value
    # Keyed by position id, not symbol: with max_per_symbol > 1 one name can
    # hold several positions at once. `symbol_of` names each one's series.
    open_positions: dict[int, EnginePosition] = {}
    symbol_of: dict[int, str] = {}
    closed: list[EnginePosition] = []
    trades: list[BacktestTrade] = []
    entry_reasons: dict[int, str] = {}
    # The score of the signal that opened each position: the rotation margin
    # (SB-1938) is measured against it.
    entry_scores: dict[int, float] = {}
    entry_index: dict[int, int] = {}
    equity: list[EquityPoint] = []
    last_close: dict[str, Decimal] = {}
    blackout_blocked = 0
    reentry_blocked = 0
    # Entries taken in the session currently being walked. Reset when the date
    # rolls, which on an intraday walk is many bars apart — hence keyed on the
    # date rather than counted per bar.
    entries_today, budget_session = 0, None
    regime_blocked = 0
    regime_series = {k.upper(): list(v) for k, v in (regime_bars or {}).items()}
    regime_on = regime.is_configured(exit_params)
    next_id = 1
    # Sale proceeds not yet settled, by the day they settle. Only ever filled with
    # settlement on; with it off every exit pays straight into `cash`, as before.
    pending: dict[date, Decimal] = {}
    cash_blocked = 0
    # Rotation (SB-1539): off at 0. One swap a session at most, the same bound
    # the full-book study (trd engine rotation) measures. Which holding may go
    # is SB-1938's rule: not opened this session, not at its high, R at most
    # rotate_max_r, outscored by rotate_margin, and only on a green market.
    rotate = rotation_settings(exit_params, rotate_vix_max)
    rotate_min = rotate.min_score
    rotate_rule = rotation_rule(exit_params, rotate)
    # Decisions on a daily walk are at the close, so the delay only binds intraday.
    rotate_opens = SESSION_OPEN_MINUTE + rotate.after_minutes if source.is_intraday else None
    regime_dates = {k: [b.date for b in v] for k, v in regime_series.items()}
    green_on: dict[date, bool] = {}
    market_on: dict[date, dict[str, list[DailyBar]]] = {}

    def market_as_of(today: date) -> dict[str, list[DailyBar]]:
        """The SPY/VIX daily bars a decision on `today` may read. A daily walk
        decides at the close and reads today's bar; an intraday one reads only
        settled sessions, since today's daily bar is the 16:00 close (SB-1942).
        One slice for the entry gate and the rotation's check, so they agree."""
        if today not in market_on:
            cut = bisect_left if source.is_intraday else bisect_right
            market_on[today] = {
                k: v[: cut(regime_dates[k], today)] for k, v in regime_series.items()
            }
        return market_on[today]

    def market_green(today: date) -> bool:
        """The rotation's market check, as of `today`, once a session."""
        if today not in green_on:
            upto = market_as_of(today)
            green_on[today] = regime.is_green(
                rotate.regime_sma,
                rotate.vix_max,
                trend_bars=upto.get(regime.TREND_SYMBOL),
                vix_bars=upto.get(regime.VIX_SYMBOL),
            )
        return green_on[today]

    def affordable(cost: Decimal, incoming: Decimal = Decimal(0)) -> bool:
        """The T+1 check an entry must pass: settled cash plus the bridge, which
        fronts at most what is pending. `incoming` is a sale about to land in
        pending. Off without settlement, as the entry path always was."""
        if not settlement:
            return True
        pending_total = sum(pending.values(), Decimal(0)) + incoming
        return cost <= cash + min(bridge or Decimal(0), pending_total)

    # Laggard exit (SB-2192): off at 0. A daily walk decides at the close, which
    # is where SB-2191 measured it; an intraday walk never reads it, as the live
    # scan does not on an intraday engine.
    lag_gap = gap_param(exit_params)
    lag_hot: dict[date, Decimal] = {}
    if lag_gap > 0 and not source.is_intraday and regime.TREND_SYMBOL in regime_series:
        vix_bars = regime_series.get(regime.VIX_SYMBOL)
        lag_hot = hot_sessions(
            day_moves(regime_series[regime.TREND_SYMBOL]),
            {s: day_moves(b) for s, b in daily_series.items()},
            day_moves(vix_bars) if vix_bars else None,
        )

    rotated_on: date | None = None
    rotations = 0
    # Pyramiding (SB-1655): how many positions one name may hold at once. 1 is
    # the live rule. Above it, a fresh signal on a held name competes for a slot
    # like any other candidate — at most one new entry per name per bar.
    # BACKTEST ONLY: the live scan does not read it.
    max_per_symbol = max(1, int(exit_params.get("max_per_symbol", 1)))
    pyramided = 0

    def held_count(symbol: str) -> int:
        return sum(1 for pid in open_positions if symbol_of[pid] == symbol)

    def by_symbol() -> list[int]:
        # The order the book was walked in when it was keyed by symbol; ties
        # (pyramided positions) oldest first.
        return sorted(open_positions, key=lambda pid: (symbol_of[pid], pid))

    equity_by_session: dict[date, Decimal] = {}
    for stamp in stamps:
        today = stamp.date()
        # An intraday bar carries its own clock, which is what lets session_close
        # fire at the bell here exactly as it does live.
        now = stamp if source.is_intraday else datetime.combine(today, _EVAL_TIME)
        # Proceeds whose settle date has arrived become buying power before
        # anything on this stamp trades.
        for settle in [d for d in pending if d <= today]:
            cash += pending.pop(settle)

        # Exits first, freeing capacity — the same order scan() uses. A position
        # whose symbol has no bar today simply rides.
        #
        # Exits free capacity for entries, but the freed *symbol* must not be a
        # candidate on the same bar. `del open_positions[symbol]` below is what
        # makes that possible: membership in the book is the entry pass's only
        # filter, so a name closed on this stamp would look untouched. The live
        # scanner carries the same guard (`just_closed` in EngineService.scan) —
        # without it here the two disagree about which trades exist, and the
        # backtest books round trips the engine would never take.
        just_closed: set[str] = set()

        def advance(
            pid: int, stamp: datetime, today: date, now: datetime, just_closed: set[str]
        ) -> None:
            """One bar of exits for position `pid`, closing and recording it if
            a rule fires."""
            nonlocal cash
            position = open_positions[pid]
            symbol = symbol_of[pid]
            i = index[symbol].get(stamp)
            if i is None:
                return
            bars = series[symbol]
            position.bars_held += 1
            position.last_bar_date = today
            fills, decision = step_exit(position, bars, i, exit_params, now, fill, timeframe)
            proceeds = sum((price * sold for price, sold in fills), Decimal(0))
            if settlement and fills:
                settle = settles_on(today)
                pending[settle] = pending.get(settle, Decimal(0)) + proceeds
            else:
                cash += proceeds
            if decision is None:
                if today in lag_hot and i > 0 and position.opened_at.date() < today:
                    lagged = laggard_exit(
                        day_pct(bars[i].close, bars[i - 1].close), lag_hot[today], lag_gap
                    )
                    if lagged is not None:
                        price = bars[i].close
                        sold = position.remaining_quantity
                        position.book_exit(sold, price)
                        if settlement:
                            settle = settles_on(today)
                            pending[settle] = pending.get(settle, Decimal(0)) + price * sold
                        else:
                            cash += price * sold
                        record_close(
                            pid,
                            price,
                            lagged.rule,
                            lagged.reason,
                            i,
                            stamp,
                            today,
                            just_closed,
                            lived_exit_bar=True,
                        )
                return
            record_close(
                pid,
                fills[-1][0],
                decision.rule,
                decision.reason,
                i,
                stamp,
                today,
                just_closed,
                lived_exit_bar=fill is FillMode.CLOSE,
            )

        def record_close(
            pid: int,
            exit_price: Decimal,
            rule: str,
            reason: str,
            i: int,
            stamp: datetime,
            today: date,
            just_closed: set[str],
            lived_exit_bar: bool,
        ) -> None:
            """Book a closed position: out of the book, onto the trade list."""
            position = open_positions[pid]
            symbol = symbol_of[pid]
            bars = series[symbol]
            position.status = PositionStatus.CLOSED
            position.closed_at = (
                stamp if source.is_intraday else datetime.combine(today, _FILL_TIME)
            )
            position.exit_reason = reason
            position.exit_rule = rule
            closed.append(position)
            del open_positions[pid]
            just_closed.add(symbol)
            # The entry bar is out when the fill was at its close, in when the fill
            # was at its open — `entry_index` records the last bar BEFORE the trade
            # either way. The exit bar is in only on a close fill, which lived
            # through all of it; an intrabar fill left somewhere inside it, so only
            # the exit price itself is on the path.
            lived = bars[entry_index[position.id] + 1 : i + 1 if lived_exit_bar else i]
            path = excursion(
                lived,
                position.entry_price,
                position.risk_per_share,
                source,
                exit_price,
                position.closed_at,
            )
            trades.append(
                BacktestTrade(
                    symbol=symbol,
                    strategy=position.strategy,
                    entry_at=position.opened_at,
                    entry_price=position.entry_price,
                    quantity=position.quantity,
                    entry_reason=entry_reasons.get(position.id, ""),
                    exit_at=position.closed_at,
                    exit_price=exit_price,
                    rule=rule,
                    exit_reason=reason,
                    pnl=position.realized_pnl or Decimal(0),
                    r_multiple=position.realized_r,
                    mae_r=path.mae_r,
                    mfe_r=path.mfe_r,
                )
            )

        for pid in by_symbol():
            advance(pid, stamp, today, now, just_closed)

        # Entries: every enabled strategy over every eligible symbol, ranked the
        # way _run_entries ranks, filled while capacity lasts.
        capacity = max_positions - len(open_positions)
        # Same budget the live scanner applies, and applied the same way: it caps
        # what may be taken, it does not stop the strategies from being evaluated.
        if max_entries_per_day > 0:
            if budget_session != today:
                entries_today, budget_session = 0, today
            capacity = min(capacity, max(0, max_entries_per_day - entries_today))
        minute = stamp.hour * 60 + stamp.minute
        # Mirrors the live entry cutoff, through the same helper: a fill minutes
        # before the bell is flattened by session_close before it can work, and
        # pays the spread twice doing it. Per session, so a half-day stops earlier.
        cutoff = entry_cutoff(exit_params, today)
        too_late = cutoff is not None and minute >= cutoff
        too_early = entry_opens is not None and minute < entry_opens
        # Same gate the live scanner runs, over what the market had settled by
        # this bar — the slice is the lookahead guarantee. Shared code, so the
        # two cannot drift.
        blocked_by_regime = (
            regime.blocks_entries(
                exit_params,
                trend_bars=market_as_of(today).get(regime.TREND_SYMBOL),
                vix_bars=market_as_of(today).get(regime.VIX_SYMBOL),
            )
            if regime_on
            else None
        )
        if blocked_by_regime is not None:
            regime_blocked += 1
        # A full book may still rotate: evaluate the candidates so the strongest
        # can be weighed against the coldest holding. Not when the entry budget
        # is what binds — a spent budget is not a full book. Exactly full: an
        # over-full book (max lowered after the fact) must shrink, not swap.
        may_rotate = (
            rotate_min > 0
            and rotated_on != today
            and (rotate_opens is None or minute >= rotate_opens)
            and len(open_positions) == max_positions
            and (max_entries_per_day <= 0 or entries_today < max_entries_per_day)
        )
        if (
            (capacity > 0 or may_rotate)
            and today >= trading_start
            and not too_late
            and not too_early
            and blocked_by_regime is None
        ):
            opened_now: list[int] = []
            entered_now: set[str] = set()
            candidates: list[tuple[float, str, str, list[Bar], str]] = []
            for symbol in sorted(series):
                i = index[symbol].get(stamp)
                if i is None or held_count(symbol) >= max_per_symbol:
                    continue
                if young_sessions > 0 and (
                    symbol not in young or bisect_left(daily_dates[symbol], today) >= young_sessions
                ):
                    continue
                if entry_fill is EntryFill.OPEN:
                    # The settled bars, then this bar as a scan sees it a moment
                    # after it opens: every price its open, volume not yet known.
                    if i == 0:
                        continue
                    bar = series[symbol][i]
                    forming = IntradayBar(
                        ts=source.stamp(bar),
                        open=bar.open,
                        high=bar.open,
                        low=bar.open,
                        close=bar.open,
                        volume=None,
                    )
                    prefix = [*series[symbol][:i], forming]
                else:
                    prefix = series[symbol][: i + 1]
                # Daily bars strictly before today's session. The cut is the
                # lookahead guarantee for the trend filter, exactly as the prefix
                # slice is for the engine's own bars: mid-session the daily bar is
                # not written yet, and a rule that read it would be reading a close
                # that has not happened.
                cut = bisect_left(daily_dates.get(symbol, []), today)
                prefix_daily = daily_series.get(symbol, [])[:cut]
                blocked = _in_blackout(earnings.get(symbol), today, earnings_blackout_days)
                for key in strategies:
                    strategy = STRATEGIES[key]
                    if len(prefix) < strategy.warmup_bars(timeframe):
                        continue
                    if len(prefix_daily) < strategy.warmup_daily(timeframe):
                        continue
                    signal = strategy.evaluate(
                        StrategyContext(bars=prefix, daily=prefix_daily, timeframe=timeframe)
                    )
                    if signal is None:
                        continue
                    if blocked:
                        blackout_blocked += 1
                        continue
                    candidates.append((signal.score, symbol, key, prefix, signal.reason))
            candidates.sort(key=lambda c: (-c[0], c[1]))
            if (
                capacity <= 0
                and may_rotate
                and candidates
                and candidates[0][0] >= rotate_min
                and candidates[0][1] not in just_closed
                and market_green(today)
            ):
                held_now: list[Holding] = []
                for held_pid in by_symbol():
                    position = open_positions[held_pid]
                    held_symbol = symbol_of[held_pid]
                    j = index[held_symbol].get(stamp)
                    if j is None or position.risk_per_share <= 0:
                        continue
                    mark = series[held_symbol][j].close
                    held_now.append(
                        Holding(
                            position_id=position.id,
                            symbol=held_symbol,
                            strategy=position.strategy,
                            sessions_held=position.bars_held,
                            r_now=(mark - position.entry_price) / position.risk_per_share,
                            mark=mark,
                            entry_score=entry_scores.get(position.id),
                            # trail_high here is the entry price and every bar's
                            # close since: the scan judges its high the same way.
                            at_high=mark >= position.trail_high,
                            opened_this_session=position.opened_at.date() == today,
                            # Its own stored target, as the scan reads it.
                            target_r=(position.target_price - position.entry_price)
                            / position.risk_per_share,
                        )
                    )
                cold = coldest(held_now, rotate_rule, candidates[0][0])
                # The sale is justified by candidates[0] alone, so it happens only
                # if that candidate can then be bought: sized, a different name
                # from the one sold (selling it would block its own re-entry), and
                # payable by the same T+1 check its entry runs once this sale's
                # proceeds are pending.
                top_prefix = candidates[0][3]
                top_plan = (
                    plan_entry(top_prefix, position_size, exit_params, sizing_mode)[0]
                    if cold is not None
                    else None
                )
                if (
                    cold is not None
                    and top_plan is not None
                    and cold.symbol != candidates[0][1]
                    and affordable(
                        top_prefix[-1].close * top_plan.quantity,
                        cold.mark * open_positions[cold.position_id].remaining_quantity,
                    )
                ):
                    position = open_positions[cold.position_id]
                    sold = position.remaining_quantity
                    position.book_exit(sold, cold.mark)
                    proceeds = cold.mark * sold
                    if settlement:
                        settle = settles_on(today)
                        pending[settle] = pending.get(settle, Decimal(0)) + proceeds
                    else:
                        cash += proceeds
                    record_close(
                        cold.position_id,
                        cold.mark,
                        ROTATE_EXIT_RULE,
                        f"rotated out at {cold.r_now:+.2f}R for {candidates[0][1]} "
                        f"(score {candidates[0][0]:.2f})",
                        index[cold.symbol][stamp],
                        stamp,
                        today,
                        just_closed,
                        lived_exit_bar=True,
                    )
                    rotated_on = today
                    rotations += 1
                    capacity = 1
                    # The freed slot is the candidate's that justified the sale,
                    # never a weaker one that happens to enter first.
                    candidates = candidates[:1]
            for score, symbol, key, prefix, reason in candidates:
                if capacity <= 0:
                    break
                held = held_count(symbol)
                if held >= max_per_symbol or symbol in entered_now:
                    continue
                if symbol in just_closed:
                    # Mirrors the live scanner, down to where the check sits: the
                    # signal still counts as fired, it just isn't acted on.
                    reentry_blocked += 1
                    continue
                plan, _skip = plan_entry(prefix, position_size, exit_params, sizing_mode)
                if plan is None:
                    continue
                price = prefix[-1].close
                if not affordable(price * plan.quantity):
                    # Same place the live scan refuses it: sized, then checked
                    # against settled cash alone. Counted, like the other blocks.
                    cash_blocked += 1
                    continue
                position = EnginePosition(
                    id=next_id,
                    account_id=0,
                    instrument_id=instrument_ids[symbol],
                    strategy=key,
                    opened_at=stamp if source.is_intraday else datetime.combine(today, _FILL_TIME),
                    entry_price=price,
                    quantity=plan.quantity,
                    stop_price=plan.stop_price,
                    target_price=plan.target_price,
                    atr_at_entry=plan.atr,
                    trail_high=price,
                    last_bar_date=today,
                )
                entry_reasons[next_id] = reason
                entry_scores[next_id] = score
                # The last bar before the trade: the signal bar on a close fill,
                # the bar before the one filled into on an open fill.
                entry_index[next_id] = len(prefix) - (2 if entry_fill is EntryFill.OPEN else 1)
                open_positions[next_id] = position
                symbol_of[next_id] = symbol
                entered_now.add(symbol)
                if held:
                    pyramided += 1
                if entry_fill is EntryFill.OPEN:
                    opened_now.append(next_id)
                next_id += 1
                cash -= price * plan.quantity
                capacity -= 1
                entries_today += 1
            # Filled at this bar's open, the trade lives through the rest of it,
            # and the next live scan would read this bar's close: probe it now,
            # or a stop crossed inside the entry bar waits five minutes to fire.
            for pid in opened_now:
                advance(pid, stamp, today, now, just_closed)

        for symbol, positions_index in index.items():
            i = positions_index.get(stamp)
            if i is not None:
                last_close[symbol] = series[symbol][i].close
        if today >= trading_start:
            value = cash + sum(
                (p.quantity * last_close[symbol_of[pid]] for pid, p in open_positions.items()),
                Decimal(0),
            )
            if pending:
                # Pending proceeds are the account's money, merely not spendable
                # yet — leaving them out would dip the curve on every exit and
                # recover it a day later, a drawdown made of settlement timing.
                value += sum(pending.values(), Decimal(0))
            # One point per session, not per bar: an intraday run holds thousands
            # of bars, and the curve is read as a daily equity line either way.
            # The last write for a session wins, which is its closing value.
            equity_by_session[today] = value

    equity = [EquityPoint(date=d, value=v) for d, v in sorted(equity_by_session.items())]

    open_counts: dict[str, int] = {}
    for position in open_positions.values():
        open_counts[position.strategy] = open_counts.get(position.strategy, 0) + 1

    peak = start_value
    max_drawdown = 0.0
    for point in equity:
        peak = max(peak, point.value)
        if peak > 0:
            max_drawdown = min(max_drawdown, float((point.value - peak) / peak * 100))

    return BacktestResult(
        start=trading_start,
        end=last_session,
        fill=fill,
        entry_fill=entry_fill,
        earnings_blackout_days=earnings_blackout_days,
        symbols=sorted(series),
        strategies=list(strategies),
        position_size=position_size,
        max_positions=max_positions,
        sizing_mode=sizing_mode,
        stats=strategy_stats(closed, open_counts),
        trades=trades,
        open_at_end=len(open_positions),
        blackout_blocked=blackout_blocked,
        reentry_blocked=reentry_blocked,
        regime_blocked=regime_blocked,
        settlement=settlement,
        cash_blocked=cash_blocked,
        rotations=rotations,
        pyramided=pyramided,
        max_per_symbol=max_per_symbol,
        bridge=bridge if settlement else None,
        equity=equity,
        start_value=start_value,
        end_value=equity[-1].value if equity else start_value,
        max_drawdown_pct=max_drawdown,
        windows=_window_stats(closed, trading_start, last_session),
        skipped=skipped,
        young_sessions=young_sessions,
        young_names=sorted(young.items(), key=lambda kv: kv[1]),
    )


class BacktestService:
    """Loads the configured engine's universe and history, then runs the pure
    simulation. The only service method that should ever grow here is loading —
    the decisions all live in `simulate`."""

    def __init__(self, conn: duckdb.DuckDBPyConnection) -> None:
        self.conn = conn
        self.configs = EngineConfigRepo(conn)
        self.instruments = InstrumentRepo(conn)
        self.prices = PriceRepo(conn)
        self.watchlists = WatchlistRepo(conn)
        self.earnings = EarningsRepo(conn)

    def run(
        self,
        years: int | None = None,
        start: date | None = None,
        end: date | None = None,
        fill: FillMode | None = None,
        blackout: bool = True,
        symbols: list[str] | None = None,
        sizing_mode: SizingMode | None = None,
        position_size: Decimal | None = None,
        capital: Decimal | None = None,
        regime_filter: bool | None = None,
        scale_out_pct: float | None = None,
        params_override: dict[str, float] | None = None,
        entry_fill: EntryFill | None = None,
        settlement: bool | None = None,
        bridge: Decimal | None = None,
        young_sessions: int = 0,
        strategies: list[str] | None = None,
    ) -> BacktestResult:
        config = self.configs.get()
        if config is None:
            raise TrdError("No engine configured. Run 'trd engine init' first.")
        # An engine with a capital trades a cash account, so its replay starts
        # from that cash and honours T+1 unless told otherwise. Most custodians and the
        # sweep reach here without either argument, so they inherit it too — a
        # replay that refilled slots the live engine could not would be comparing
        # two different books.
        if capital is None:
            capital = config.capital
        if settlement is None:
            settlement = config.capital is not None
        # Inherited like the capital: a replay that waited out T+1 on refills the
        # live engine's bridge pays for would be comparing two different books.
        if bridge is None:
            bridge = config.bridge
        if fill is None:
            fill = default_fill(config.timeframe)

        if symbols is None:
            board = self.watchlists.get_by_name(config.watchlist)
            if board is None:
                raise TrdError(f"Engine watchlist '{config.watchlist}' is missing.")
            universe = [instrument.symbol for _, instrument in self.watchlists.items(board.id)]
        else:
            universe = [s.strip().upper() for s in symbols if s.strip()]
        if not universe:
            raise TrdError("Nothing to backtest — the universe is empty.")

        if years is not None:
            if years <= 0:
                raise TrdError("Years must be positive.")
            start = date.today() - timedelta(days=round(365.25 * years))

        source = BarSource(self.prices, config.timeframe)
        # The command that would actually deepen *this* engine's history. Telling
        # a 5-minute engine to run 'sync --years 10' sends it after bars the
        # provider does not keep.
        deepen = "trd sync" if source.is_intraday else "trd sync --years 10"
        bars_by_symbol: dict[str, Sequence[Bar]] = {}
        daily_by_symbol: dict[str, Sequence[DailyBar]] = {}
        earnings_by_symbol: dict[str, list[date]] = {}
        # A name with no bars is reported, not fatal (SB-1340). The day universe
        # carries names the provider never served a 5-minute bar for, and one of
        # them used to abort the whole run — so every sweep had to hand-pass the
        # other 99 names. The live scan already skips such a name every pass; the
        # replay now does the same, and says so in `skipped`.
        #
        # An unknown instrument is different. Named explicitly with --symbols it
        # is almost certainly a typo, and a typo must not quietly backtest the
        # rest of the list as if it were the answer asked for. On the engine's
        # own watchlist it is skipped like any other name with no history.
        explicit = symbols is not None
        no_history: list[str] = []
        for symbol in universe:
            instrument = self.instruments.get_by_symbol(symbol)
            if instrument is None:
                if explicit:
                    raise TrdError(f"Unknown symbol {symbol} — 'trd quote {symbol}' adds it.")
                no_history.append(f"{symbol}: unknown instrument — 'trd quote {symbol}' adds it")
                continue
            bars = source.stored(instrument.id)
            if not bars:
                no_history.append(f"{symbol}: no {config.timeframe} bars — run '{deepen}'")
                continue
            daily: Sequence[DailyBar] = []
            if source.is_intraday:
                # A second series, for the trend filter only. An intraday engine
                # cannot hold 200 sessions of its own bars, so "above the 200-day"
                # is read where 200 sessions actually exist.
                daily = self.prices.daily_bars(instrument.id)
                if not daily:
                    no_history.append(
                        f"{symbol}: no daily bars for the trend filter — run 'trd sync --years 10'"
                    )
                    continue
                daily_by_symbol[symbol] = daily
            bars_by_symbol[symbol] = bars
            earnings_by_symbol[symbol] = self.earnings.dates_for_instrument(instrument.id)
        if not bars_by_symbol:
            raise TrdError(
                f"No {config.timeframe} price history for any name in the universe. "
                f"Run '{deepen}' first."
            )

        # The point of SB-492: run the same history with the gate on and off and
        # compare. `regime_filter=False` zeroes the switches for this run only.
        params = dict(config.exit_params)
        if regime_filter is False:
            params["regime_sma"] = 0.0
            params["regime_vix_max"] = 0.0
        # Same idea for the runner: replay the identical history with the scale-out
        # on and off. It ships off, and the only thing that should switch it on is
        # this comparison coming back in its favour — the 2026-08-02 regime work
        # is the precedent for shipping on the number rather than on the idea.
        if scale_out_pct is not None:
            params["scale_out_pct"] = float(scale_out_pct)
        # SB-1033: any exit knob, one axis at a time, on the same history. Only
        # names the rules already read — a misspelt key would otherwise be stored
        # in the bag, never consulted, and report the baseline as a sweep result.
        overrides = {k: float(v) for k, v in (params_override or {}).items()}
        unknown = sorted(k for k in overrides if k not in DEFAULT_EXIT_PARAMS)
        if unknown:
            raise TrdError(
                f"Unknown exit param(s): {', '.join(unknown)}. "
                f"Known: {', '.join(sorted(DEFAULT_EXIT_PARAMS))}."
            )
        negative = sorted(k for k, v in overrides.items() if v < 0)
        if negative:
            raise TrdError(f"Exit params cannot be negative: {', '.join(negative)}.")
        fractional = fractional_params(overrides)
        if fractional:
            raise TrdError(f"{', '.join(fractional)}: must be a whole number.")
        params.update(overrides)
        # Rotation reads the VIX ceiling the engine is configured with, whatever
        # --no-regime did to the entry gate's copy above.
        rotate = rotation_settings(
            params,
            vix_max=float(
                {**config.exit_params, **overrides}.get(
                    "regime_vix_max", DEFAULT_EXIT_PARAMS["regime_vix_max"]
                )
            ),
        )

        regime_series: dict[str, list[DailyBar]] = {}
        if regime.is_configured(params):
            for symbol in regime.REGIME_SYMBOLS:
                found = self.instruments.get_by_symbol(symbol)
                if found is None or not self.prices.daily_bars(found.id):
                    raise TrdError(
                        f"The regime filter needs {symbol} bars, which are not stored. "
                        "Run 'trd engine init' to register the regime instruments, "
                        "then 'trd sync --years 10'."
                    )
                regime_series[symbol] = self.prices.daily_bars(found.id)
        if gap_param(params) > 0:
            # The laggard exit's hot-session read (SB-2192) needs SPY, and VIX
            # when stored. No SPY = no hot session = it never fires, said here.
            for symbol in (regime.TREND_SYMBOL, regime.VIX_SYMBOL):
                if symbol in regime_series:
                    continue
                found = self.instruments.get_by_symbol(symbol)
                stored = self.prices.daily_bars(found.id) if found is not None else []
                if stored:
                    regime_series[symbol] = stored
                elif symbol == regime.TREND_SYMBOL:
                    no_history.append(
                        f"laggard: no {symbol} bars, so no session is hot and it never "
                        "fires — run 'trd engine init' and 'trd sync'"
                    )
        if rotate.on:
            # Rotation's market check (SB-1938) fails closed instead of refusing
            # the run: a series it needs and cannot find means no swap, and the
            # result says so.
            needed = [
                symbol
                for symbol, wanted in (
                    (regime.TREND_SYMBOL, rotate.regime_sma > 0),
                    (regime.VIX_SYMBOL, rotate.vix_max > 0),
                )
                if wanted and symbol not in regime_series
            ]
            for symbol in needed:
                found = self.instruments.get_by_symbol(symbol)
                stored = self.prices.daily_bars(found.id) if found is not None else []
                if stored:
                    regime_series[symbol] = stored
                else:
                    no_history.append(
                        f"rotation: no {symbol} bars, so the market is never "
                        "green and nothing rotates — run 'trd engine init' and 'trd sync'"
                    )

        # The young slice's horizon: the first stored session anywhere. A name
        # whose first bar sits within a week of it predates the backfill, and its
        # "first 200 sessions" would be an arbitrary stretch of an old chart.
        if young_sessions < 0:
            raise TrdError("--young must be positive.")
        young_after = None
        if young_sessions > 0:
            _total, first_stored, _last = self.prices.coverage()
            young_after = first_stored + timedelta(days=7) if first_stored else None

        result = simulate(
            bars_by_symbol,
            strategies=strategies or config.strategies,
            position_size=position_size or config.position_size,
            max_positions=config.max_positions,
            max_entries_per_day=config.max_entries_per_day,
            exit_params=params,
            earnings_by_symbol=earnings_by_symbol,
            earnings_blackout_days=config.earnings_blackout_days if blackout else 0,
            sizing_mode=sizing_mode or config.sizing_mode,
            capital=capital,
            fill=fill,
            entry_fill=entry_fill or default_entry_fill(config.timeframe),
            start=start,
            end=end,
            timeframe=config.timeframe,
            regime_bars=regime_series,
            daily_by_symbol=daily_by_symbol or None,
            settlement=settlement,
            bridge=bridge,
            young_sessions=young_sessions,
            young_after=young_after,
            rotate_vix_max=rotate.vix_max,
        )
        result.overrides = overrides
        result.skipped = no_history + result.skipped
        return result

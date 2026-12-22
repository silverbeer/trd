"""The trading engine.

One `scan()` is the whole loop: refresh quotes, walk every open position through
the exit rules, then run the entry strategies over the universe and take the
best-ranked candidates that still fit inside the position limit.

A paper engine records its fills as ordinary txn rows in a *simulation* account,
so everything trd already knows how to do — FIFO, portfolio, equity curve, XIRR,
drawdown — works on the engine account without a line of new code.
`engine_position` holds only what a transaction cannot express: which rule fired,
why, and where the stops sit.

A live engine trades a *real* account and fills nothing itself: where paper
would write a txn, it writes an order intent (`order_intent`) and leaves the
book as it is. The broker's fill is ingested separately.

Signals are computed on stored daily bars with the live quote folded in as the
forming bar, so the math is the same daily math the indicator panel shows, but
the engine can react intraday.
"""

from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import duckdb
from pydantic import BaseModel, computed_field

from trd.build import build_version
from trd.data.market_calendar import REGULAR_CLOSE, session_close, session_close_minute
from trd.db.connection import duckdb_written_by
from trd.engine import (
    DEFAULT_EXIT_PARAMS,
    EXIT_REGISTRY,
    ExitDecision,
    evaluate_exits,
    missing_rules,
    regime,
)
from trd.engine import REGISTRY as STRATEGIES
from trd.engine.bars import (
    DAILY,
    INTRADAY_MINUTES,
    BarSource,
    at_storage_precision,
    day_mode_on_daily_bars,
    sessions_to_bars,
    validate_timeframe,
)
from trd.engine.base import StrategyContext, indicator, last
from trd.engine.exits import (
    MANUAL_EXIT_RULE,
    ROTATE_EXIT_RULE,
    exit_quantity,
    flat_at_on,
    fractional_params,
    is_manual_exit,
    is_rotate_exit,
)
from trd.engine.laggard import WINDOW_MINUTES as LAGGARD_WINDOW_MINUTES
from trd.engine.laggard import day_pct, gap_param, laggard_exit
from trd.engine.regime import REGIME_SYMBOLS
from trd.engine.settlement import CashLedger, Flow, ledger, settles_on, unsettled_funding
from trd.engine.temperature import market_temperature
from trd.errors import ProviderError, TrdError
from trd.learn import GLOSSARY
from trd.models import (
    LET_RUN_SKIPS,
    Account,
    AccountType,
    Bar,
    CashBlock,
    CashRefusal,
    DailyBar,
    EngineConfig,
    EngineGuard,
    EngineHuman,
    EngineMode,
    EnginePosition,
    EngineRun,
    EngineStatus,
    ExitOutlook,
    Instrument,
    IntentStatus,
    MarketTemperature,
    OrderIntentRow,
    PositionRow,
    Quote,
    Side,
    SignalRow,
    SizingMode,
    StrategyStat,
    Temperature,
    TradeExplanation,
    intent_expiry_cutoff,
    is_human,
)
from trd.models.engine import STALE_INTENT_MINUTES, ShortName
from trd.providers.base import MarketDataProvider
from trd.repos import (
    AccountRepo,
    EarningsRepo,
    InstrumentRepo,
    PriceRepo,
    TransactionRepo,
    WatchlistRepo,
)
from trd.repos.engine import (
    CashRefusalRepo,
    EngineConfigRepo,
    EngineHumanRepo,
    EnginePositionRepo,
    EngineRunRepo,
    EngineSignalRepo,
    HotTargetRepo,
    LetRunRepo,
    OrderIntentRepo,
)
from trd.services.engine_config import rotation_active, rotation_refused
from trd.services.guard import CapTally, GuardService, stuck_intents, waiting_exits
from trd.services.off_hours import OrderTiming, in_session, order_timing
from trd.services.rotation import (
    Holding,
    RotationSettings,
    coldest,
    rotation_rule,
    rotation_settings,
)
from trd.timeframes import SESSION_OPEN_MINUTE

# The profit target's rule key. A human winner's hot-day target (SB-2193) is the
# same exit at a higher level, recorded under the same rule so every report and
# scorecard already reads it as a target.
HOT_TARGET_RULE = "target"


def pct_text(value: Decimal) -> str:
    """A percent as typed: 10 not 1E+1, 2.5 not 2.500 (SB-2196)."""
    return f"{value.normalize():f}"


def human_target_reason(entry: Decimal, target: Decimal) -> str:
    """Why a human position sold at its own target: the percent over its entry."""
    pct = ((target / entry - 1) * 100).quantize(Decimal("0.1"))
    return f"hit the +{pct_text(pct)}% target at {target:.2f} (entry {entry:.2f}) — took the win"


DEFAULT_ENGINE_ACCOUNT = "engine-sim"
# What a manual close records as its reason when none is given (SB-1741).
DEFAULT_MANUAL_REASON = "closed by hand (trd engine close)"
DEFAULT_ENGINE_WATCHLIST = "engine"
DEFAULT_POSITION_SIZE = Decimal("1000")
DEFAULT_MAX_POSITIONS = 5
# No new entry when a print lands within this many days. Three sessions is enough
# to keep a fresh trade out of a binary event without blacking out half the month.
DEFAULT_EARNINGS_BLACKOUT_DAYS = 3
# How long before a day-mode engine's flat time it stops taking new entries.
ENTRY_CUTOFF_MINUTES = 30

# Sessions a configured strategy may go without firing a single signal — taken
# or passed over — before status says so. Ten is two weeks: long enough that a
# rare setup (macd_cross fires a handful a week across a hundred names) is not
# flagged, short enough that a rule which cannot fire at all is caught inside
# the month rather than after two (SB-1341).
SILENT_STRATEGY_SESSIONS = 10

# A rotation reads the market off settled daily SPY/VIX bars (SB-1941). Older than
# this many calendar days — a long weekend is four — and the sync has stopped:
# the check fails closed rather than judge today on a week-old close.
ROTATE_MARKET_MAX_AGE_DAYS = 5


def entry_opens_at(params: dict[str, float]) -> int | None:
    """Minute-of-day before which no new trade is opened, or None when off.

    `entry_delay_minutes` after the session open. Shared by the live scanner and
    the backtest, so a sweep that measures a delay measures the gate that would
    actually run.
    """
    delay = int(params.get("entry_delay_minutes", 0))
    if delay <= 0:
        return None
    return SESSION_OPEN_MINUTE + delay


def entry_cutoff(params: dict[str, float], on: date) -> int | None:
    """Minute-of-day after which a day-mode engine stops opening trades on `on`.

    Returns None when `flat_at_minute` is off, which is every swing engine.
    ENTRY_CUTOFF_MINUTES before the flat time in force that day (`flat_at_on`), so
    a 13:00 half-day stops entries at 12:25 rather than 15:25. Minute-of-day, not
    HHMM: 15:55 minus 30 minutes is 15:25, and HHMM arithmetic would say 15:25 too
    only by luck — 16:05 minus 30 would give 15:75. Shared by the live scanner, the
    backtest and the edge study, so the three cannot disagree on a half-day.
    """
    flat_at = flat_at_on(int(params.get("flat_at_minute", 0)), on)
    if flat_at <= 0:
        return None
    return (flat_at // 100) * 60 + (flat_at % 100) - ENTRY_CUTOFF_MINUTES


# Ten liquid, heavily-covered names. Small enough to reason about by hand, which
# is the point of a monitor-mode dry run — you should be able to check the
# engine's homework on every trade it takes.
DEFAULT_UNIVERSE = [
    "AAPL",
    "MSFT",
    "NVDA",
    "AMZN",
    "GOOGL",
    "META",
    "AVGO",
    "AMD",
    "TSLA",
    "NFLX",
]


class ScanSignal(BaseModel):
    symbol: str
    strategy: str
    score: float
    reason: str
    price: Decimal
    acted: bool = False


class ScanFill(BaseModel):
    """One fill, with the context needed to explain it without a second lookup.

    Everything below the first block is optional because a fill is also produced
    in places that have no position to describe yet, and because an older stored
    result should still load. Nothing here is new data: it is what
    `EnginePosition` already knows, carried to the notifier so the message layer
    never has to recompute a stop or a risk figure and get it subtly different.
    """

    symbol: str
    strategy: str
    quantity: Decimal
    price: Decimal
    reason: str
    rule: str | None = None
    pnl: Decimal | None = None
    r_multiple: Decimal | None = None

    # --- the trade
    entry_price: Decimal | None = None
    opened_at: datetime | None = None
    closed_at: datetime | None = None

    # --- the risk it was taken with
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    risk_per_share: Decimal | None = None
    # Planned 1R in dollars: risk per share x the size taken at entry. Distinct
    # from `r_multiple`, which is what the trade actually returned in those units.
    planned_1r: Decimal | None = None

    # --- why it was taken, and how it actually filled
    setup: str | None = None
    trigger_price: Decimal | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def slippage_per_share(self) -> Decimal | None:
        """Fill minus the level the rule triggered at.

        Negative means the fill was worse than the level for a long: the stop said
        get out at 355.71 and the trade left at 354.46. Only meaningful for the
        rules that name a level — an indicator or time exit has no intended price,
        so there is nothing to have slipped against.
        """
        if self.trigger_price is None:
            return None
        return self.price - self.trigger_price

    @computed_field  # type: ignore[prop-decorator]
    @property
    def slippage_total(self) -> Decimal | None:
        per_share = self.slippage_per_share
        if per_share is None:
            return None
        return per_share * self.quantity

    @computed_field  # type: ignore[prop-decorator]
    @property
    def held_for(self) -> timedelta | None:
        if self.opened_at is None or self.closed_at is None:
            return None
        return self.closed_at - self.opened_at


class ManualClose(BaseModel):
    """What one `trd engine close` did (SB-1741).

    Paper: `fill` is the sale, booked at the quote, and the position is closed.
    Live: `intent` is the SELL handed to the outbox — nothing is sold until the
    broker's fill is ingested, and the position stays open until then.
    """

    symbol: str
    mode: EngineMode
    intent: OrderIntentRow | None = None
    fill: ScanFill | None = None
    # A PENDING exit the engine had already decided for the whole position,
    # relabelled manual in place (same id and ref_id) rather than replaced: the
    # runner may already have placed it. `intent` is that row. With the rule it had.
    adopted: int | None = None
    adopted_rule: str | None = None
    # This name's lapsed intents, swept so they are not mistaken for an exit
    # still at the broker (ids). Other names' are left to the scan.
    expired: list[int] = []
    # Live only: the kill switch was on. A manual close is still handed over.
    halted: bool = False
    warning: str | None = None
    # Set by the CLI when --rm took the name out of the universe as well.
    removed: str | None = None


class ScanRotation(BaseModel):
    """The one swap a paper scan made on a full book (SB-1941): which holding it
    sold, at what R, and the signal it made room for."""

    sold: str
    sold_r: Decimal
    bought_for: str
    score: float
    # The score of the signal that opened the holding — what `rotate_margin`
    # was measured against.
    entry_score: float | None = None


class ScanResult(BaseModel):
    run_id: int
    at: datetime
    paper: bool
    scanned: int
    signals: list[ScanSignal] = []
    opened: list[ScanFill] = []
    closed: list[ScanFill] = []
    skipped: list[str] = []
    open_positions: int = 0
    capacity: int = 0
    # A live engine fills nothing: what paper would have put in `opened` and
    # `closed` arrives here instead, as the orders it decided to place.
    mode: EngineMode = EngineMode.PAPER
    intents: list[OrderIntentRow] = []
    # The kill switch as this pass found it (live only). `auto_halt` is set only
    # on the pass whose loss check tripped it, so a notifier alerts exactly once.
    halted: bool = False
    halt_reason: str | None = None
    auto_halt: str | None = None
    # The market as this pass read it (SB-1538). Recorded, shown, decides nothing.
    temperature: MarketTemperature | None = None
    # SB-1628: entries ranked and refused because settled cash could not pay,
    # best score first. `cash_alert` is set only on a live pass whose refusals
    # are the session's first, so a notifier alerts once a session, not per scan.
    cash_refused: list[CashRefusal] = []
    cash_alert: bool = False
    # SB-1735: SELL intents this pass's sweep expired — a stop or exit whose
    # approval lapsed unanswered. The position is still open.
    expired_exits: list[OrderIntentRow] = []
    # SB-1941: the full-book swap this pass made, or None. Why one did NOT happen
    # is a line in `skipped`, written only when the top candidate scored enough.
    rotation: ScanRotation | None = None

    @property
    def quiet(self) -> bool:
        return (
            not self.signals
            and not self.opened
            and not self.closed
            and not self.intents
            and not self.auto_halt
        )


class EntryPlan(BaseModel):
    """A sized fill at the last bar's close: how much, and where the exits sit."""

    quantity: Decimal
    stop_price: Decimal
    target_price: Decimal
    atr: Decimal


# In fixed-risk mode a very tight stop implies a very large position: risking
# $100 on a name whose stop sits 1% away wants $10,000 of stock. Cap the capital
# committed at this multiple of the budget and accept the smaller risk, rather
# than letting one calm name swallow the account. Taking the smaller of the two
# is ordinary risk management — under-risking is safe, over-committing is not.
MAX_EXPOSURE_MULTIPLE = Decimal(20)


def trail_fields(exit_params: dict[str, float]) -> dict[str, Decimal]:
    """The trail params a PositionRow needs, from an engine's exit params, so the
    stop a view shows is the one TrailingStop fires at (SB-1826)."""
    return {
        "trail_atr_mult": Decimal(str(exit_params.get("trail_atr_mult", 3.0))),
        "trail_activate_r": Decimal(str(exit_params.get("trail_activate_r", 0.0))),
    }


# The ATR every stop is sized from. A human buy of a young listing may use fewer
# sessions (`trd.services.human.YOUNG_MIN_ATR_SESSIONS`); nothing else does.
ATR_PERIOD = 14


def stop_distance(atr: Decimal, exit_params: dict[str, float]) -> Decimal:
    """How far below the entry the initial stop sits: ATR times the configured
    multiple, which is also 1R.

    Its own function because two callers need it and only one of them is filling
    a trade: `plan_entry` sets a real stop, and the outcome study prices what the
    stop *would* have been on a signal the engine passed over. A second copy of
    this line would make a counterfactual R and a real R silently different units.
    """
    return atr * Decimal(str(exit_params.get("stop_atr_mult", 2.0)))


def entry_levels(
    price: Decimal, atr: Decimal, exit_params: dict[str, float]
) -> tuple[Decimal, Decimal]:
    """Initial stop and target for an entry at `price`: stop one R below, target
    `target_r` R above, with R = `stop_distance`.

    Shared by `plan_entry` (a paper fill, at the bar's close) and live fill ingest
    (at the broker's price), so a live position's levels are derived exactly the
    way a paper one's are — only the entry price differs.
    """
    stop = price - stop_distance(atr, exit_params)
    target = price + (price - stop) * Decimal(str(exit_params.get("target_r", 2.0)))
    return stop, target


def percent_levels(
    price: Decimal, stop_pct: Decimal, target_pct: Decimal
) -> tuple[Decimal, Decimal]:
    """Stop and target a fixed percent below and above `price` — the human
    sleeve's percent exits (SB-2189). Used at the buy (off the price seen) and
    again at the fill (off the price paid), as `entry_levels` is."""
    hundred = Decimal(100)
    return price * (1 - stop_pct / hundred), price * (1 + target_pct / hundred)


def plan_entry(
    bars: Sequence[Bar],
    position_size: Decimal,
    exit_params: dict[str, float],
    sizing_mode: SizingMode = SizingMode.EXPOSURE,
    atr_period: int = ATR_PERIOD,
) -> tuple[EntryPlan | None, str | None]:
    """Quantity, initial stop and target for an entry at the last bar's close.

    `atr_period` is 14 everywhere but a human buy of a name too young to have 15
    bars (SB-1919), which sizes its stop off the sessions it has.

    Shared by the live engine and the backtest so their fills cannot drift apart.
    Returns (plan, skip_reason); both None when the numbers refuse without a story
    worth telling (non-positive price, or a stop that would sit below zero).

    `position_size` means different things per mode. Under EXPOSURE it is the
    dollars committed, so every position is the same size and the dollars at risk
    float with the stop distance — measured on a live book, 1R ranged from $31 to
    $332. Under RISK it is the dollars lost if the stop is hit, so R is constant
    and the capital committed floats instead.

    Fractional quantity, because flooring to whole shares silently un-fixes
    fixed-dollar sizing: a $340 name in a $1000 slot gets $680 of exposure and a
    $1278 name gets none at all, so price alone re-weights the book and quietly
    drops the expensive half of the universe. 6dp matches broker fill precision
    and sits well inside the DECIMAL(24, 8) the txn and position tables store.
    """
    price = bars[-1].close
    if price <= 0:
        return None, None
    atr = last(indicator("atr", bars, period=atr_period)["value"])
    if atr is None or atr <= 0:
        return None, "no ATR yet — cannot size the stop"
    atr_dec = Decimal(str(atr))
    stop, target = entry_levels(price, atr_dec, exit_params)
    if stop <= 0:
        return None, None
    risk_per_share = price - stop

    if sizing_mode == SizingMode.RISK:
        wanted = position_size / risk_per_share
        # Never commit more than the cap, even if that means risking less.
        affordable = position_size * MAX_EXPOSURE_MULTIPLE / price
        quantity = min(wanted, affordable).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    else:
        quantity = (position_size / price).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)

    if quantity <= 0:
        return None, (
            f"{price:.2f}/share against a {position_size:.0f} "
            f"{'risk budget' if sizing_mode == SizingMode.RISK else 'position size'} "
            "rounds to nothing"
        )
    return EntryPlan(quantity=quantity, stop_price=stop, target_price=target, atr=atr_dec), None


def strategy_stats(
    closed: list[EnginePosition], open_counts: dict[str, int] | None = None
) -> list[StrategyStat]:
    """Group closed trades into the per-strategy scorecard. Shared by the live
    report and the backtest so the two read on the same scale.

    A manual close (`trd engine close`) is left out: its exit was the owner's
    decision, and scoring it would credit or blame the strategy for it. Its money
    still counts everywhere dollars are summed — just not here. A human slot
    (SB-1742) is left out whole for the same reason: its entry was the owner's."""
    open_counts = {k: v for k, v in (open_counts or {}).items() if not is_human(k)}
    grouped: dict[str, list[EnginePosition]] = {}
    for position in closed:
        if is_manual_exit(position.exit_rule) or is_human(position.strategy):
            continue
        grouped.setdefault(position.strategy, []).append(position)

    stats: list[StrategyStat] = []
    for key in sorted(set(grouped) | set(open_counts)):
        trades = grouped.get(key, [])
        wins = [p for p in trades if (p.realized_pnl or Decimal(0)) > 0]
        losses = [p for p in trades if (p.realized_pnl or Decimal(0)) <= 0]
        win_pcts = [p.pnl_pct_at(p.exit_price) for p in wins]
        loss_pcts = [p.pnl_pct_at(p.exit_price) for p in losses]
        rs = [p.realized_r for p in trades if p.realized_r is not None]
        stats.append(
            StrategyStat(
                strategy=key,
                trades=len(trades),
                wins=len(wins),
                losses=len(losses),
                total_pnl=sum((p.realized_pnl or Decimal(0) for p in trades), Decimal(0)),
                avg_win_pct=_mean(win_pcts),
                avg_loss_pct=_mean(loss_pcts),
                avg_r=_mean(rs),
                open_trades=open_counts.get(key, 0),
            )
        )
    return stats


# Which indicators each entry rule actually consults. Resolved from the strategy
# rather than parsed out of its prose: the reason text is written for humans and
# will be reworded, but what a rule reads is a property of the rule.
STRATEGY_TERMS: dict[str, list[str]] = {
    "momentum": ["sma", "rsi", "volratio"],
    "breakout": ["volratio", "sma"],
    "pullback": ["rsi", "sma"],
    "macd_cross": ["macd", "sma"],
}
# Always worth having in front of you when reading a trade, whatever fired it.
UNIVERSAL_TERMS = ["r-multiple", "initial-stop", "trailing-stop", "profit-target"]


class EngineService:
    def __init__(self, conn: duckdb.DuckDBPyConnection, provider: MarketDataProvider) -> None:
        self.conn = conn
        self.provider = provider
        self.accounts = AccountRepo(conn)
        self.instruments = InstrumentRepo(conn)
        self.prices = PriceRepo(conn)
        self.txns = TransactionRepo(conn)
        self.watchlists = WatchlistRepo(conn)
        self.earnings = EarningsRepo(conn)
        self.configs = EngineConfigRepo(conn)
        self.runs = EngineRunRepo(conn)
        self.cash_refusals = CashRefusalRepo(conn)
        self.signals = EngineSignalRepo(conn)
        self.positions = EnginePositionRepo(conn)
        self.intents = OrderIntentRepo(conn)
        self.guards = GuardService(conn)
        self.humans = EngineHumanRepo(conn)
        self.let_run = LetRunRepo(conn)
        self.hot_targets = HotTargetRepo(conn)

    # ---------------------------------------------------------------- setup

    def init(
        self,
        account_name: str = DEFAULT_ENGINE_ACCOUNT,
        watchlist: str = DEFAULT_ENGINE_WATCHLIST,
        position_size: Decimal = DEFAULT_POSITION_SIZE,
        max_positions: int = DEFAULT_MAX_POSITIONS,
        symbols: list[str] | None = None,
        strategies: list[str] | None = None,
        exit_params: dict[str, float] | None = None,
        earnings_blackout_days: int = DEFAULT_EARNINGS_BLACKOUT_DAYS,
        sizing_mode: SizingMode = SizingMode.EXPOSURE,
        timeframe: str = DAILY,
        max_entries_per_day: int = 0,
        capital: Decimal | None = None,
        mode: EngineMode = EngineMode.PAPER,
    ) -> tuple[EngineConfig, Account, list[str]]:
        """Create (or re-point) the engine: an account, a watchlist universe, and
        the rule set. Returns the symbols now in the universe.

        Paper trades a simulation account and fills its own decisions. Live trades
        a real account and writes order intents instead — and is refused unless it
        is a cash-account swing engine: a capital (the T+1 ledger is how it avoids
        orders the broker would reject), daily bars, and no flat-at.
        """
        if position_size <= 0:
            raise TrdError("Position size must be positive.")
        if earnings_blackout_days < 0:
            raise TrdError("Earnings blackout days cannot be negative.")
        if max_entries_per_day < 0:
            raise TrdError("Max entries per day cannot be negative (0 disables the budget).")
        if max_positions < 1:
            raise TrdError("Max positions must be at least 1.")
        if capital is not None and capital <= 0:
            raise TrdError("Capital must be positive (omit it to leave the cash ledger off).")

        keys = (
            strategies
            if strategies is not None
            else sorted(k for k, s in STRATEGIES.items() if s.default)
        )
        unknown = [k for k in keys if k not in STRATEGIES]
        if unknown:
            known = ", ".join(sorted(STRATEGIES))
            raise TrdError(f"Unknown strategies: {', '.join(unknown)}. Available: {known}")
        if not keys:
            raise TrdError("Enable at least one strategy.")

        validate_timeframe(timeframe)

        params = {**DEFAULT_EXIT_PARAMS, **(exit_params or {})}
        bad = sorted(set(params) - set(DEFAULT_EXIT_PARAMS))
        if bad:
            raise TrdError(
                f"Unknown exit params: {', '.join(bad)}. "
                f"Available: {', '.join(sorted(DEFAULT_EXIT_PARAMS))}"
            )
        existing = self.accounts.get_by_name(account_name)
        # Before the day-mode check below: its advice ("pass an intraday
        # timeframe") is the one thing a live engine is refused too.
        if mode == EngineMode.LIVE:
            # The default name says "sim". A real-money account must be named on
            # purpose, never fall out of a default meant for paper.
            if account_name == DEFAULT_ENGINE_ACCOUNT:
                raise TrdError(
                    f"A live engine trades real money: name its account with --account "
                    f"(the default '{DEFAULT_ENGINE_ACCOUNT}' is for paper)."
                )
            self._refuse_live(capital, timeframe, params, existing)

        # A day engine on daily bars is the bug this timeframe exists to fix: a
        # stop at 2 x the daily ATR cannot be reached inside one session, so every
        # trade exits on the clock and its R-multiples describe risk it never took.
        refused = day_mode_on_daily_bars(timeframe, int(params.get("flat_at_minute", 0)))
        if refused:
            raise TrdError(f"{refused} Pass --timeframe {'/'.join(INTRADAY_MINUTES)}.")
        # The same refusals 'trd engine config set' applies (SB-1941): a whole
        # number where one is read, and no rotation where the scan cannot run one.
        fractional = fractional_params(params)
        if fractional:
            raise TrdError(f"{', '.join(fractional)}: must be a whole number.")
        refused = rotation_refused(params, mode == EngineMode.LIVE)
        if refused:
            raise TrdError(refused)

        if mode == EngineMode.LIVE:
            account = existing or self.accounts.create(account_name, AccountType.REAL)
        else:
            if existing is not None and existing.type != AccountType.SIMULATION:
                raise TrdError(
                    f"Account '{account_name}' is a real account. A paper engine only trades "
                    "simulation accounts — pick another name, or pass --live."
                )
            account = existing or self.accounts.create(account_name, AccountType.SIMULATION)

        board = self.watchlists.get_or_create(watchlist)
        for symbol in symbols if symbols is not None else DEFAULT_UNIVERSE:
            instrument = self.instruments.get_by_symbol(symbol)
            if instrument is None:
                instrument = self.instruments.insert(self.provider.get_info(symbol))
            self.watchlists.add_item(board.id, instrument.id)

        config = self.configs.upsert(
            account.id,
            watchlist,
            position_size,
            max_positions,
            keys,
            params,
            earnings_blackout_days,
            sizing_mode,
            timeframe,
            max_entries_per_day,
            capital,
            mode,
        )
        # The hard caps, from the config they guard. Only when none are stored:
        # a re-init must not quietly release a kill switch or reset a chosen cap.
        self.guards.seed(config, datetime.now())
        universe = [i.symbol for _, i in self.watchlists.items(board.id)]
        return config, account, universe

    @staticmethod
    def _refuse_live(
        capital: Decimal | None,
        timeframe: str,
        params: dict[str, float],
        existing: Account | None,
    ) -> None:
        """Why this configuration cannot be a live engine, raised; silent if it can.

        Every refusal is a property of the account a live engine trades — a cash
        account at a broker — not a preference. Checked before anything is
        created, so a refused init leaves no half-made real account behind.
        """
        if existing is not None and existing.type != AccountType.REAL:
            raise TrdError(
                f"Account '{existing.name}' is a simulation account. A live engine trades "
                "a real account — name the brokerage account with --account."
            )
        if capital is None:
            raise TrdError(
                "A live engine needs --capital. It trades a cash account, where sale "
                "proceeds settle T+1; without the settled-cash ledger it would place "
                "orders the broker rejects."
            )
        if timeframe != DAILY:
            raise TrdError(
                f"A live engine runs on daily bars (--timeframe {DAILY}), not {timeframe}. "
                "Its orders wait on a broker and, with approvals on, on a person — an "
                "intraday stop cannot be honoured at that pace."
            )
        if int(params.get("flat_at_minute", 0)) > 0:
            raise TrdError(
                "A live engine cannot use --flat-at. Day mode recycles cash inside one "
                "session, and a cash account cannot spend a sale's proceeds until T+1."
            )

    def config(self) -> EngineConfig:
        config = self.configs.get()
        if config is None:
            raise TrdError("No engine configured. Run 'trd engine init' first.")
        return config

    # ------------------------------------------------------------- settled cash

    def cash(self, today: date | None = None) -> CashLedger | None:
        """The engine account's settled-cash ledger, or None when it is off.

        Built from the account's own txns, which is every fill the engine has
        made — so the same rows that drive FIFO and the equity curve drive this,
        and there is no second cash balance to drift from them.
        """
        config = self.config()
        if config.capital is None:
            return None
        return self._ledger(config, self.account(), today or date.today())

    def _ledger(self, config: EngineConfig, account: Account, today: date) -> CashLedger:
        """The ENGINE sleeve's ledger: what scan entries may spend.

        With no human sleeve it is the whole account, exactly as before SB-1742.
        With one, it starts from capital minus the human capital and replays every
        fill but the human ones — so a human buy never spends the engine's cash
        and a cash-blocked entry is the engine's own shortfall.
        """
        assert config.capital is not None
        human = self.human_sleeve(config, account)
        flows = self._flows(account)
        capital = config.capital
        if human is not None:
            flows = list((Counter(flows) - Counter(self._human_flows(account))).elements())
            capital -= human.capital
        return self._reserve(ledger(capital, flows, today, config.bridge), account, human=False)

    def human_cash(self, today: date | None = None) -> CashLedger | None:
        """The human sleeve's ledger, or None with no human sleeve (SB-1742).

        Starts from the human capital, replays only the fills of human intents,
        and fronts proceeds with the human bridge — the same arithmetic as the
        engine's, over the other half of the account.
        """
        config = self.config()
        account = self.account()
        human = self.human_sleeve(config, account)
        if human is None:
            return None
        cash = ledger(
            human.capital, self._human_flows(account), today or date.today(), human.bridge
        )
        return self._reserve(cash, account, human=True)

    def account_cash(self, today: date | None = None) -> CashLedger | None:
        """The whole account's ledger — both sleeves, both bridges. What the
        broker holds, so what `reconcile --compare-cash` checks against."""
        config = self.config()
        if config.capital is None:
            return None
        account = self.account()
        human = self.human_sleeve(config, account)
        bridge = (config.bridge or Decimal(0)) + (
            human.bridge or Decimal(0) if human is not None else Decimal(0)
        )
        cash = ledger(config.capital, self._flows(account), today or date.today(), bridge)
        for intent, _ in self.intents.list_open(account.id):
            if intent.side == Side.BUY:
                cash = cash.spend(intent.notional)
        return cash

    def human_sleeve(self, config: EngineConfig, account: Account) -> EngineHuman | None:
        """The live engine's human sleeve, or None (paper engines have none)."""
        if not config.is_live:
            return None
        return self.humans.get(account.id)

    def _flows(self, account: Account) -> list[Flow]:
        return [
            (t.executed_at.date(), t.side, t.quantity, t.price, t.fees)
            for t in self.txns.list_chronological(account.id)
        ]

    def _human_flows(self, account: Account) -> list[Flow]:
        """Every human fill, as the flow fill ingest wrote for it.

        Human slots are live-only, and every live txn is the fill of an intent,
        written from the same quantity, price, fees and time the intent records —
        so these tuples are exactly the human txns' and subtract from the
        account's flows exactly.
        """
        return [
            (
                intent.resolved_at.date(),
                intent.side,
                intent.filled_quantity,
                intent.fill_price,
                intent.fees or Decimal(0),
            )
            for intent, _ in self.intents.list_for(account.id)
            if is_human(intent.strategy)
            and intent.status == IntentStatus.FILLED
            and intent.resolved_at is not None
            and intent.filled_quantity is not None
            and intent.fill_price is not None
        ]

    def _reserve(self, cash: CashLedger, account: Account, *, human: bool) -> CashLedger:
        # An open buy intent has no txn yet, but the broker will take its cash the
        # moment it fills. Reserved here, so the next scan cannot hand the same
        # settled dollars to a second order. A paper engine never writes one.
        # Each sleeve reserves only its own buys.
        for intent, _ in self.intents.list_open(account.id):
            if intent.side == Side.BUY and is_human(intent.strategy) == human:
                cash = cash.spend(intent.notional)
        return cash

    @staticmethod
    def _cash_block(
        config: EngineConfig, cash: CashLedger | None, free_slots: int
    ) -> CashBlock | None:
        """Free slots buying power cannot fill (SB-1628). Exposure sizing only:
        under risk sizing an entry's cost floats with its stop, so there is no
        one-entry figure to fall short of."""
        if cash is None or config.sizing_mode != SizingMode.EXPOSURE:
            return None
        return cash.block(free_slots, config.position_size)

    def set_capital(self, capital: Decimal | None) -> EngineConfig:
        """Switch the cash ledger on at `capital`, or off with None.

        Rewrites ONLY the capital. Not routed through `init`, which rewrites the
        whole row and re-seeds the universe: changing how much cash an engine has
        must not quietly reset its rule set — which is why `engine init` is never
        the way to reconfigure a live engine.
        """
        if capital is not None and capital <= 0:
            raise TrdError("Capital must be positive. Use --off to switch the ledger off.")
        config = self.config()
        if capital is None and config.is_live:
            raise TrdError(
                "A live engine cannot switch the cash ledger off: it trades a cash "
                "account, and without settled cash it would place orders the broker rejects."
            )
        if capital is not None:
            # The ledger replays the account's whole history from `capital`, so it
            # is the cash the account STARTED with. Set below what that history
            # already spent, it would open negative and refuse every entry for a
            # reason no one could read off the screen.
            # Replayed from zero, the cash left is minus what the history spent.
            # The whole account's history, human fills included (SB-1742): the
            # capital is the total of both sleeves.
            history = ledger(Decimal(0), self._flows(self.account()), date.today())
            spent = -(history.settled + history.unsettled)
            if capital < spent:
                raise TrdError(
                    f"Capital {capital:,.2f} is less than this account's history has "
                    f"already spent ({spent:,.2f} net of sales). The ledger replays every "
                    "fill from the starting cash, so pass the cash the account began with "
                    "— or start a fresh engine home for a cash-account book."
                )
        return self.configs.upsert(
            config.account_id,
            config.watchlist,
            config.position_size,
            config.max_positions,
            list(config.strategies),
            dict(config.exit_params),
            config.earnings_blackout_days,
            config.sizing_mode,
            config.timeframe,
            config.max_entries_per_day,
            capital,
            config.mode,
            # The bridge fronts proceeds the ledger tracks; with the ledger off it
            # has nothing to front, and must not come back on with a new capital.
            config.bridge if capital is not None else None,
        )

    def set_bridge(self, bridge: Decimal | None) -> EngineConfig:
        """Set the settlement bridge, or clear it with None (SB-1445).

        The bridge is spare settled cash the owner keeps in the broker account
        beyond the capital. trd never reads that account, so this number is the
        owner's word for it: the scan may front up to this much of the proceeds
        still settling, and the broker's own buying power stays the authority.
        Rewrites ONLY the bridge, the same way set_capital rewrites only the
        capital. Needs the ledger on — with no capital nothing is settling.
        """
        if bridge is not None and bridge <= 0:
            raise TrdError("Bridge must be positive. Use --no-bridge to clear it.")
        config = self.config()
        if bridge is not None and config.capital is None:
            raise TrdError(
                "The cash ledger is off, so there is nothing settling to bridge. "
                "Set a capital first: 'trd engine cash --set AMOUNT'."
            )
        return self.configs.upsert(
            config.account_id,
            config.watchlist,
            config.position_size,
            config.max_positions,
            list(config.strategies),
            dict(config.exit_params),
            config.earnings_blackout_days,
            config.sizing_mode,
            config.timeframe,
            config.max_entries_per_day,
            config.capital,
            config.mode,
            bridge,
        )

    # ------------------------------------------------------- guardrails (live)

    def guard(self) -> EngineGuard:
        """The kill switch and hard caps in force. Refused on paper."""
        return self.guards.live_guard(self.config())

    def set_guard(
        self,
        max_order: Decimal | None = None,
        max_daily: Decimal | None = None,
        max_positions: int | None = None,
        max_loss: Decimal | None = None,
        at: datetime | None = None,
    ) -> EngineGuard:
        return self.guards.set_caps(
            self.config(),
            at or datetime.now(),
            max_order=max_order,
            max_daily=max_daily,
            max_positions=max_positions,
            max_loss=max_loss,
        )

    def halt(self, reason: str | None = None, at: datetime | None = None) -> EngineGuard:
        """Throw the kill switch: no buy intents from the scan, nothing from the
        outbox except manual closes (`trd engine close`). Sells are still decided
        and recorded, so the book shows what the engine would do — they are simply
        not handed to anyone to place. Already halted, the first halt's cause and
        time stand; the reason is added."""
        return self.guards.halt(self.config(), reason, at or datetime.now())

    def resume(self, at: datetime | None = None) -> EngineGuard:
        return self.guards.resume(self.config(), at or datetime.now())

    @staticmethod
    def _verify_rules(config: EngineConfig) -> None:
        """Refuse to trade a rule set this build cannot honour.

        A stored config can outlive the code that understands it, and the failure
        is silent in the worst direction: a day engine whose `session_close` rule
        is missing does not error, it just carries positions overnight — exactly
        the risk the setting exists to forbid. Failing every scan with a loud
        message is the better outcome, because a stopped engine gets noticed and
        a quietly wrong one does not.
        """
        gaps = missing_rules(config.exit_params)
        if not gaps:
            return
        detail = ", ".join(f"{param} needs the '{rule}' rule" for param, rule in gaps)
        raise TrdError(
            f"This build cannot honour the configured rule set ({detail}). "
            f"Running {build_version()}, whose exit rules are: "
            f"{', '.join(sorted(EXIT_REGISTRY))}. The database was configured by a "
            "newer build than the one executing — redeploy before trading again."
        )

    def account(self) -> Account:
        account = next(
            (a for a in self.accounts.list_all() if a.id == self.config().account_id), None
        )
        if account is None:
            raise TrdError("Engine account is missing. Run 'trd engine init' again.")
        return account

    def universe(self) -> list[Instrument]:
        """The names this engine may trade.

        Non-tradable instruments are filtered rather than refused, because this
        is the read path: a universe assembled before `trd engine add` learned to
        reject an index still has one in it, and a scan is not the place to start
        failing. `add` is where the refusal belongs, and it says why.
        """
        board = self.watchlists.get_by_name(self.config().watchlist)
        if board is None:
            return []
        return [
            instrument for _, instrument in self.watchlists.items(board.id) if instrument.tradable
        ]

    # --------------------------------------------------------- market regime

    def ensure_regime_instruments(self) -> list[str]:
        """Make sure SPY and ^VIX exist as instruments so `trd sync` pulls their
        bars. They are deliberately *not* added to the engine watchlist: the
        engine reads them, it never trades them."""
        created: list[str] = []
        for symbol in REGIME_SYMBOLS:
            if self.instruments.get_by_symbol(symbol) is not None:
                continue
            try:
                self.instruments.insert(self.provider.get_info(symbol))
            except ProviderError:
                # An index that will not resolve is not worth failing init over.
                continue
            created.append(symbol)
        return created

    def regime_bars(self, symbol: str) -> list[DailyBar]:
        """Daily bars for a regime instrument, empty when it is not tracked yet.

        Always daily, even on a 5-minute engine: "is the market in a downtrend"
        is a daily question, and asking it of intraday bars answers a different,
        noisier one.
        """
        instrument = self.instruments.get_by_symbol(symbol)
        if instrument is None:
            return []
        return self.prices.daily_bars(instrument.id)

    def regime_block(self, params: dict[str, float]) -> str | None:
        """Why new entries are blocked by market regime right now, or None."""
        if not regime.is_configured(params):
            return None
        return regime.blocks_entries(
            params,
            trend_bars=self.regime_bars(regime.TREND_SYMBOL),
            vix_bars=self.regime_bars(regime.VIX_SYMBOL),
        )

    # ------------------------------------------------------------ bar plumbing

    @staticmethod
    def _sync_hint(source: BarSource) -> str:
        """The command that would actually fetch the bars this engine needs."""
        return "trd sync --intraday" if source.is_intraday else "trd sync --full"

    def _trend_bars(
        self, instrument_id: int, bars: list[Bar], source: BarSource, today: date
    ) -> list[Bar]:
        """Settled daily bars for a rule's trend filter.

        Never the session in progress. On a swing engine that means dropping the
        forming bar off the series the engine already holds; on an intraday one
        it means a second read, because the engine's own bars are minutes wide
        and 200 sessions of them is more history than the provider serves.
        """
        if not source.is_intraday:
            return [bar for bar in bars if source.session(bar) < today]
        return [bar for bar in self.prices.daily_bars(instrument_id) if bar.date < today]

    def bars(self, config: EngineConfig | None = None) -> BarSource:
        """The series this engine reasons over. Every timeframe decision lives in
        BarSource, so nothing below has to ask which timeframe it is running."""
        return BarSource(self.prices, (config or self.config()).timeframe)

    def _earnings_blackout(self, instrument_id: int, today: date, days: int) -> date | None:
        """The earnings date blocking a new entry, or None if the way is clear.

        A 2 x ATR stop bounds the loss at 1R only while price moves continuously.
        An overnight gap skips the level entirely — `StopLoss` compares price to
        the stop, so the exit fills at the next morning's price, not at the stop.
        A trade the engine believes risks 1R can realise several, and because
        `report` averages R-multiples the whole scorecard then describes a risk
        profile the engine is not actually running.

        Entries *after* a print stay allowed on purpose: the gap-and-volume day is
        exactly what `breakout` exists to catch. This removes the coin flip, not
        the setup it creates.
        """
        if days <= 0:
            return None
        next_date = self.earnings.next_for_instrument(instrument_id, today)
        if next_date is None:
            return None
        return next_date if (next_date - today).days <= days else None

    def _quotes(self, symbols: list[str]) -> dict[str, Quote]:
        if not symbols:
            return {}
        try:
            return self.provider.get_quotes(symbols)
        except ProviderError:
            return {}

    def quote_symbols(self) -> list[str]:
        """Every symbol the next scan will want a quote for: the universe plus
        anything currently held, since an open position must be managed even
        after it leaves the watchlist.

        Split out so the caller can fetch quotes *before* opening the database.
        The provider call takes seconds and needs no database at all, and DuckDB
        allows a single writer — so fetching it on an open connection blocks every
        reader for the length of a network round trip. See `prefetched_quotes`.
        """
        universe = self.universe()
        # SPY and VIX ride along for the market temperature (SB-1538): two more
        # symbols, and with the shared quote cache usually none at all.
        market = set(REGIME_SYMBOLS)
        try:
            account = self.account()
        except TrdError:
            return sorted({i.symbol for i in universe} | market)
        held = self.positions.list_open(account.id)
        return sorted({i.symbol for i in universe} | {i.symbol for _, i in held} | market)

    # ------------------------------------------------------------------ scan

    def scan(
        self,
        paper: bool = True,
        at: datetime | None = None,
        quotes: dict[str, Quote] | None = None,
        entries: bool = True,
    ) -> ScanResult:
        """One pass: manage exits first (freeing capacity), then take new entries.

        `quotes` lets the caller hand in prices fetched before the database was
        opened, which keeps a multi-second network round trip out of the window
        where this process holds DuckDB's single writer lock. Omitted, the scan
        fetches them itself and behaves exactly as before.

        `entries=False` runs the exits and the ranking but takes nothing new.
        It exists for a scan forced outside the session — a deploy check on a
        Sunday — which on 2026-08-16 opened five day-engine positions on stale
        quotes, carried them over the weekend, and gapped them open Monday at an
        average -3R against a stop that was never given a chance to fire.
        """
        config = self.config()
        self._verify_rules(config)
        account = self.account()
        now = at or datetime.now()
        today = now.date()

        universe = self.universe()
        open_positions = self.positions.list_open(account.id)
        symbols = sorted(
            {i.symbol for i in universe}
            | {i.symbol for _, i in open_positions}
            | set(REGIME_SYMBOLS)
        )
        if quotes is None:
            quotes = self._quotes(symbols)
        run = self.runs.start(now, paper)
        temperature = market_temperature(quotes, [i.symbol for i in universe]) if quotes else None

        result = ScanResult(
            run_id=run.id,
            at=now,
            paper=paper,
            scanned=len(universe),
            capacity=config.max_positions,
            mode=config.mode,
            temperature=temperature,
        )

        if config.is_live:
            # Before anything reads the in-flight set: a buy nobody placed or
            # approved before the close must stop holding its slot and its cash.
            # Approvals lapse at the close the day they are raised (measured), 13:00
            # on a half-day.
            lapsed = self.intents.expire_before(account.id, intent_expiry_cutoff(now), now)
            # A buy the outbox withholds as stale would otherwise hold its name and
            # its cash until the close; expired here, this pass can re-plan it fresh.
            lapsed += self.intents.expire_pending_buys_before(
                account.id, now - timedelta(minutes=STALE_INTENT_MINUTES), now
            )
            if lapsed:
                names = ", ".join(f"{i.side.value} {inst.symbol}" for i, inst in lapsed)
                result.skipped.append(f"expired {len(lapsed)} stale intent(s): {names}")
            # An exit that lapses leaves its position open past the rule that said
            # to close it, and nobody had been told (SB-1735). Notified separately.
            result.expired_exits = [
                OrderIntentRow(intent=i, instrument=inst)
                for i, inst in lapsed
                if i.side == Side.SELL
            ]
            # The loss stop, before anything is decided: a book already past its
            # limit must not be added to on this pass. Marked at this pass's quotes.
            if paper:
                tripped = self.guards.check_loss(config, account, now, quotes)
                if tripped is not None:
                    result.auto_halt = tripped
                # The human sleeve's own stop (SB-1742): halts human buys only.
                human_tripped = self.guards.check_human_loss(account, now, quotes)
                if human_tripped is not None:
                    result.skipped.append(human_tripped)
        guard = self.guards.guard(config)
        if guard is not None and guard.halted:
            result.halted = True
            result.halt_reason = guard.halt_reason

        # Orders a live engine already has in flight. An open sell means that
        # position's exit is decided and must not be asked for twice; an open buy
        # is a position in all but the fill — it holds a slot and the name.
        in_flight = [intent for intent, _ in self.intents.list_open(account.id)]
        exiting = {i.position_id for i in in_flight if i.side == Side.SELL and i.position_id}
        buying = {i.instrument_id for i in in_flight if i.side == Side.BUY}
        # Names in human slots (SB-1742): the scan never buys one — a name has one
        # owner at a time — and never counts one against the engine's slots.
        human_held = {
            instrument.id for position, instrument in open_positions if is_human(position.strategy)
        } | {i.instrument_id for i in in_flight if i.side == Side.BUY and is_human(i.strategy)}

        closed_ids = self._run_exits(
            config, account, open_positions, quotes, today, now, paper, result, exiting
        )
        held = {
            instrument.id
            for position, instrument in open_positions
            if position.id not in closed_ids
        } | buying
        # Exits free capacity for entries — that is the point of running them
        # first — but the freed *symbol* must not be a candidate on the same bar.
        # Without this the engine sold and re-bought the same name at the same
        # price in one pass: 15 times on 2026-08-04, 7 on 2026-08-06, NVDA
        # round-tripping 9 times in a session for a net of nothing. On paper it
        # only inflates the trade count; with real fills it is the spread paid
        # twice for no change in position, and every round trip books a closed
        # trade that drags the scorecard toward zero.
        just_closed = {
            instrument.id for position, instrument in open_positions if position.id in closed_ids
        }
        if entries:
            self._run_entries(
                config,
                account,
                universe,
                quotes,
                today,
                now,
                paper,
                held,
                just_closed,
                run.id,
                result,
                guard,
                human_held,
            )
        else:
            result.capacity = max(0, config.max_positions - len(held - human_held))
            result.skipped.append("exits only: no new entries this pass")

        result.open_positions = len(self.positions.list_open(account.id))
        if result.cash_refused:
            # The session's first refusal is the alert; later passes refusing the
            # same empty slot are the same news. Read before this pass writes.
            first = not self.cash_refusals.list_on(account.id, today)
            self.cash_refusals.record(run.id, account.id, result.cash_refused)
            result.cash_alert = config.is_live and paper and first
        self.runs.finish(
            run.id,
            scanned=result.scanned,
            signals=len(result.signals),
            opened=len(result.opened),
            closed=len(result.closed),
            temperature=temperature,
        )
        return result

    def _run_exits(
        self,
        config: EngineConfig,
        account: Account,
        open_positions: list[tuple[EnginePosition, Instrument]],
        quotes: dict[str, Quote],
        today: date,
        now: datetime,
        paper: bool,
        result: ScanResult,
        exiting: set[int] | None = None,
    ) -> set[int]:
        exiting = exiting or set()
        closed_ids: set[int] = set()
        source = self.bars(config)
        let_run = self.let_run.ids()
        laggard_spy = self._laggard_spy(config, result.temperature, now)
        hot_target = self._hot_target(account, result.temperature)
        # Per-position overrides (SB-2194), read only on a hot pass.
        hot_overrides = self.hot_targets.all() if hot_target is not None else {}
        for position, instrument in open_positions:
            stored = source.stored(instrument.id)
            quote = quotes.get(instrument.symbol)
            bars = source.with_live_bar(stored, quote, now)
            if not bars:
                result.skipped.append(f"{instrument.symbol}: no price history for an open position")
                continue
            price = quote.price if quote is not None else bars[-1].close

            # Advance the state machine before the rules read it.
            live = position.model_copy(
                update={
                    "trail_high": max(position.trail_high, price),
                    "bars_held": source.bars_since(stored, position.opened_at),
                }
            )
            skip: frozenset[str] = LET_RUN_SKIPS if position.id in let_run else frozenset()
            # A human winner on a hot day runs past its stored target to the
            # hot-day level (SB-2193): the stored target is skipped and asked
            # again below at the higher of the two. Let-run already skips it.
            pct = hot_overrides.get(position.id, hot_target) if hot_target is not None else None
            hot_level = (
                live.entry_price * (1 + pct / 100)
                if pct is not None
                and pct > 0
                and is_human(position.strategy)
                and position.id not in let_run
                else None
            )
            if hot_level is not None and hot_level > live.target_price:
                skip = skip | {HOT_TARGET_RULE}
            else:
                hot_level = None
            decision = evaluate_exits(
                live,
                bars,
                source.settled(bars, now),
                price,
                config.exit_params,
                now,
                config.timeframe,
                skip=skip,
            )
            if (
                decision is not None
                and decision.rule == HOT_TARGET_RULE
                and is_human(position.strategy)
                and live.entry_price > 0
            ):
                # A human target is a percent of the fill, not the engine's
                # target_r: "hit the 2R target" misdescribed it (SB-2196).
                decision = decision.model_copy(
                    update={"reason": human_target_reason(live.entry_price, live.target_price)}
                )
            if decision is None and hot_level is not None and price >= hot_level:
                decision = ExitDecision(
                    rule=HOT_TARGET_RULE,
                    reason=(
                        f"hot-day target: {price:.2f} reached +{pct_text(pct or Decimal(0))}% "
                        f"({hot_level:.2f}) — let run past the {live.target_price:.2f} target"
                    ),
                    level=hot_level,
                )
            if (
                decision is None
                and laggard_spy is not None
                and quote is not None
                and not is_human(position.strategy)
                and position.id not in let_run
                and position.opened_at.date() < today
            ):
                # The laggard exit (SB-2192): the market's day, which no
                # registered rule is handed, so it is asked after they all pass.
                decision = laggard_exit(
                    day_pct(quote.price, quote.prev_close),
                    laggard_spy,
                    gap_param(config.exit_params),
                )
            if decision is None or position.id in exiting:
                # Also the path for a live position whose sell is already in
                # flight: the state machine keeps advancing, so a rejected order
                # leaves a trail that is current, but nothing asks to sell twice.
                self.positions.touch(
                    position.id, live.trail_high, live.bars_held, source.session(bars[-1])
                )
                continue

            # How much this decision sells. Every rule but `scale_out` sells the
            # remainder; that one takes most of it at the target and leaves a
            # runner. Sized by the shared helper the backtest also calls, so the
            # two cannot round a scaled-out trade differently.
            sold = exit_quantity(live, decision)
            fill = self._exit_fill(
                live, instrument, sold, price, decision.reason, decision.rule, now, decision.level
            )
            if paper and config.is_live:
                warning = self._good_faith_warning(config, account, position, instrument, today)
                if warning is not None:
                    result.skipped.append(warning)
                # The exit is decided, not done: the position stays open and keeps
                # its slot until the broker's fill says it sold. Sized exactly as
                # paper would sell, so a partial (scale_out) asks for the same piece.
                row = self._queue_exit(
                    account, position, instrument, sold, price, decision.reason, decision.rule, now
                )
                self.positions.touch(
                    position.id, live.trail_high, live.bars_held, source.session(bars[-1])
                )
                result.intents.append(row)
                continue
            if paper:
                self.positions.touch(
                    position.id, live.trail_high, live.bars_held, source.session(bars[-1])
                )
                self._book_paper_exit(
                    account,
                    position,
                    instrument,
                    sold,
                    price,
                    now,
                    decision.reason,
                    decision.rule,
                    decision.partial,
                )
                if not decision.partial:
                    closed_ids.add(position.id)
            result.closed.append(fill)
        return closed_ids

    def _hot_target(
        self, account: Account, temperature: MarketTemperature | None
    ) -> Decimal | None:
        """The human sleeve's hot-day target in percent when this pass reads HOT,
        else None (SB-2193). No sleeve = None: there are no human positions. A
        position's own override (SB-2194) is applied by the caller."""
        if temperature is None or temperature.label != Temperature.HOT:
            return None
        sleeve = self.humans.get(account.id)
        return sleeve.hot_target() if sleeve is not None else None

    @staticmethod
    def _laggard_spy(
        config: EngineConfig, temperature: MarketTemperature | None, now: datetime
    ) -> Decimal | None:
        """SPY's day move when the laggard exit may fire this pass, else None.

        All of: `laggard_gap` on, a daily engine (an intraday trade rarely lives
        through a session), a HOT read with SPY in it, and the clock inside the
        last LAGGARD_WINDOW_MINUTES before the session's close — the study
        measured at the close, and a name 4 points behind at 10:00 is not one
        4 points behind at the bell.
        """
        if gap_param(config.exit_params) <= 0 or config.timeframe != DAILY:
            return None
        if temperature is None or temperature.label != Temperature.HOT:
            return None
        if temperature.spy_pct is None:
            return None
        minute = now.hour * 60 + now.minute
        if minute < session_close_minute(now.date()) - LAGGARD_WINDOW_MINUTES:
            return None
        return temperature.spy_pct

    def _exit_fill(
        self,
        position: EnginePosition,
        instrument: Instrument,
        sold: Decimal,
        price: Decimal,
        reason: str,
        rule: str,
        now: datetime,
        level: Decimal | None = None,
    ) -> ScanFill:
        """The fill an exit reports, with the trade's context. Shared by the scan's
        exits and a manual close, so both describe a sale the same way."""
        # The signal this trade was opened on — the setup, in the words the
        # rule used at entry. One lookup per close, and closes are rare.
        signal = self.signals.by_id(position.signal_id) if position.signal_id else None
        return ScanFill(
            symbol=instrument.symbol,
            strategy=position.strategy,
            quantity=sold,
            price=price,
            reason=reason,
            rule=rule,
            pnl=(price - position.entry_price) * sold,
            r_multiple=position.r_multiple_at(price),
            entry_price=position.entry_price,
            opened_at=position.opened_at,
            closed_at=now,
            stop_price=position.stop_price,
            target_price=position.target_price,
            risk_per_share=position.risk_per_share,
            # Against the size taken at entry, which is what R is measured in —
            # not against the remainder, which a trim would have changed.
            planned_1r=position.risk_per_share * position.quantity,
            setup=signal.reason if signal else None,
            trigger_price=level,
        )

    def _queue_exit(
        self,
        account: Account,
        position: EnginePosition,
        instrument: Instrument,
        sold: Decimal,
        price: Decimal,
        reason: str,
        rule: str,
        now: datetime,
        timing: OrderTiming | None = None,
    ) -> OrderIntentRow:
        """A live exit, decided but not done: the SELL intent the outbox hands over.
        Shared by the scan's exits and a manual close, so both ask the same way.
        `timing` shapes a manual close written outside the session (SB-1964)."""
        intent = self.intents.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.SELL,
            quantity=timing.quantity if timing else sold,
            # What was seen when deciding — a reference, never a fill. The order is
            # market, or an after-hours limit when `timing` says so (SB-1964).
            ref_price=price,
            reason=reason,
            strategy=position.strategy,
            created_at=now,
            rule=rule,
            position_id=position.id,
            not_before=timing.not_before if timing else None,
            expires_at=timing.expires_at if timing else None,
            order_type=timing.order_type if timing else None,
            limit_price=timing.limit_price if timing else None,
            market_hours=timing.market_hours if timing else None,
        )
        return OrderIntentRow(intent=intent, instrument=instrument)

    def _book_paper_exit(
        self,
        account: Account,
        position: EnginePosition,
        instrument: Instrument,
        sold: Decimal,
        price: Decimal,
        now: datetime,
        reason: str,
        rule: str,
        partial: bool = False,
    ) -> None:
        """A paper exit filled at `price`: the sell txn, then the position booked.
        Shared by the scan's exits and a manual close."""
        self.txns.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.SELL,
            quantity=sold,
            price=price,
            fees=Decimal(0),
            executed_at=now,
            note=f"engine {position.strategy} exit: {rule}",
        )
        if partial:
            # The trade is not over: cash and part of the R are booked,
            # the stop, target and trail are untouched, and the slot stays
            # occupied. No exit reason is written, because nothing ended.
            self.positions.trim(position.id, sold, price)
        else:
            self.positions.close(position.id, now, price, reason, rule)

    def _good_faith_warning(
        self,
        config: EngineConfig,
        account: Account,
        position: EnginePosition,
        instrument: Instrument,
        today: date,
    ) -> str | None:
        """A warning when selling this position today would be a good-faith
        violation: its buy spent unsettled cash that has not settled by today.

        Should never fire. Every live entry needs settled cash (the ledger refuses
        anything else), so no position the engine bought was paid for with
        unsettled proceeds. It exists because "should never" is a claim about the
        code, and a GFV is a claim the broker makes about the account — the sell
        is still recorded, the warning says it needs a person.
        """
        if config.capital is None:
            return None
        txns = self.txns.list_chronological(account.id)
        prior = []
        for txn in txns:
            if (
                txn.side == Side.BUY
                and txn.instrument_id == instrument.id
                and txn.executed_at == position.opened_at
            ):
                cost = txn.quantity * txn.price + txn.fees
                settles = unsettled_funding(
                    config.capital, prior, txn.executed_at.date(), cost, config.bridge
                )
                if settles is None or settles <= today:
                    return None
                return (
                    f"{instrument.symbol}: GOOD-FAITH VIOLATION RISK — its buy on "
                    f"{txn.executed_at:%Y-%m-%d} spent unsettled cash that settles {settles}; "
                    "selling before then sells shares not yet paid for. Sell intent recorded "
                    "anyway — check before placing it"
                )
            prior.append((txn.executed_at.date(), txn.side, txn.quantity, txn.price, txn.fees))
        return None

    def _rotation_market(self, settings: RotationSettings, today: date) -> str | None:
        """Why the market is not green enough to rotate (SB-1941), or None.

        Read off SETTLED daily bars only — dated before today — because a scan
        runs mid-session and today's daily bar is the 16:00 close it has not
        seen. The daily backtest decides at the close and reads today's bar; an
        intraday one reads the prior close, as this does (SB-1942). Fail closed:
        a series the check needs that is missing, short or more than
        ROTATE_MARKET_MAX_AGE_DAYS old is no licence to sell.
        """
        wanted = [
            (regime.TREND_SYMBOL, settings.regime_sma > 0),
            (regime.VIX_SYMBOL, settings.vix_max > 0),
        ]
        upto: dict[str, list[DailyBar]] = {}
        for symbol, needed in wanted:
            if not needed:
                continue
            if self.instruments.get_by_symbol(symbol) is None:
                return (
                    f"{symbol} is not registered, so the market is never green — run "
                    "'trd engine init' to register the regime instruments, then 'trd sync'"
                )
            bars = [b for b in self.regime_bars(symbol) if b.date < today]
            if not bars:
                return f"no settled {symbol} bars, so the market is never green — run 'trd sync'"
            age = (today - bars[-1].date).days
            if age > ROTATE_MARKET_MAX_AGE_DAYS:
                return (
                    f"{symbol}'s newest bar is {bars[-1].date} ({age} days old) — too stale "
                    "to call the market green; run 'trd sync'"
                )
            if symbol == regime.TREND_SYMBOL and len(bars) < settings.regime_sma:
                return (
                    f"only {len(bars)} settled {symbol} bars, needs {settings.regime_sma} for "
                    f"its {settings.regime_sma}-day — run 'trd sync --full'"
                )
            upto[symbol] = bars
        if regime.is_green(
            settings.regime_sma,
            settings.vix_max,
            trend_bars=upto.get(regime.TREND_SYMBOL),
            vix_bars=upto.get(regime.VIX_SYMBOL),
        ):
            return None
        checks = []
        if settings.regime_sma > 0:
            checks.append(f"{regime.TREND_SYMBOL} above its {settings.regime_sma}-day")
        if settings.vix_max > 0:
            checks.append(f"VIX at or below {settings.vix_max:g}")
        return f"market not green on the last close (needs {' and '.join(checks)})"

    def _rotate(
        self,
        config: EngineConfig,
        account: Account,
        quotes: dict[str, Quote],
        today: date,
        now: datetime,
        candidates: list[tuple[float, Instrument, list[Bar], int | None, ScanSignal]],
        just_closed: set[int],
        result: ScanResult,
    ) -> tuple[float, Instrument, list[Bar], int | None, ScanSignal] | None:
        """Sell the coldest eligible holding for the top-ranked candidate, on a
        PAPER engine with a full book (SB-1941). Returns that candidate when the
        sale was booked — the freed slot is its alone — else None.

        The same rule the backtest replays (`rotation_rule`, `coldest`), and the
        same guard: the sale is justified by the top candidate alone, so it
        happens only if that candidate can then be bought — sized, another name,
        and payable under the T+1 ledger with this sale's proceeds pending. Any
        failure sells nothing. `candidates` must already be ranked.

        Where it cannot match the backtest exactly, it says so: the scan marks a
        holding at its live quote and judges "at its high" against settled
        closes since entry, while a daily backtest marks at today's close with
        today's close in that high — the same rule, read before the close
        instead of at it. The market check reads yesterday's close (as an
        intraday backtest does), and a daily scan's many passes a session are
        one decision point in the backtest, hence the closed-today guard.

        Why no swap happened is one `skipped` line, written only once the top
        candidate cleared rotate_min_score: below it there was nothing to swap
        for, and a line on every pass would bury the ones that matter.
        """
        settings = rotation_settings(config.exit_params)
        if not settings.on or not candidates:
            return None
        top = candidates[0]
        score, instrument, bars, _signal_id, scan_signal = top
        if score < settings.min_score:
            return None
        head = f"rotation: none for {instrument.symbol} (score {score:.2f})"
        if instrument.id in just_closed:
            result.skipped.append(f"{head} — an exit closed it on this bar")
            return None
        source = self.bars(config)
        # A daily backtest decides once per session, so a name closed on that
        # session is never bought back by its rotation (`just_closed` per stamp).
        # A daily scan runs many passes a session: the same guard reads today.
        if not source.is_intraday and instrument.id in self.positions.instruments_closed_on(
            account.id, today
        ):
            result.skipped.append(
                f"{head} — a position in it was closed earlier today; a daily engine "
                "does not buy a name back the session it sold it"
            )
            return None
        opens = SESSION_OPEN_MINUTE + settings.after_minutes
        if now.hour * 60 + now.minute < opens:
            result.skipped.append(f"{head} — not before {opens // 60:02d}:{opens % 60:02d}")
            return None
        if self.positions.count_closed_on(account.id, today, ROTATE_EXIT_RULE):
            result.skipped.append(f"{head} — already rotated today (once a session)")
            return None
        not_green = self._rotation_market(settings, today)
        if not_green is not None:
            result.skipped.append(f"{head} — {not_green}")
            return None

        # The book as the exits left it: closed positions are gone, and one a
        # rule only trimmed this pass is excluded — it already exited once.
        let_run = self.let_run.ids()
        trimmed = {fill.symbol for fill in result.closed}
        held: dict[int, tuple[EnginePosition, Instrument]] = {}
        holdings: list[Holding] = []
        for position, inst in self.positions.list_open(account.id):
            if (
                is_human(position.strategy)
                or position.id in let_run
                or inst.symbol in trimmed
                or position.risk_per_share <= 0
            ):
                continue
            quote = quotes.get(inst.symbol)
            stored = source.stored(inst.id)
            if source.quote_is_stale(stored, quote, now):
                continue  # no fresh print to sell it at
            assert quote is not None
            mark = quote.price
            # Its high is judged on CLOSES — the entry price and every settled
            # bar's close since the entry — not on trail_high, which every pass
            # ratchets with an intraday quote. The backtest's high is its bars'
            # closes (daily bars on a daily engine), so a holding that spiked at
            # 11:00 and faded is still "at its high" to both if no close beat it.
            # The mark is compared at the stored precision of those closes.
            closes = [
                bar.close
                for bar in source.settled(stored, now)
                if source.bar_end(bar) > position.opened_at
            ]
            close_high = max([position.entry_price, *closes])
            signal = self.signals.by_id(position.signal_id) if position.signal_id else None
            held[position.id] = (position, inst)
            holdings.append(
                Holding(
                    position_id=position.id,
                    symbol=inst.symbol,
                    strategy=position.strategy,
                    sessions_held=position.bars_held,
                    r_now=(mark - position.entry_price) / position.risk_per_share,
                    mark=mark,
                    # The score it was taken on (`_mark_acted` stores it).
                    entry_score=signal.score if signal is not None else None,
                    at_high=at_storage_precision(mark) >= close_high,
                    opened_this_session=position.opened_at.date() == today,
                    # Its own target: target_r reaches new entries only.
                    target_r=(position.target_price - position.entry_price)
                    / position.risk_per_share,
                )
            )
        cold = coldest(holdings, rotation_rule(config.exit_params, settings), score)
        if cold is None:
            result.skipped.append(f"{head} — no eligible holding to sell")
            return None
        if cold.symbol == instrument.symbol:
            result.skipped.append(f"{head} — the coldest holding is the same name")
            return None
        plan, _skip = plan_entry(bars, config.position_size, config.exit_params, config.sizing_mode)
        if plan is None:
            result.skipped.append(f"{head} — the replacement cannot be sized")
            return None
        position, sold_instrument = held[cold.position_id]
        sold = position.remaining_quantity
        if config.capital is not None:
            cost = plan.quantity * bars[-1].close
            after = self._ledger(config, account, today).with_pending(
                cold.mark * sold, settles_on(today)
            )
            if cost > after.buying_power:
                # Buying power floored to the cent: never print more than there is.
                power = after.buying_power.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                result.skipped.append(
                    f"{head} — the replacement is unaffordable: ${cost:,.2f} needed, "
                    f"${power:,.2f} buying power with {cold.symbol}'s sale pending (T+1)"
                )
                return None

        entry = f"{cold.entry_score:.2f}" if cold.entry_score is not None else "?"
        reason = (
            f"rotated out at {cold.r_now:+.2f}R for {instrument.symbol} "
            f"(score {score:.2f} vs entry {entry})"
        )
        fill = self._exit_fill(
            position, sold_instrument, sold, cold.mark, reason, ROTATE_EXIT_RULE, now
        )
        self._book_paper_exit(
            account, position, sold_instrument, sold, cold.mark, now, reason, ROTATE_EXIT_RULE
        )
        result.closed.append(fill)
        just_closed.add(sold_instrument.id)
        result.rotation = ScanRotation(
            sold=cold.symbol,
            sold_r=cold.r_now,
            bought_for=scan_signal.symbol,
            score=score,
            entry_score=cold.entry_score,
        )
        return top

    def _run_entries(
        self,
        config: EngineConfig,
        account: Account,
        universe: list[Instrument],
        quotes: dict[str, Quote],
        today: date,
        now: datetime,
        paper: bool,
        held: set[int],
        just_closed: set[int],
        run_id: int,
        result: ScanResult,
        guard: EngineGuard | None = None,
        human_held: set[int] | None = None,
    ) -> None:
        # Human slots hold names (held) but not engine slots (SB-1742).
        engine_held = len(held - (human_held or set()))
        # Without this a day-mode engine can enter at 15:50 and be flattened at
        # 15:55 by session_close — the spread paid twice for five minutes of
        # exposure. Entries stop before the flat time, exits keep running.
        cutoff = entry_cutoff(config.exit_params, now.date())
        if cutoff is not None and (now.hour * 60 + now.minute) >= cutoff:
            result.capacity = max(0, config.max_positions - engine_held)
            result.skipped.append(
                f"no new entries within {ENTRY_CUTOFF_MINUTES}m of the session close — "
                "a fill now would be flattened before it could work"
            )
            return

        # Past a half-day's bell nothing can fill at a price this session will still
        # quote. The scan entrypoint runs to 16:00 on every weekday, so on a 13:00
        # early close this is what stops three hours of entries off a closed market
        # (SB-1775). Exits keep running: the daily bar settles at 16:00 on the clock.
        # A regular session is left as it was: the entrypoint's own window ends it.
        close = session_close(now.date())
        if close != REGULAR_CLOSE and now.time().replace(second=0, microsecond=0) > close:
            result.capacity = max(0, config.max_positions - engine_held)
            result.skipped.append(
                f"no new entries after the {close:%H:%M} close — the session is over"
            )
            return

        opens = entry_opens_at(config.exit_params)
        if opens is not None and (now.hour * 60 + now.minute) < opens:
            result.capacity = max(0, config.max_positions - engine_held)
            result.skipped.append(
                f"no new entries in the first {opens - SESSION_OPEN_MINUTE}m of the session — "
                "the stop is sized from yesterday's bars and is narrowest at the open"
            )
            return

        # Market regime, checked before any symbol is scanned: when the tape is
        # broken there is no name worth ranking. Exits are untouched above — a
        # regime that stops you buying is not a reason to abandon a working stop.
        blocked = self.regime_block(config.exit_params)
        if blocked is not None:
            result.capacity = max(0, config.max_positions - engine_held)
            result.skipped.append(blocked)
            return
        candidates: list[tuple[float, Instrument, list[Bar], int | None, ScanSignal]] = []
        source = self.bars(config)
        for instrument in universe:
            stored = source.stored(instrument.id)
            if not stored:
                result.skipped.append(
                    f"{instrument.symbol}: no price history — run '{self._sync_hint(source)}'"
                )
                continue
            quote = quotes.get(instrument.symbol)
            if source.quote_is_stale(stored, quote, now):
                when = (
                    f"in the {source.current_bucket(now):%H:%M} bar"
                    if source.is_intraday
                    else "today"
                )
                result.skipped.append(
                    f"{instrument.symbol}: no trade print yet {when} — the quote still reads "
                    f"{stored[-1].close}, the prior close, so a fill here would be fiction"
                )
                continue
            bars = source.with_live_bar(stored, quote, now)
            # A signal is identified by the instant its bar opened. For a daily
            # bar that is midnight, which is what keeps a monitor loop from
            # storing the same signal on every pass.
            bar_ts = source.stamp(bars[-1])
            # Computed once per symbol, but applied *after* the strategy runs: a
            # signal blocked by earnings is a real signal on good data, unlike a
            # stale-quote one, and the passed-over signals are half the learning.
            blackout = self._earnings_blackout(instrument.id, today, config.earnings_blackout_days)
            # The trend filter's series. Loaded once per symbol, not once per
            # strategy — three of the four rules want the same 200 daily bars.
            daily = self._trend_bars(instrument.id, bars, source, today)
            withheld = False
            short_by: list[str] = []
            thin_trend: list[str] = []
            for key in config.strategies:
                strategy = STRATEGIES.get(key)
                if strategy is None:
                    continue
                need = strategy.warmup_bars(source.timeframe)
                if len(bars) < need:
                    short_by.append(f"{key} needs {need}")
                    continue
                need_daily = strategy.warmup_daily(source.timeframe)
                if len(daily) < need_daily:
                    thin_trend.append(f"{key} needs {need_daily}")
                    continue
                signal = strategy.evaluate(
                    StrategyContext(bars=bars, daily=daily, timeframe=source.timeframe)
                )
                if signal is None:
                    continue

                price = bars[-1].close
                stored_signal = self.signals.get(instrument.id, key, bar_ts)
                if stored_signal is None:
                    stored_signal = self.signals.insert(
                        run_id=run_id,
                        instrument_id=instrument.id,
                        strategy=key,
                        bar_ts=bar_ts,
                        fired_at=now,
                        price=price,
                        score=signal.score,
                        reason=signal.reason,
                    )
                    result.signals.append(
                        ScanSignal(
                            symbol=instrument.symbol,
                            strategy=key,
                            score=signal.score,
                            reason=signal.reason,
                            price=price,
                        )
                    )
                elif stored_signal.acted:
                    continue  # already traded on this bar's signal

                if blackout is not None:
                    withheld = True
                    continue  # fired, and logged, but earnings are too close to act on it
                if instrument.id in held:
                    continue  # already in the name; one position per symbol
                candidates.append(
                    (
                        signal.score,
                        instrument,
                        bars,
                        stored_signal.id,
                        ScanSignal(
                            symbol=instrument.symbol,
                            strategy=key,
                            score=signal.score,
                            reason=signal.reason,
                            price=price,
                        ),
                    )
                )
            if withheld and blackout is not None:
                days = (blackout - today).days
                when = "today" if days == 0 else f"in {days}d"
                result.skipped.append(
                    f"{instrument.symbol}: signal held back — earnings {when} ({blackout}). "
                    "A gap jumps the stop, so the trade would not risk the 1R it claims"
                )
            if short_by:
                result.skipped.append(
                    f"{instrument.symbol}: only {len(bars)} bars — {', '.join(short_by)} "
                    f"(run '{self._sync_hint(source)}')"
                )
            if thin_trend:
                # Distinct from the message above: the engine has plenty of its
                # own bars, it is the *daily* history behind the trend filter
                # that is short — a different sync, and a different fix.
                result.skipped.append(
                    f"{instrument.symbol}: only {len(daily)} settled daily bars for the trend "
                    f"filter — {', '.join(thin_trend)} (run 'trd sync --full')"
                )

        capacity = config.max_positions - engine_held
        budget_left = True

        # The per-session entry budget. Applied *after* the strategies have run and
        # their signals been stored, deliberately: a signal blocked by the budget
        # is a real signal on good data, exactly like an earnings-blocked one, and
        # the passed-over signals are half the learning. An early return here would
        # make a spent budget look like a quiet tape.
        if config.max_entries_per_day > 0:
            spent = self._entries_on(config, account, now.date())
            remaining = max(0, config.max_entries_per_day - spent)
            # Reported only when the budget actually *binds* — when it turns away a
            # name the slots would otherwise have taken. Counted over distinct
            # symbols, since one symbol can raise a candidate per strategy and
            # only ever becomes one position.
            wanted = len({instrument.id for _, instrument, _, _, _ in candidates})
            if remaining < wanted:
                result.skipped.append(
                    f"entry budget spent: {spent} of {config.max_entries_per_day} taken "
                    f"today, {wanted} name(s) passed over"
                    if remaining == 0
                    else (
                        f"entry budget: {spent} of {config.max_entries_per_day} taken today, "
                        f"room for {remaining} of the {wanted} names that qualified"
                    )
                )
            capacity = min(capacity, remaining)
            budget_left = remaining > 0

        # The kill switch. Applied here, after the signals are stored, for the
        # budget's reason: a halted engine's signals are still real signals, and
        # a halt that also blanked the signal log would hide what it was refusing.
        if guard is not None and guard.halted:
            wanted = len({instrument.id for _, instrument, _, _, _ in candidates})
            result.skipped.append(
                f"HALTED — no buy intents ({wanted} name(s) passed over): {guard.halt_reason}"
            )
            capacity = 0

        candidates.sort(key=lambda c: (-c[0], c[1].symbol))
        # Rotation (SB-1941): a FULL book may sell its coldest holding for the
        # top-ranked candidate, once a session. Paper swing engines in write mode
        # only — a dry run books no fills, a live engine does not rotate until the
        # sell intent exists (SB-1949), and a day engine's holdings are all from
        # this session. Exactly full: an over-full book (max lowered after the
        # fact) must shrink, not swap. Not when the budget is what binds: a spent
        # budget is not a full book. Not while halted.
        if (
            paper
            and rotation_active(config.exit_params, config.is_live)
            and engine_held == config.max_positions
            and budget_left
            and not (guard is not None and guard.halted)
        ):
            top = self._rotate(config, account, quotes, today, now, candidates, just_closed, result)
            if top is not None:
                # The freed slot is the candidate's that justified the sale, never
                # a weaker one that happens to enter first.
                candidates = [top]
                capacity = 1

        result.capacity = max(0, capacity)
        if capacity <= 0 or not paper:
            return

        # The hard caps, counted from what today has already bought and what the
        # book already holds. Live only — paper has nothing at a broker to cap.
        tally = None
        if guard is not None:
            tally = CapTally(guard, self.intents.buy_notional_on(account.id, today), engine_held)

        # Settled cash, when the engine trades a cash account. Built here, after
        # the exits have written their sells, so this pass's proceeds land in the
        # ledger as unsettled — which is the whole point: a slot an exit just freed
        # is not cash a broker will let the refill spend until T+1. Like the
        # budget, it gates the fill and not the signal, so a cash-blocked signal
        # stays recorded and unacted.
        cash = self._ledger(config, account, today) if config.capital is not None else None

        taken: set[int] = set()
        for _score, instrument, bars, signal_id, scan_signal in candidates:
            if capacity <= 0:
                break
            if instrument.id in taken or instrument.id in held:
                continue
            if instrument.id in just_closed:
                # The signal is still recorded, unacted — an exit and an entry
                # disagreeing about one bar is exactly the sort of thing the
                # signal log exists to surface.
                result.skipped.append(
                    f"{instrument.symbol}: an exit closed it on this bar — "
                    "not buying back the same name at the same price"
                )
                continue
            if config.is_live:
                row = self._write_buy_intent(
                    config,
                    account,
                    instrument,
                    bars,
                    signal_id,
                    scan_signal,
                    now,
                    result,
                    cash,
                    tally,
                )
                if row is None:
                    continue
                cost = row.intent.notional
                result.intents.append(row)
            else:
                fill = self._open_position(
                    config, account, instrument, bars, signal_id, scan_signal, now, result, cash
                )
                if fill is None:
                    continue
                cost = fill.quantity * fill.price
                result.opened.append(fill)
            if cash is not None:
                cash = cash.spend(cost)
            taken.add(instrument.id)
            capacity -= 1
        result.capacity = max(0, capacity)

    def _open_position(
        self,
        config: EngineConfig,
        account: Account,
        instrument: Instrument,
        bars: list[Bar],
        signal_id: int | None,
        scan_signal: ScanSignal,
        now: datetime,
        result: ScanResult,
        cash: CashLedger | None = None,
    ) -> ScanFill | None:
        price = bars[-1].close
        plan = self._affordable_plan(config, instrument, bars, result, cash, scan_signal)
        if plan is None:
            return None

        self.txns.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.BUY,
            quantity=plan.quantity,
            price=price,
            fees=Decimal(0),
            executed_at=now,
            note=f"engine {scan_signal.strategy} entry",
        )
        self.positions.open(
            account_id=account.id,
            instrument_id=instrument.id,
            signal_id=signal_id,
            strategy=scan_signal.strategy,
            opened_at=now,
            entry_price=price,
            quantity=plan.quantity,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            atr_at_entry=plan.atr,
            last_bar_date=self.bars(config).session(bars[-1]),
        )
        self._mark_acted(signal_id, instrument, scan_signal, result)
        return ScanFill(
            symbol=instrument.symbol,
            strategy=scan_signal.strategy,
            quantity=plan.quantity,
            price=price,
            reason=scan_signal.reason,
            # An entry notification that states the stop is the one a reader can
            # act on: it says what this trade risks before it risks it.
            entry_price=price,
            opened_at=now,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            risk_per_share=price - plan.stop_price,
            planned_1r=(price - plan.stop_price) * plan.quantity,
            setup=scan_signal.reason,
        )

    @staticmethod
    def _affordable_plan(
        config: EngineConfig,
        instrument: Instrument,
        bars: list[Bar],
        result: ScanResult,
        cash: CashLedger | None,
        scan_signal: ScanSignal,
    ) -> EntryPlan | None:
        """The sized entry, or None (with the reason in `skipped`) when it cannot
        be sized or settled cash cannot pay for it. Shared by the paper fill and
        the live intent, so both refuse exactly the same entries."""
        plan, skip = plan_entry(bars, config.position_size, config.exit_params, config.sizing_mode)
        if plan is None:
            if skip is not None:
                result.skipped.append(f"{instrument.symbol}: {skip}")
            return None
        # Checked against the sized plan, not position_size: under risk sizing the
        # committed capital floats, so only the plan knows what this entry costs.
        # Fees are zero on every fill the engine records today.
        cost = plan.quantity * bars[-1].close
        if cash is not None and cost > cash.buying_power:
            result.skipped.append(cash.shortfall(instrument.symbol, cost))
            result.cash_refused.append(
                cash.refusal(
                    instrument.symbol, scan_signal.strategy, scan_signal.score, cost, result.at
                )
            )
            return None
        return plan

    def _mark_acted(
        self,
        signal_id: int | None,
        instrument: Instrument,
        scan_signal: ScanSignal,
        result: ScanResult,
    ) -> None:
        if signal_id is not None:
            # The score this pass ranked and took it on, which can differ from
            # the bar's first firing that created the row (SB-1941).
            self.signals.mark_acted(signal_id, scan_signal.score)
        for stored in result.signals:
            if stored.symbol == instrument.symbol and stored.strategy == scan_signal.strategy:
                stored.acted = True

    def _write_buy_intent(
        self,
        config: EngineConfig,
        account: Account,
        instrument: Instrument,
        bars: list[Bar],
        signal_id: int | None,
        scan_signal: ScanSignal,
        now: datetime,
        result: ScanResult,
        cash: CashLedger | None,
        tally: CapTally | None = None,
    ) -> OrderIntentRow | None:
        """A live entry: the order the engine wants, and no position.

        The plan travels with it. The position is opened when the fill arrives, at
        the price actually paid, with the stop re-derived from `atr_at_entry` by
        `stop_distance` — so live R is measured from the real entry, not from the
        price this scan saw.

        Checked against the hard caps after sizing, because only the sized plan
        knows what the order costs. A refused intent is never written; the signal
        stays recorded and unacted, like any other entry the engine passed over.
        """
        plan = self._affordable_plan(config, instrument, bars, result, cash, scan_signal)
        if plan is None:
            return None
        if tally is not None:
            notional = plan.quantity * bars[-1].close
            refused = tally.refuse(instrument.symbol, notional)
            if refused is not None:
                result.skipped.append(refused)
                return None
            tally.take(notional)
        intent = self.intents.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.BUY,
            quantity=plan.quantity,
            ref_price=bars[-1].close,
            reason=scan_signal.reason,
            strategy=scan_signal.strategy,
            created_at=now,
            signal_id=signal_id,
            stop_price=plan.stop_price,
            target_price=plan.target_price,
            atr_at_entry=plan.atr,
        )
        self._mark_acted(signal_id, instrument, scan_signal, result)
        return OrderIntentRow(intent=intent, instrument=instrument)

    def _entries_on(self, config: EngineConfig, account: Account, session: date) -> int:
        """Entries taken in one session, for the per-session budget.

        Paper counts positions opened. Live counts buy intents — open or filled —
        because every live position comes from one, and a position whose fill has
        not arrived yet has still spent its place in the budget.
        """
        if config.is_live:
            return self.intents.count_buys_on(account.id, session)
        return self.positions.count_opened_on(account.id, session)

    def trim(
        self,
        symbol: str,
        pct: Decimal | None = None,
        quantity: Decimal | None = None,
        price: Decimal | None = None,
        at: datetime | None = None,
    ) -> ScanFill:
        """Sell part of an open engine position and leave the rest running.

        The manual counterpart to an exit rule: life happens and you want some
        cash out, without abandoning the trade or corrupting the book. `trd sell`
        cannot do this — it would leave `engine_position` claiming the original
        size, and the engine would later sell all of it (SB-550).

        The stop, target and trail are deliberately untouched. Taking money off
        the table is not a reason to change the plan for what is left.
        """
        if self.config().is_live:
            raise TrdError(
                "trim is paper-only. A live engine's position is sold by the broker, and a "
                "manual sell recorded here would not match what the account actually did. "
                f"To close it by hand, use 'trd engine close {symbol.upper()}'."
            )
        account = self.account()
        instrument = self.instruments.get_by_symbol(symbol.upper())
        if instrument is None:
            raise TrdError(f"Unknown symbol {symbol.upper()}.")
        pairs = [(p, i) for p, i in self.positions.list_open(account.id) if i.id == instrument.id]
        if not pairs:
            raise TrdError(
                f"The engine holds no open position in {instrument.symbol} on "
                f"'{account.name}'. 'trd engine positions' shows what it does hold."
            )
        position, _ = pairs[0]

        if (pct is None) == (quantity is None):
            raise TrdError("Give exactly one of --pct or --quantity.")
        if pct is not None:
            if not (0 < pct < 100):
                raise TrdError(
                    "--pct must be between 0 and 100 exclusive. To close, use "
                    f"'trd engine close {instrument.symbol}'."
                )
            sell = (position.remaining_quantity * pct / 100).quantize(
                Decimal("0.000001"), rounding=ROUND_DOWN
            )
        else:
            assert quantity is not None
            sell = quantity
        if sell <= 0:
            raise TrdError("That rounds to nothing — nothing to sell.")
        if sell >= position.remaining_quantity:
            raise TrdError(
                f"Only {position.remaining_quantity.normalize():f} left. Trimming all of it "
                "would close the position — close it with "
                f"'trd engine close {instrument.symbol}' (recorded as closed by hand), or "
                "let an exit rule do it, so the trade records why it ended."
            )

        if price is None:
            quote = self._quotes([instrument.symbol]).get(instrument.symbol)
            if quote is None:
                raise TrdError(f"No quote for {instrument.symbol} — pass --price.")
            price = quote.price

        now = at or datetime.now()
        self.txns.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.SELL,
            quantity=sell,
            price=price,
            fees=Decimal(0),
            executed_at=now,
            note=f"engine {position.strategy} trim",
        )
        self.positions.trim(position.id, sell, price)
        return ScanFill(
            symbol=instrument.symbol,
            strategy=position.strategy,
            quantity=sell,
            price=price,
            reason=(
                f"trimmed {sell.normalize():f} of "
                f"{position.remaining_quantity.normalize():f} at {price} — "
                f"{(position.remaining_quantity - sell).normalize():f} still running on the "
                "same stop and target"
            ),
            rule="trim",
            pnl=(price - position.entry_price) * sell,
        )

    def close(
        self,
        symbol: str,
        reason: str | None = None,
        at: datetime | None = None,
        limit: Decimal | None = None,
    ) -> ManualClose:
        """Exit ONE open engine position by hand (SB-1741), all of what is left.

        The owner's decision, not the strategy's: recorded with the rule
        MANUAL_EXIT_RULE, which the per-strategy scorecards leave out.

        Paper sells at the quote now. Live writes a SELL intent exactly as a
        scan's exit would — no txn, the position untouched until the broker's
        fill is ingested — and hands it over even while the engine is halted,
        because a person's own exit is what a halt is for.

        A PENDING exit the engine already decided for the whole position is
        ADOPTED, not replaced: relabelled manual in place, same id and ref_id.
        The outbox read is read-only and the runner acks minutes after placing,
        so a pending intent may already be an order at the broker — a second
        intent would be a second order for the same shares. One already with the
        broker (submitted or awaiting approval), or a pending one for only part
        of the position, refuses the close.

        Every refusal and the price come before any write, so a refused close
        changes nothing. The only lapsed intents it sweeps are this name's: the
        rest are the scan's, whose sweep is what alerts on an expired exit.
        """
        config = self.config()
        account = self.account()
        now = at or datetime.now()
        why = reason or DEFAULT_MANUAL_REASON
        instrument = self.instruments.get_by_symbol(symbol.upper())
        if instrument is None:
            raise TrdError(f"Unknown symbol {symbol.upper()}.")
        pairs = [(p, i) for p, i in self.positions.list_open(account.id) if i.id == instrument.id]
        if not pairs:
            raise TrdError(
                f"The engine holds no open position in {instrument.symbol} on "
                f"'{account.name}'. 'trd engine positions' shows what it does hold."
            )
        position, _ = pairs[0]
        sold = position.remaining_quantity

        if not config.is_live:
            if limit is not None:
                raise TrdError("--limit is for a live engine: a paper close fills at the quote.")
            quote = self._quotes([instrument.symbol]).get(instrument.symbol)
            if quote is None:
                raise TrdError(
                    f"No quote for {instrument.symbol} — a paper close fills at the live "
                    "price, so it needs one. Try again in a moment."
                )
            fill = self._exit_fill(
                position, instrument, sold, quote.price, why, MANUAL_EXIT_RULE, now
            )
            self._book_paper_exit(
                account, position, instrument, sold, quote.price, now, why, MANUAL_EXIT_RULE
            )
            return ManualClose(symbol=instrument.symbol, mode=config.mode, fill=fill)

        # Outside the session (SB-1964) the broker executes only whole-share limit
        # orders, and those only until the after-hours session ends: a whole number
        # of shares goes out now as one, anything else is queued for the next open.
        # The shape (and --limit) is checked here, before anything else can refuse;
        # it is priced below, once the quote is in.
        order_timing(now, Side.SELL, sold, Decimal(1), limit=limit)

        # An approval or a placement that lapsed at an earlier close must not be
        # mistaken for an exit still at the broker. Set aside here, expired below
        # once nothing can refuse.
        cutoff = intent_expiry_cutoff(now)
        open_here = [
            i for i, inst in self.intents.list_open(account.id) if inst.id == instrument.id
        ]
        lapsed = {i.id for i in open_here if i.lapsed_at(now)}
        current = [i for i in open_here if i.id not in lapsed]
        buying = next((i for i in current if i.side == Side.BUY), None)
        if buying is not None:
            raise TrdError(
                f"A buy of {instrument.symbol} is still open: intent #{buying.id}, status "
                f"{buying.status.value}. Close after it resolves ('trd engine intents')."
            )
        sells = [i for i in current if i.side == Side.SELL]
        manual = next((i for i in sells if is_manual_exit(i.rule)), None)
        if manual is not None:
            raise TrdError(
                f"{instrument.symbol} is already being closed by hand: intent #{manual.id}, "
                f"status {manual.status.value}. Approve it in your broker app when asked."
            )
        placed = next((i for i in sells if i.status != IntentStatus.PENDING), None)
        if placed is not None:
            raise TrdError(
                f"An exit for {instrument.symbol} is already with the broker: intent "
                f"#{placed.id} ({placed.rule}), status {placed.status.value}. Approve or "
                "decline it in your broker app; if the broker already dropped it, "
                "ingest fills first ('trd engine fills')."
            )
        pending = next(iter(sells), None)
        if pending is not None and pending.quantity != sold:
            raise TrdError(
                f"An exit selling part of {instrument.symbol} is waiting to be placed: intent "
                f"#{pending.id} ({pending.rule}), {pending.quantity.normalize():f} of "
                f"{sold.normalize():f} sh. It may already be an order at the broker, so it "
                "is neither replaced nor doubled — let it fill, then close the rest."
            )

        price: Decimal | None = None
        if pending is None:
            # The network only once nothing can refuse on what trd already knows.
            quote = self._quotes([instrument.symbol]).get(instrument.symbol)
            price = quote.price if quote is not None else self.prices.latest_close(instrument.id)
            if price is None:
                raise TrdError(f"No quote and no stored close for {instrument.symbol}.")
        timing = (
            order_timing(now, Side.SELL, sold, price, limit=limit)
            if price is not None and not in_session(now)
            else None
        )
        warning = self._good_faith_warning(config, account, position, instrument, now.date())
        guard = self.guards.guard(config)

        # Writes, now that nothing can refuse.
        expired = (
            self.intents.expire_before(account.id, cutoff, now, instrument_id=instrument.id)
            if lapsed
            else []
        )
        if pending is not None:
            # The engine's exit becomes the owner's: same order, same ref_id.
            row = OrderIntentRow(
                intent=self.intents.relabel(pending.id, MANUAL_EXIT_RULE, why),
                instrument=instrument,
            )
        else:
            assert price is not None
            row = self._queue_exit(
                account, position, instrument, sold, price, why, MANUAL_EXIT_RULE, now, timing
            )
        return ManualClose(
            symbol=instrument.symbol,
            mode=config.mode,
            intent=row,
            adopted=pending.id if pending is not None else None,
            adopted_rule=pending.rule if pending is not None else None,
            expired=[i.id for i, _ in expired],
            halted=guard is not None and guard.halted,
            warning=warning,
        )

    # ----------------------------------------------------------------- views

    def signal_rows(self, limit: int = 25, strategy: str | None = None) -> list[SignalRow]:
        return [
            SignalRow(signal=signal, instrument=instrument)
            for signal, instrument in self.signals.list_recent(limit, strategy)
        ]

    def intent_rows(self, status: str | None = None) -> list[OrderIntentRow]:
        """The engine account's order intents, newest first. Empty on a paper
        engine, which fills its own decisions and never writes one."""
        wanted: IntentStatus | None = None
        if status is not None:
            try:
                wanted = IntentStatus(status)
            except ValueError:
                known = ", ".join(s.value for s in IntentStatus)
                raise TrdError(f"Unknown intent status {status!r}. One of: {known}.") from None
        return [
            OrderIntentRow(intent=intent, instrument=instrument)
            for intent, instrument in self.intents.list_for(self.account().id, wanted)
        ]

    def position_rows(
        self, open_only: bool = True, quotes: dict[str, Quote] | None = None
    ) -> list[PositionRow]:
        account = self.account()
        pairs = (
            self.positions.list_open(account.id)
            if open_only
            else self.positions.list_all(account.id)
        )
        if quotes is None:
            quotes = self._quotes(sorted({i.symbol for _, i in pairs}))
        trail = trail_fields(self.config().exit_params)
        rows: list[PositionRow] = []
        for position, instrument in pairs:
            quote = quotes.get(instrument.symbol)
            price = quote.price if quote is not None else self.prices.latest_close(instrument.id)
            rows.append(PositionRow(position=position, instrument=instrument, price=price, **trail))
        return rows

    def status(self, db_path: str = "") -> EngineStatus:
        """One object answering "what is this engine, and is it healthy?".

        No network call on purpose: this is the command you reach for when
        something looks wrong, and it must still answer when the provider is the
        thing that is wrong. Positions are marked at their last stored close, so
        the P&L is as fresh as the last sync rather than live.
        """
        config = self.config()
        account = self.account()
        universe = self.universe()
        open_pairs = self.positions.list_open(account.id)
        closed_pairs = self.positions.list_closed(account.id)

        committed = sum((p.cost for p, _ in open_pairs), Decimal(0))
        unrealized = Decimal(0)
        risk = Decimal(0)
        stale = False
        # The newest session anywhere in the database. A position marked against
        # an older bar than that is being priced on yesterday, and saying so is
        # the whole point of the flag — `stale` used to mean only "no close at
        # all", so AMD on 2026-08-05 reported +17.28 off a 08-04 bar while it was
        # actually -54.38, and the flag said the marks were fine right up until
        # the trade closed at -63.43. No trading calendar needed: if 43 other
        # instruments have today's bar and this one does not, this one is behind.
        newest_session = self.prices.coverage()[2]
        mark_dates: list[date] = []
        for position, instrument in open_pairs:
            dated = self.prices.latest_close_dated(instrument.id)
            if dated is None:
                stale = True
                continue
            mark_date, close = dated
            mark_dates.append(mark_date)
            if newest_session is not None and mark_date < newest_session:
                stale = True
            unrealized += position.pnl_at(close) or Decimal(0)
            # Same object the positions table renders, so the total and the
            # per-position column can never disagree about what a stop is worth.
            row = PositionRow(
                position=position,
                instrument=instrument,
                price=close,
                **trail_fields(config.exit_params),
            )
            risk += row.risk_at_stop or Decimal(0)

        # Booked cash from closed trades *and* from partial exits on positions
        # still running: a trim takes real money off the table, and it is in
        # neither `unrealized` (which prices only what is left) nor the closed set.
        realized = sum(
            (p.booked_pnl for p, _ in [*closed_pairs, *open_pairs]),
            Decimal(0),
        )

        source = self.bars(config)
        if source.is_intraday:
            total, first_ts, last_ts = self.prices.intraday_coverage(source.timeframe)
            first = first_ts.date() if first_ts else None
            last_bar = last_ts.date() if last_ts else None
        else:
            total, first, last_bar = self.prices.coverage()
        counts = source.bar_counts()
        enabled = [STRATEGIES[k] for k in config.strategies if k in STRATEGIES]
        warmup = max((s.warmup_bars(source.timeframe) for s in enabled), default=0)
        short = sorted(
            (i.symbol, counts.get(i.id, 0)) for i in universe if counts.get(i.id, 0) < warmup
        )
        # Per rule, the way `_run_entries` gates: a name short of the 200-day
        # rules is still evaluated by every rule it clears.
        daily_counts = self.prices.bar_counts() if source.is_intraday else counts
        by_symbol = {i.symbol: i for i in universe}
        detail: list[ShortName] = []
        for symbol, n in short:
            iid = by_symbol[symbol].id
            active: list[str] = []
            need: dict[str, int] = {}
            thin: dict[str, int] = {}
            for key in config.strategies:
                strategy = STRATEGIES.get(key)
                if strategy is None:
                    continue
                if n < (bars_needed := strategy.warmup_bars(source.timeframe)):
                    need[key] = bars_needed
                elif daily_counts.get(iid, 0) < (
                    daily_needed := strategy.warmup_daily(source.timeframe)
                ):
                    thin[key] = daily_needed
                else:
                    active.append(key)
            detail.append(
                ShortName(symbol=symbol, bars=n, active=active, short=need, thin_trend=thin)
            )

        last_fired = self.signals.last_fired()
        silent = [
            (key, quiet)
            for key in config.strategies
            if (quiet := self.runs.sessions_since(last_fired.get(key))) >= SILENT_STRATEGY_SESSIONS
        ]

        recent = self.runs.list_recent(1)
        midnight = datetime.combine(date.today(), datetime.min.time())
        cash = self._ledger(config, account, date.today()) if config.capital is not None else None
        nxt = cash.next_settle if cash is not None else None
        in_flight_rows = self.intents.list_open(account.id)
        in_flight = [intent for intent, _ in in_flight_rows]
        guard = self.guards.guard(config)
        # Engine slots only: a human slot (SB-1742) is never the engine's.
        free_slots = max(
            0,
            config.max_positions
            - sum(1 for p, _ in open_pairs if not is_human(p.strategy))
            - sum(1 for i in in_flight if i.side == Side.BUY and not is_human(i.strategy)),
        )
        return EngineStatus(
            build=build_version(),
            duckdb_version=duckdb.__version__,
            duckdb_written_by=duckdb_written_by(Path(db_path)) if db_path else None,
            db_path=db_path,
            account=account.name,
            watchlist=config.watchlist,
            universe=[i.symbol for i in universe],
            strategies=list(config.strategies),
            position_size=config.position_size,
            max_positions=config.max_positions,
            earnings_blackout_days=config.earnings_blackout_days,
            flat_at_minute=int(config.exit_params.get("flat_at_minute", 0)),
            timeframe=config.timeframe,
            max_entries_per_day=config.max_entries_per_day,
            entries_today=self._entries_on(config, account, date.today()),
            regime_sma=int(config.exit_params.get("regime_sma", 0)),
            regime_vix_max=float(config.exit_params.get("regime_vix_max", 0)),
            rotate_min_score=rotation_settings(config.exit_params).min_score,
            rotated_today=next(
                (
                    f"{instrument.symbol}: {p.exit_reason}"
                    for p, instrument in closed_pairs
                    if is_rotate_exit(p.exit_rule)
                    and p.closed_at is not None
                    and p.closed_at.date() == date.today()
                ),
                None,
            ),
            capital=config.capital,
            cash_settled=cash.settled if cash is not None else None,
            cash_unsettled=cash.unsettled if cash is not None else None,
            cash_next_settle=nxt[0] if nxt is not None else None,
            cash_next_amount=nxt[1] if nxt is not None else None,
            cash_bridge=cash.bridge if cash is not None else None,
            cash_bridged=cash.bridged if cash is not None else None,
            cash_buying_power=cash.buying_power if cash is not None else None,
            cash_block=self._cash_block(config, cash, free_slots),
            cash_refused_today=self.cash_refusals.list_on(account.id, date.today()),
            mode=config.mode,
            open_intents=len(in_flight),
            open_buy_intents=sum(
                1 for i in in_flight if i.side == Side.BUY and not is_human(i.strategy)
            ),
            awaiting_approval=sum(
                1 for i in in_flight if i.status == IntentStatus.AWAITING_APPROVAL
            ),
            stuck_intents=stuck_intents(in_flight, datetime.now()),
            waiting_exits=waiting_exits(in_flight_rows),
            halted=guard.halted if guard is not None else False,
            halt_reason=guard.halt_reason if guard is not None else None,
            halted_at=guard.halted_at if guard is not None else None,
            halted_by=guard.halted_by if guard is not None else None,
            guard=guard,
            open_positions=sum(1 for p, _ in open_pairs if not is_human(p.strategy)),
            human_positions=sum(1 for p, _ in open_pairs if is_human(p.strategy)),
            closed_trades=len(closed_pairs),
            committed=committed,
            unrealized=unrealized,
            realized=realized,
            risk_at_stop=risk,
            marks_are_stale=stale,
            marked_at=min(mark_dates) if mark_dates else None,
            bars_total=total,
            bars_first=first,
            bars_last=last_bar,
            warmup_bars=warmup,
            short_history=short,
            short_detail=detail,
            silent_strategies=silent,
            last_scan=recent[0].started_at if recent else None,
            scans_today=self.runs.count_since(midnight),
            temperature=(
                recent[0].temperature if recent and recent[0].started_at >= midnight else None
            ),
        )

    def run_rows(self, limit: int = 25, today: bool = False) -> list[EngineRun]:
        """Scan history, newest first. The gaps are the point: a CronJob that
        stopped, or a scan that never fired, is invisible in every other view."""
        if today:
            midnight = datetime.combine(date.today(), datetime.min.time())
            return self.runs.list_since(midnight)
        return self.runs.list_recent(limit)

    def explain(self, symbol: str) -> TradeExplanation:
        """Why this trade was taken, what its vocabulary means, and where it exits.

        The signal reason is recorded at entry and never recomputed — reading it
        back later must show what the rule actually saw at the time, not what the
        same rule would say about today's bars.
        """
        config = self.config()
        account = self.account()
        wanted = symbol.upper()
        pair = next(
            ((p, i) for p, i in self.positions.list_open(account.id) if i.symbol.upper() == wanted),
            None,
        )
        if pair is None:
            raise TrdError(
                f"No open engine position in {wanted}. 'trd engine positions' lists what is held."
            )
        position, instrument = pair

        signal = self.signals.by_id(position.signal_id) if position.signal_id else None
        strategy = STRATEGIES.get(position.strategy)
        price = self.prices.latest_close(instrument.id)

        keys = STRATEGY_TERMS.get(position.strategy, []) + UNIVERSAL_TERMS
        glossary = []
        for key in keys:
            entry = GLOSSARY.get(key)
            if entry is not None:
                glossary.append((entry.key, entry.term, entry.definition))

        return TradeExplanation(
            symbol=instrument.symbol,
            strategy=position.strategy,
            strategy_name=strategy.name if strategy else position.strategy,
            strategy_description=strategy.description if strategy else "",
            opened_at=position.opened_at,
            reason=signal.reason
            if signal
            else "(the signal behind this trade is no longer stored)",
            score=signal.score if signal else None,
            entry_price=position.entry_price,
            quantity=position.quantity,
            price=price,
            r_multiple=position.r_multiple_at(price),
            bars_held=position.bars_held,
            risk_per_share=position.risk_per_share,
            glossary=glossary,
            exits=self._exit_outlook(position, config.exit_params, price, config.timeframe),
        )

    @staticmethod
    def _exit_outlook(
        position: EnginePosition,
        params: dict[str, float],
        price: Decimal | None,
        timeframe: str,
    ) -> list[ExitOutlook]:
        """Where each exit rule currently stands for one trade."""
        trail_mult = Decimal(str(params.get("trail_atr_mult", 3.0)))
        trail = position.trail_high - position.atr_at_entry * trail_mult
        trail_live = trail > position.stop_price
        # Resolved to this engine's bars, so the countdown a trader reads matches
        # the one the rule actually applies.
        grace_sessions = params.get("indicator_grace_sessions", 3)
        max_session_count = params.get("max_sessions", 10)
        grace = sessions_to_bars(timeframe, grace_sessions)
        max_bars = sessions_to_bars(timeframe, max_session_count)
        unit = "bar" if timeframe != DAILY else "session"
        engages_at = position.entry_price + position.atr_at_entry

        out = [
            ExitOutlook(
                rule="stop",
                name="Stop Loss",
                level=position.stop_price,
                in_force=not trail_live,
                detail=(
                    f"fixed at entry minus 2 x ATR and never moved — "
                    f"one R is {position.risk_per_share:.2f}/share"
                ),
            ),
            ExitOutlook(
                rule="trail",
                name="Trailing Stop",
                level=trail,
                in_force=trail_live,
                detail=(
                    f"rides {trail_mult:g} x ATR under the {position.trail_high:.2f} "
                    "high and never falls back"
                    if trail_live
                    else f"below the initial stop, so it takes over once price touches "
                    f"{engages_at:.2f}"
                ),
            ),
            ExitOutlook(
                rule="target",
                name="Profit Target",
                level=position.target_price,
                detail=f"entry plus {params.get('target_r', 2.0):.0f} x the initial risk",
            ),
            ExitOutlook(
                rule="indicator",
                name="Indicator Exit",
                detail=(
                    f"armed — sells if price loses the 20-session average, MACD "
                    f"turns negative, or RSI tops {params.get('rsi_exit', 80.0):.0f} "
                    "and rolls over"
                    if position.bars_held >= grace
                    else f"not armed yet: held {position.bars_held} of the {grace} "
                    f"{unit}s ({grace_sessions:g} sessions) a new entry gets to breathe"
                ),
            ),
            ExitOutlook(
                rule="time",
                name="Time Exit",
                detail=(
                    f"gives up after {max_session_count:g} sessions ({max_bars} "
                    f"{unit}s); {max(0, max_bars - position.bars_held)} left"
                ),
            ),
        ]
        if int(params.get("flat_at_minute", 0)) > 0:
            flat = int(params["flat_at_minute"])
            out.append(
                ExitOutlook(
                    rule="session_close",
                    name="Session Close",
                    detail=f"day mode: flat at {flat // 100:02d}:{flat % 100:02d} regardless",
                )
            )
        return out

    def report(self) -> list[StrategyStat]:
        """Per-strategy scorecard over closed trades. The reason the dry run exists."""
        account = self.account()
        closed = [position for position, _ in self.positions.list_closed(account.id)]
        open_counts: dict[str, int] = {}
        for position, _ in self.positions.list_open(account.id):
            open_counts[position.strategy] = open_counts.get(position.strategy, 0) + 1
        return strategy_stats(closed, open_counts)

    def manual_close_count(self) -> int:
        """Closed trades the scorecard leaves out because a person closed them
        (`trd engine close`) — so an empty scorecard is not read as no trades."""
        account = self.account()
        return sum(
            1 for p, _ in self.positions.list_closed(account.id) if is_manual_exit(p.exit_rule)
        )


def scan_events(result: ScanResult) -> list[dict]:
    """One flat dict per thing that happened, ordered closes -> rotate -> opens ->
    intents -> signals -> summary. Emitted as NDJSON for log shipping, so each event is
    independently queryable instead of buried in a rendered table.

    Money is floats here on purpose: this is telemetry headed for a dashboard, not
    the ledger. Every stored value stays Decimal.
    """

    def num(value: Decimal | None) -> float | None:
        return float(value) if value is not None else None

    stamp = result.at.isoformat()
    events: list[dict] = []
    for fill in result.closed:
        events.append(
            {
                "ev": "close",
                "ts": stamp,
                "symbol": fill.symbol,
                "strategy": fill.strategy,
                "rule": fill.rule,
                "quantity": num(fill.quantity),
                "price": num(fill.price),
                "pnl": num(fill.pnl),
                "r_multiple": num(fill.r_multiple),
                "reason": fill.reason,
            }
        )
    if result.rotation is not None:
        events.append(
            {
                "ev": "rotate",
                "ts": stamp,
                "sold": result.rotation.sold,
                "sold_r": num(result.rotation.sold_r),
                "bought_for": result.rotation.bought_for,
                "score": result.rotation.score,
                "entry_score": result.rotation.entry_score,
            }
        )
    for fill in result.opened:
        events.append(
            {
                "ev": "open",
                "ts": stamp,
                "symbol": fill.symbol,
                "strategy": fill.strategy,
                "quantity": num(fill.quantity),
                "price": num(fill.price),
                "reason": fill.reason,
            }
        )
    for row in result.intents:
        events.append(
            {
                "ev": "intent",
                "ts": stamp,
                "symbol": row.instrument.symbol,
                "side": row.intent.side.value,
                "strategy": row.intent.strategy,
                "rule": row.intent.rule,
                "quantity": num(row.intent.quantity),
                "ref_price": num(row.intent.ref_price),
                "notional": num(row.intent.notional),
                "ref_id": row.intent.ref_id,
                "reason": row.intent.reason,
            }
        )
    for signal in result.signals:
        events.append(
            {
                "ev": "signal",
                "ts": stamp,
                "symbol": signal.symbol,
                "strategy": signal.strategy,
                "score": signal.score,
                "price": num(signal.price),
                "acted": signal.acted,
                "reason": signal.reason,
            }
        )
    events.append(
        {
            "ev": "scan",
            "ts": stamp,
            # Which code produced this. Groupable in Loki, so a stale rollout shows
            # up as a version that stopped changing instead of as absent behaviour.
            "version": build_version(),
            "run_id": result.run_id,
            "paper": result.paper,
            "mode": result.mode.value,
            "scanned": result.scanned,
            "signals": len(result.signals),
            "opened": len(result.opened),
            "closed": len(result.closed),
            "intents": len(result.intents),
            "open_positions": result.open_positions,
            "capacity": result.capacity,
            "skipped": len(result.skipped),
            "temperature": result.temperature.label.value if result.temperature else None,
            "spy_pct": num(result.temperature.spy_pct) if result.temperature else None,
            "breadth_pct": num(result.temperature.breadth_pct) if result.temperature else None,
        }
    )
    return events


def _mean(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return sum(present, Decimal(0)) / Decimal(len(present))

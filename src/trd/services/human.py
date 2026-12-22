"""Human slots on a live engine (SB-1742): the owner picks the entry, the engine
manages the exit.

A human slot is an ordinary `engine_position` with strategy `human`. The owner
asks for a buy (`trd engine human buy SYM`); trd sizes it to one human slot,
plans the stop and target from ATR exactly as a scan's entry would — or, with
percent exits set on the sleeve (SB-2189), a fixed percent below and above the
price, for quick in-and-out bounce trades — and writes a
buy intent the live runner places like any other — the phone approval is still
the gate. From the fill on, the position is the engine's to exit: stop, trail,
target, indicator and time, the same rules as every engine position. "Let it
run" (`trd engine human run SYM`) skips the target and the time exit, so a winner
leaves on the trail.

One capital, two sleeves. The human sleeve's capital is part of the engine
config's total; the engine sleeve is the rest, so adding human slots raises the
total and leaves the engine's buying power untouched. Each sleeve has its own
T+1 ledger and bridge (`EngineService.human_cash`), its own loss stop, and its
own slot count. The engine's guard is the engine's: its halt and caps never
withhold a human order, and a human loss never halts the engine.

Live only. Every live fill is the fill of an intent, which is what lets the
human sleeve's cash be replayed exactly from its intents without marking txns.
"""

from datetime import datetime
from decimal import Decimal

import duckdb
from pydantic import BaseModel, computed_field

from trd.data.market_calendar import SESSION_OPEN, is_session_day
from trd.engine.bars import DAILY
from trd.engine.settlement import CashLedger, ledger
from trd.errors import NotTradableError, TrdError
from trd.models import (
    HUMAN_MAX_LOSS_FRACTION,
    HUMAN_STRATEGY,
    EngineHuman,
    IntentStatus,
    OrderIntentRow,
    PositionRow,
    Side,
    SizingMode,
    is_human,
)
from trd.providers.base import MarketDataProvider
from trd.services.engine import ATR_PERIOD, EngineService, percent_levels, plan_entry
from trd.services.off_hours import Window, order_timing
from trd.services.sync import SyncService

# Daily bars a human buy needs before it can size a stop: ATR(14) wants 15.
MIN_BARS = ATR_PERIOD + 1
# A young listing (SB-1919) has fewer: its stop is sized from ATR over the
# sessions it has, never fewer than this many. Below it one wild opening bar
# would be most of the average and the stop would be a guess.
YOUNG_MIN_ATR_SESSIONS = 5
# Percent exits (SB-2189): bounds that catch a typo (30 for 3.0), not a policy.
MAX_STOP_PCT = Decimal(50)
MAX_TARGET_PCT = Decimal(100)
# What a name with too little history gets pulled, in years — the same depth
# 'trd engine add' pulls, so the exit rules have their lookbacks.
BACKFILL_YEARS = 2

LIVE_ONLY = (
    "Human slots are for the live engine: every live fill is a broker fill on an order "
    "intent, which is how the human sleeve's cash is kept apart from the engine's. A "
    "paper engine has none."
)


class HumanScorecard(BaseModel):
    """Closed human trades (SB-2189): is "lots of small wins" adding up?

    Dollars, not R: a percent-exit trade and an ATR-plan trade have different R,
    and the question is what reached the account. A trade that booked exactly
    zero is a scratch, neither win nor loss."""

    trades: int = 0
    wins: int = 0
    losses: int = 0
    won: Decimal = Decimal(0)
    lost: Decimal = Decimal(0)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def win_rate(self) -> Decimal | None:
        decided = self.wins + self.losses
        return (Decimal(self.wins) / decided * 100).quantize(Decimal("0.1")) if decided else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def avg_win(self) -> Decimal | None:
        return (self.won / self.wins).quantize(Decimal("0.01")) if self.wins else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def avg_loss(self) -> Decimal | None:
        return (self.lost / self.losses).quantize(Decimal("0.01")) if self.losses else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def net(self) -> Decimal:
        return self.won + self.lost


class HumanView(BaseModel):
    """`trd engine human` — the sleeve, its cash and its positions."""

    account: str
    sleeve: EngineHuman | None = None
    capital_total: Decimal | None = None
    engine_capital: Decimal | None = None
    cash: CashLedger | None = None
    used: int = 0
    open_buys: int = 0
    positions: list[PositionRow] = []
    let_run: list[str] = []
    # Per-position hot-day targets (SB-2194), symbol -> percent; 0 = off for it.
    hot_targets: dict[str, Decimal] = {}
    realized: Decimal = Decimal(0)
    unrealized: Decimal = Decimal(0)
    scorecard: HumanScorecard = HumanScorecard()


class HumanBuy(BaseModel):
    """What one `trd engine human buy` wrote: a buy intent the runner places."""

    symbol: str
    intent: OrderIntentRow
    size: Decimal
    buying_power: Decimal
    backfilled: int = 0
    # Sessions the stop's ATR was taken over: 14, or fewer for a young listing.
    atr_sessions: int = ATR_PERIOD
    # session (market order now), after_hours (whole-share limit order now) or
    # queued (market order at the next open) — SB-1964.
    window: Window = Window.SESSION


class HumanTarget(BaseModel):
    """One human position's take-profit, moved by 'human target' (SB-2196)."""

    symbol: str
    entry_price: Decimal
    pct: Decimal
    old_target: Decimal
    target_price: Decimal
    # Let-run skips targets: the level is stored but not in force until it is off.
    let_run: bool


class HumanService:
    def __init__(self, conn: duckdb.DuckDBPyConnection, provider: MarketDataProvider) -> None:
        self.conn = conn
        self.provider = provider
        self.engine = EngineService(conn, provider)

    # ----------------------------------------------------------------- reads

    def view(self) -> HumanView:
        config = self.engine.config()
        account = self.engine.account()
        sleeve = self.engine.human_sleeve(config, account)
        if not config.is_live:
            raise TrdError(LIVE_ONLY)
        rows = [r for r in self.engine.position_rows() if is_human(r.position.strategy)]
        let_run = self.engine.let_run.ids()
        overrides = self.engine.hot_targets.all()
        realized, unrealized = self.engine.guards.book_pnl(account, human=True)
        return HumanView(
            account=account.name,
            sleeve=sleeve,
            capital_total=config.capital,
            engine_capital=(
                config.capital - sleeve.capital
                if config.capital is not None and sleeve is not None
                else config.capital
            ),
            cash=self.engine.human_cash(),
            used=len(rows),
            open_buys=self._open_buys(account.id),
            positions=rows,
            let_run=[r.instrument.symbol for r in rows if r.position.id in let_run],
            hot_targets={
                r.instrument.symbol: overrides[r.position.id]
                for r in rows
                if r.position.id in overrides
            },
            realized=realized,
            unrealized=unrealized,
            scorecard=self._scorecard(account.id),
        )

    def _scorecard(self, account_id: int) -> HumanScorecard:
        card = HumanScorecard()
        for position, _ in self.engine.positions.list_closed(account_id):
            if not is_human(position.strategy):
                continue
            pnl = position.booked_pnl
            card.trades += 1
            if pnl > 0:
                card.wins += 1
                card.won += pnl
            elif pnl < 0:
                card.losses += 1
                card.lost += pnl
        return card

    # ---------------------------------------------------------------- writes

    def set(
        self,
        at: datetime,
        slots: int | None = None,
        capital: Decimal | None = None,
        bridge: Decimal | None = None,
        no_bridge: bool = False,
        max_loss: Decimal | None = None,
        stop_pct: Decimal | None = None,
        target_pct: Decimal | None = None,
        atr_exits: bool = False,
        hot_target_pct: Decimal | None = None,
    ) -> HumanView:
        """Create or change the human sleeve. Only what is passed changes.

        A new human capital raises the TOTAL capital by the difference, so the
        engine sleeve (total - human) keeps exactly what it had.

        `stop_pct`/`target_pct` (SB-2189) give the NEXT human buys percent exits;
        `atr_exits` clears both, back to the engine's ATR plan. Open positions
        keep the levels they were opened with.

        `hot_target_pct` (SB-2193): on a hot day a human position's target in
        force is at least this many percent above its entry; 0 switches it off.
        Unlike the percent exits it reaches positions already open, since their
        stored target is never rewritten — it is read at the scan.
        """
        config = self.engine.config()
        account = self.engine.account()
        if not config.is_live:
            raise TrdError(LIVE_ONLY)
        if config.capital is None:
            raise TrdError("The live engine has no capital. Set one: 'trd engine cash --set'.")
        current = self.engine.humans.get(account.id)
        if current is None and (slots is None or capital is None):
            raise TrdError(
                "First time: give both --slots and --capital, e.g. "
                "'trd engine human set --slots 2 --capital C'."
            )
        if slots is not None and slots < 1:
            raise TrdError("--slots must be at least 1.")
        if capital is not None and capital <= 0:
            raise TrdError("--capital must be positive.")
        if bridge is not None and bridge < 0:
            raise TrdError("--bridge cannot be negative. Use --no-bridge to switch it off.")
        if max_loss is not None and max_loss <= 0:
            raise TrdError("--max-loss must be positive — set it as high as you mean it.")
        if atr_exits and (stop_pct is not None or target_pct is not None):
            raise TrdError("--atr-exits clears the percent exits; give it alone.")
        if stop_pct is not None and not (0 < stop_pct < MAX_STOP_PCT):
            raise TrdError(f"--stop-pct must be above 0 and below {MAX_STOP_PCT}.")
        if target_pct is not None and not (0 < target_pct <= MAX_TARGET_PCT):
            raise TrdError(f"--target-pct must be above 0 and at most {MAX_TARGET_PCT}.")
        if hot_target_pct is not None and not (0 <= hot_target_pct <= MAX_TARGET_PCT):
            raise TrdError(f"--hot-target-pct must be between 0 (off) and {MAX_TARGET_PCT}.")
        if atr_exits:
            new_stop_pct = new_target_pct = None
        else:
            new_stop_pct = stop_pct if stop_pct is not None else _held(current, "stop_pct")
            new_target_pct = target_pct if target_pct is not None else _held(current, "target_pct")
        if (new_stop_pct is None) != (new_target_pct is None):
            raise TrdError(
                "Percent exits need both --stop-pct and --target-pct "
                "(or --atr-exits for the engine's plan)."
            )

        old_capital = current.capital if current is not None else Decimal(0)
        new_capital = capital if capital is not None else old_capital
        new_slots = slots if slots is not None else (current.slots if current else 0)
        in_use = self._in_use(account.id)
        if new_slots < in_use:
            raise TrdError(
                f"{in_use} human slot(s) are in use (positions and open buys); --slots "
                f"cannot go below that. Close one first ('trd engine close SYM')."
            )
        new_bridge = (
            None
            if no_bridge
            else (
                bridge if bridge is not None else (current.bridge if current is not None else None)
            )
        )
        default_for = lambda c: (c * HUMAN_MAX_LOSS_FRACTION).quantize(Decimal("0.01"))  # noqa: E731
        if max_loss is not None:
            new_max_loss = max_loss
        elif (
            current is not None
            and current.max_loss is not None
            and (capital is None or current.max_loss != default_for(old_capital))
        ):
            # A loss stop someone set by hand stays; only the default follows the capital.
            new_max_loss = current.max_loss
        else:
            new_max_loss = default_for(new_capital)

        if current is not None and new_capital < old_capital:
            # The sleeve's ledger replays its fills from its capital; below what it
            # has already spent it would open negative and refuse every buy.
            account_flows = self.engine._human_flows(account)
            history = ledger(Decimal(0), account_flows, at.date())
            spent = -(history.settled + history.unsettled)
            if new_capital < spent:
                raise TrdError(
                    f"The human sleeve has {spent:,.2f} tied up (net of sales); --capital "
                    f"{new_capital:,.2f} is below that. Close a position first."
                )

        if new_capital != old_capital:
            # Validated by set_capital against everything the account has spent.
            self.engine.set_capital(config.capital - old_capital + new_capital)
        self.engine.humans.save(
            EngineHuman(
                account_id=account.id,
                slots=new_slots,
                capital=new_capital,
                bridge=new_bridge,
                max_loss=new_max_loss,
                halted=current.halted if current is not None else False,
                halt_reason=current.halt_reason if current is not None else None,
                halted_at=current.halted_at if current is not None else None,
                stop_pct=new_stop_pct,
                target_pct=new_target_pct,
                hot_target_pct=(
                    hot_target_pct
                    if hot_target_pct is not None
                    else _held(current, "hot_target_pct")
                ),
            ),
            at,
        )
        return self.view()

    def buy(
        self,
        symbol: str,
        at: datetime,
        note: str | None = None,
        limit: Decimal | None = None,
        amount: Decimal | None = None,
    ) -> HumanBuy:
        """Ask for a human buy: a buy intent sized to one human slot, with the
        engine's own entry plan. Nothing is bought until the broker fills it.

        `amount` (SB-2300) buys LESS than one slot: losses on closed picks can
        leave the sleeve's cash a few dollars short of a full slot, which would
        otherwise strand the last one. It is capped at one slot, never above;
        everything else (exits, cash check, slot count) is unchanged.

        Every refusal comes before any write. Outside the session (SB-1964) the
        broker executes only whole-share limit orders, until the after-hours
        session ends: when one share fits the slot it goes out as one (`limit`,
        else the quote plus AFTER_HOURS_LIMIT_BAND_PCT); otherwise the fractional
        buy is QUEUED for the next open as a market order, sized now on the price
        seen now — the stop and target are re-derived from the fill either way.
        """
        config = self.engine.config()
        account = self.engine.account()
        if not config.is_live:
            raise TrdError(LIVE_ONLY)
        sleeve = self.engine.humans.get(account.id)
        if sleeve is None:
            raise TrdError(
                "No human slots on this engine. Create them: "
                "'trd engine human set --slots 2 --capital C'."
            )
        if sleeve.halted:
            raise TrdError(
                f"The human sleeve is halted: {sleeve.halt_reason} "
                "'trd engine human resume' lifts it."
            )
        # The window and --limit are checked before anything is written; the order
        # is priced below, once the quote is in.
        budget = sleeve.size
        if amount is not None:
            if amount <= 0:
                raise TrdError("--amount must be more than $0.")
            if amount > sleeve.size:
                raise TrdError(
                    f"--amount {amount} is more than one human slot ({sleeve.size}). "
                    "A slot is the ceiling: 'trd engine human set' changes its size."
                )
            budget = amount
        order_timing(at, Side.BUY, Decimal(1), Decimal(1), limit=limit, budget=budget)
        # A human order that lapsed with no scan since to sweep it (an after-hours
        # limit past 20:00, a queued buy past its close) must not hold its name,
        # slot or cash against this one (SB-1964). Human BUYS only: a lapsed exit
        # is left to the scan, whose sweep is what alerts on it.
        for lapsed, _ in self.engine.intents.list_open(account.id):
            if lapsed.side == Side.BUY and is_human(lapsed.strategy) and lapsed.lapsed_at(at):
                self.engine.intents.update(lapsed.id, status=IntentStatus.EXPIRED, resolved_at=at)
        tripped = self._check_loss(sleeve, at)
        if tripped is not None:
            raise TrdError(tripped)

        wanted = symbol.upper()
        instrument = self.engine.instruments.get_by_symbol(wanted)
        if instrument is None:
            instrument = self.engine.instruments.insert(self.provider.get_info(wanted))
        if not instrument.tradable:
            raise NotTradableError(instrument.symbol)
        for position, held in self.engine.positions.list_open(account.id):
            if held.id == instrument.id:
                owner = "a human slot" if is_human(position.strategy) else "the engine"
                raise TrdError(
                    f"{instrument.symbol} is already held by {owner}. A name has one owner "
                    "at a time — FIFO on one account would mix their lots."
                )
        if self.engine.intents.has_open(account.id, instrument.id):
            raise TrdError(
                f"An order for {instrument.symbol} is already in flight "
                "('trd engine intents'). Wait for it to resolve."
            )
        in_use = self._in_use(account.id)
        if in_use >= sleeve.slots:
            raise TrdError(
                f"All {sleeve.slots} human slot(s) are in use. Close one "
                "('trd engine close SYM') or add a slot ('trd engine human set --slots N')."
            )

        backfilled = 0
        source = self.engine.bars(config)
        stored = source.stored(instrument.id)
        if len(stored) < MIN_BARS:
            if config.timeframe != DAILY:
                raise TrdError(f"{instrument.symbol}: not enough bars to size a stop.")
            backfilled = SyncService(self.conn, self.provider).backfill_symbol(
                instrument.symbol, years=BACKFILL_YEARS
            )
            stored = source.stored(instrument.id)
        quote = self.engine._quotes([instrument.symbol]).get(instrument.symbol)
        if quote is None:
            raise TrdError(f"No quote for {instrument.symbol} — try again in a moment.")
        # The quote is a bar only on a day that had a session, once it opened: on
        # a weekend, a holiday or before the open it would invent one (SB-1964).
        bars = (
            source.with_live_bar(stored, quote, at)
            if is_session_day(at.date()) and at.time() >= SESSION_OPEN
            else stored
        )
        # Wilder's ATR over N sessions needs N + 1 bars (the first true range
        # reads the close before it). A listing too young for 14 gets what it has.
        atr_sessions = min(ATR_PERIOD, len(bars) - 1)
        if atr_sessions < YOUNG_MIN_ATR_SESSIONS:
            raise TrdError(
                f"{instrument.symbol}: {len(bars)} session(s) of history — a stop needs "
                f"ATR over at least {YOUNG_MIN_ATR_SESSIONS} sessions "
                f"({YOUNG_MIN_ATR_SESSIONS + 1} bars). Try again in a few sessions."
            )
        plan, skip = plan_entry(
            bars, budget, config.exit_params, SizingMode.EXPOSURE, atr_period=atr_sessions
        )
        if plan is None:
            raise TrdError(f"{instrument.symbol}: {skip or 'cannot be sized'}.")
        price = bars[-1].close
        stop_price, target_price = plan.stop_price, plan.target_price
        if (pct := sleeve.percent_exits()) is not None:
            # Size stays exposure (one slot's dollars); only the exits change.
            stop_price, target_price = percent_levels(price, *pct)
        timing = order_timing(at, Side.BUY, plan.quantity, price, limit=limit, budget=budget)
        # An after-hours order buys whole shares at most at its limit.
        cost = timing.quantity * (timing.limit_price or price)
        cash = self.engine.human_cash(at.date())
        assert cash is not None
        if cost > cash.buying_power:
            raise TrdError(cash.shortfall(instrument.symbol, cost) + " (human sleeve)")

        reason = "human pick" + (f": {note}" if note else "")
        intent = self.engine.intents.insert(
            account_id=account.id,
            instrument_id=instrument.id,
            side=Side.BUY,
            quantity=timing.quantity,
            ref_price=price,
            reason=reason,
            strategy=HUMAN_STRATEGY,
            created_at=at,
            stop_price=stop_price,
            target_price=target_price,
            atr_at_entry=plan.atr,
            not_before=timing.not_before,
            expires_at=timing.expires_at,
            order_type=timing.order_type,
            limit_price=timing.limit_price,
            market_hours=timing.market_hours,
        )
        return HumanBuy(
            symbol=instrument.symbol,
            intent=OrderIntentRow(intent=intent, instrument=instrument),
            size=budget,
            buying_power=cash.buying_power,
            backfilled=backfilled,
            atr_sessions=atr_sessions,
            window=timing.window,
        )

    def let_run(self, symbol: str, at: datetime, on: bool = True) -> bool:
        """Flag (or unflag) a human position "let it run". True when it changed."""
        account = self.engine.account()
        wanted = symbol.upper()
        for position, instrument in self.engine.positions.list_open(account.id):
            if instrument.symbol.upper() != wanted:
                continue
            if not is_human(position.strategy):
                raise TrdError(
                    f"{instrument.symbol} is an engine position. Let-run is for human slots: "
                    "overriding a rule's exit would blur what the rule is measured on."
                )
            if on:
                return self.engine.let_run.set(position.id, at)
            return self.engine.let_run.clear(position.id)
        raise TrdError(
            f"No open human position in {wanted}. 'trd engine human' lists them; a buy "
            "still waiting for its fill can be flagged once it has filled."
        )

    def hot(self, symbol: str, at: datetime, pct: Decimal | None) -> Decimal | None:
        """Set one human position's hot-day target (SB-2194), overriding the
        sleeve's; `pct` None clears it back to the sleeve's. 0 = off for this
        position. Returns the setting now in force for it."""
        if pct is not None and not (0 <= pct <= MAX_TARGET_PCT):
            raise TrdError(f"A hot-day target must be between 0 (off) and {MAX_TARGET_PCT}.")
        account = self.engine.account()
        wanted = symbol.upper()
        for position, instrument in self.engine.positions.list_open(account.id):
            if instrument.symbol.upper() != wanted:
                continue
            if not is_human(position.strategy):
                raise TrdError(
                    f"{instrument.symbol} is an engine position. The hot-day target is for "
                    "human slots."
                )
            if pct is None:
                self.engine.hot_targets.clear(position.id)
                sleeve = self.engine.humans.get(account.id)
                return sleeve.hot_target() if sleeve is not None else None
            self.engine.hot_targets.set(position.id, pct, at)
            return pct
        raise TrdError(
            f"No open human position in {wanted}. 'trd engine human' lists them; a buy "
            "still waiting for its fill can be set once it has filled."
        )

    def target(self, symbol: str, pct: Decimal) -> HumanTarget:
        """Move one human position's take-profit to `pct` percent above its entry
        (SB-2196), any day. The stop is untouched. A let-run position keeps the
        new level but skips targets until let-run is switched off."""
        if not (0 < pct <= MAX_TARGET_PCT):
            raise TrdError(f"A target must be above 0 and at most {MAX_TARGET_PCT} percent.")
        account = self.engine.account()
        wanted = symbol.upper()
        for position, instrument in self.engine.positions.list_open(account.id):
            if instrument.symbol.upper() != wanted:
                continue
            if not is_human(position.strategy):
                raise TrdError(
                    f"{instrument.symbol} is an engine position. Moving a target is for human "
                    "slots: overriding a rule's exit would blur what the rule is measured on."
                )
            level = (position.entry_price * (1 + pct / 100)).quantize(Decimal("0.0001"))
            self.engine.positions.set_target(position.id, level)
            return HumanTarget(
                symbol=instrument.symbol,
                entry_price=position.entry_price,
                pct=pct,
                old_target=position.target_price,
                target_price=level,
                let_run=position.id in self.engine.let_run.ids(),
            )
        raise TrdError(
            f"No open human position in {wanted}. 'trd engine human' lists them; a buy "
            "still waiting for its fill can be set once it has filled."
        )

    def resume(self, at: datetime) -> EngineHuman:
        account = self.engine.account()
        sleeve = self.engine.humans.get(account.id)
        if sleeve is None:
            raise TrdError("No human slots on this engine.")
        return self.engine.humans.save(
            sleeve.model_copy(update={"halted": False, "halt_reason": None, "halted_at": None}),
            at,
        )

    # --------------------------------------------------------------- helpers

    def _open_buys(self, account_id: int) -> int:
        return sum(
            1
            for intent, _ in self.engine.intents.list_open(account_id)
            if intent.side == Side.BUY and is_human(intent.strategy)
        )

    def _in_use(self, account_id: int) -> int:
        """Human slots taken: open human positions plus human buys in flight."""
        held = sum(
            1 for p, _ in self.engine.positions.list_open(account_id) if is_human(p.strategy)
        )
        return held + self._open_buys(account_id)

    def _check_loss(self, sleeve: EngineHuman, at: datetime) -> str | None:
        """The human loss stop, marked at the live quote as the scan marks the
        engine's: the stored close is yesterday's, and a stop is about now."""
        account = self.engine.account()
        held = sorted(
            {
                i.symbol
                for p, i in self.engine.positions.list_open(account.id)
                if is_human(p.strategy)
            }
        )
        quotes = self.engine._quotes(held) if held else {}
        return self.engine.guards.check_human_loss(account, at, quotes)


def _held(sleeve: EngineHuman | None, field: str) -> Decimal | None:
    """A percent exit the sleeve already has, for a `set` that leaves it alone."""
    return getattr(sleeve, field) if sleeve is not None else None


__all__ = ["HumanBuy", "HumanScorecard", "HumanService", "HumanView"]

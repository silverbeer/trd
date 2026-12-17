"""Exit rules.

Getting out is the half most paper traders skip, so every open position is
checked against all five rules on every scan, in a fixed order: the ones that
protect capital run before the ones that book profit.

    stop -> trail -> target -> indicator -> time

The initial stop never moves. The trailing stop rides up behind the highest price
the trade has seen and only takes over once it sits above the initial stop, which
is what turns a winner into a "can't lose money now" trade without ever loosening
the original risk.
"""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal
from typing import ClassVar

from pydantic import BaseModel, computed_field

from trd.data.market_calendar import REGULAR_CLOSE, session_close, session_close_minute
from trd.engine.base import indicator, last, prior
from trd.models import Bar, EnginePosition
from trd.timeframes import sessions_to_bars

# Every lookback below is denominated in *sessions*, resolved to bars of the
# engine's timeframe by `sessions_to_bars`. On a swing engine that resolution is
# the identity; on a 5-minute engine it is what stops a "20-day" average from
# silently meaning 100 minutes. See `trd.timeframes.sessions_to_bars`.
INDICATOR_SMA_SESSIONS = 20
INDICATOR_MACD_SESSIONS = (12, 26, 9)
INDICATOR_RSI_SESSIONS = 14

DEFAULT_EXIT_PARAMS: dict[str, float] = {
    "stop_atr_mult": 2.0,  # initial stop = entry - N x ATR(14)
    "target_r": 2.0,  # profit target = entry + N x initial risk
    "trail_atr_mult": 3.0,  # chandelier stop = highest close since entry - N x ATR
    # The trail stays dormant until the trade has closed at least N x initial risk
    # above entry. 0 is the rule as it always was: the trail takes over as soon as
    # it sits above the initial stop. A sweep axis for SB-1033, not a live change.
    "trail_activate_r": 0.0,
    "max_sessions": 10.0,  # give up on a trade that has gone nowhere in N sessions
    # Percent of the position sold when the target is reached, leaving the rest
    # to ride the trail. 0 is off, and off is the default: the idea that a runner
    # beats closing flat is a hypothesis, and this engine has already reverted one
    # change that read more principled and cost money at every size.
    "scale_out_pct": 0.0,
    "rsi_exit": 80.0,  # blow-off exit when RSI runs this hot and rolls over
    "indicator_grace_sessions": 3.0,  # let a new entry breathe before indicator exits apply
    # Flat-by-the-bell, as HHMM in the engine's local time. 0 disables it, which is
    # what a swing engine wants: its whole design is to carry positions overnight.
    "flat_at_minute": 0.0,
    # No new entries in the first N minutes of the session. 0 is off. Entries
    # before 09:40 were 14% of day trades and half of all heat past -1.5R: the
    # stop is sized from the prior session's bars and is narrowest at the open.
    "entry_delay_minutes": 0.0,
    # Market-regime gates on *new entries* (see trd.engine.regime). Both 0 = off,
    # which is every engine that predates them. They live in this bag because it
    # is the one set of rule knobs both the live scanner and the backtest already
    # thread through, which is what lets the two share one implementation.
    "regime_sma": 0.0,  # block entries while SPY closes below its N-day SMA
    "regime_vix_max": 0.0,  # block entries while VIX closes above this level
    # Rotation (SB-1539): with the book full, a signal scoring at least this sells
    # the coldest eligible holding (trd.services.rotation.coldest) to take its
    # slot, at most once a session. 0 = off. The backtest and the PAPER scan
    # read it (SB-1941); a live engine refuses it until SB-1949 writes the sell.
    "rotate_min_score": 0.0,
    # Which holding a rotation may sell (SB-1938), read only with it on. Never
    # one opened this session, nor one whose mark is at its highest close since
    # entry (closes, not intraday prints), nor one near its own target.
    # No swap in the first N minutes of the session (0 = off). The paper scan
    # applies it on every timeframe; a DAILY backtest decides at the close, so
    # there it never binds. Whole minutes only.
    "rotate_after_minutes": 60.0,
    # Flat or slipping: the holding's R now is at most this. Losers qualify.
    "rotate_max_r": 0.25,
    # Market green: SPY above its N-day SMA (and VIX not above regime_vix_max
    # when that is set). Missing or short bars = not green. 0 = no SPY check;
    # the VIX ceiling still applies.
    "rotate_regime_sma": 100.0,
    # The candidate's score must beat the holding's own entry score by this.
    "rotate_margin": 0.30,
    # Pyramiding (SB-1655): positions one name may hold at once. 1 = the live
    # rule (one position per symbol). Above it a fresh signal on a held name
    # competes for a free slot like any other, one new entry per name per bar.
    # BACKTEST ONLY: the live scan does not read it.
    "max_per_symbol": 1.0,
    # Laggard exit (SB-2192): on a hot session, sell a holding whose day move is
    # at least N points behind SPY's. 0 = off, the default. Daily engines only,
    # never in the entry session, never a human or let-run position; the live
    # scan asks only in the last 30 minutes before the close. SB-2191 measured
    # 4+ points: +2.85% ±0.95 for the sale, n=28 over 10 years.
    "laggard_gap": 0.0,
}

# Knobs read as whole numbers (a minute count, an SMA period). The bag stores
# floats, and `int()` would silently truncate 0.5 to 0 — which for
# rotate_regime_sma switches the SPY half of the market check OFF. So a
# fractional value is refused wherever params come in (SB-1941).
INTEGER_PARAMS: frozenset[str] = frozenset({"rotate_regime_sma", "rotate_after_minutes"})


def fractional_params(values: dict[str, float]) -> list[str]:
    """The INTEGER_PARAMS in `values` that are not whole numbers, sorted."""
    return sorted(k for k, v in values.items() if k in INTEGER_PARAMS and not float(v).is_integer())


class ExitDecision(BaseModel):
    rule: str
    reason: str
    # The price the rule triggered at, for the rules that are about a level.
    # Stated by the rule that fired rather than re-derived by each caller: the
    # backtest used to recompute it in `_level_price` and a notification would
    # have needed a third copy, and the trailing stop's level in particular is a
    # function of state (trail_high, ATR, the multiplier) that is easy to get
    # subtly wrong twice. Also what makes execution slippage measurable — the
    # difference between where the rule said to get out and where the fill landed.
    level: Decimal | None = None
    # How much of what is still held this decision sells. 1 is all of it, which
    # is what every rule but `scale_out` returns and what the field defaults to,
    # so adding it moved nothing. A fraction is what makes "take most at the
    # target and let a runner ride" expressible as a rule rather than as a
    # special case threaded through both execution paths.
    fraction: Decimal = Decimal(1)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def partial(self) -> bool:
        """Whether this leaves the trade open. A partial exit books cash and a
        piece of the R; it does not end the trade, set an exit reason, or free
        the slot."""
        return self.fraction < 1


class ExitRule(ABC):
    key: ClassVar[str]
    name: ClassVar[str]
    description: ClassVar[str]

    @abstractmethod
    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        """Return a decision if this rule says get out, else None.

        `bars` ends with the bar still forming — that is deliberate, and it is
        what lets a stop fire intraday instead of waiting for the bell. `settled`
        is the same series with every unfinished bar removed, for the rules that
        talk about a *close*.

        Both are required rather than defaulted, for the same reason `timeframe`
        is: a rule that quietly assumed daily bars is precisely how a 20-session
        average became a 100-minute one, and this engine has now twice shipped a
        rule whose description and behaviour disagreed. A default would let the
        next caller reintroduce it silently.
        """


class StopLoss(ExitRule):
    key = "stop"
    name = "Stop Loss"
    description = (
        "Fixed exit at entry minus N x ATR. Volatility-scaled, so a jumpy name gets "
        "a wider stop than a calm one and both risk the same dollars."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        if price > position.stop_price:
            return None
        return ExitDecision(
            rule=self.key,
            level=position.stop_price,
            reason=(
                f"hit the stop at {position.stop_price:.2f} — thesis broke, "
                f"lost 1R ({position.risk_per_share:.2f}/share)"
            ),
        )


class TrailingStop(ExitRule):
    key = "trail"
    name = "Trailing Stop"
    description = (
        "Chandelier stop: highest close since entry minus N x ATR. Only takes over "
        "once it sits above the initial stop, so it locks in gains without ever "
        "widening the original risk. With trail_activate_r set, it also waits until "
        "the trade has run that many R."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        activate_r = Decimal(str(params.get("trail_activate_r", 0.0)))
        if activate_r > 0 and position.trail_high < (
            position.entry_price + position.risk_per_share * activate_r
        ):
            return None  # not far enough in profit for the trail to take over
        mult = Decimal(str(params.get("trail_atr_mult", 3.0)))
        trail_stop = position.trail_high - position.atr_at_entry * mult
        if trail_stop <= position.stop_price:
            return None  # initial stop is still the tighter of the two
        if price > trail_stop:
            return None
        given_back = position.trail_high - price
        return ExitDecision(
            rule=self.key,
            level=trail_stop,
            reason=(
                f"trailed out at {trail_stop:.2f} after peaking at {position.trail_high:.2f} — "
                f"gave back {given_back:.2f}/share, kept the rest"
            ),
        )


class ProfitTarget(ExitRule):
    key = "target"
    name = "Profit Target"
    description = (
        "Exit at entry plus N x the initial risk. A 2R target with a 50% win rate "
        "is a profitable system; that is the whole arithmetic of the thing."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        # A position that has already scaled out at this level is a runner, and
        # the target is not what ends it — it leaves on the trail, a stop, a
        # broken thesis or time. Gated on the scale-out being switched ON so that
        # with it off (the default) nothing about this rule changes, and a manual
        # `trd engine trim` keeps behaving exactly as it always has.
        if params.get("scale_out_pct", 0.0) > 0 and position.is_partial:
            return None
        if price < position.target_price:
            return None
        r = params.get("target_r", 2.0)
        return ExitDecision(
            rule=self.key,
            level=position.target_price,
            reason=f"hit the {r:.0f}R target at {position.target_price:.2f} — took the win",
        )


class ScaleOut(ExitRule):
    key = "scale_out"
    name = "Scale Out"
    description = (
        "At the profit target, sell most of the position and let the rest ride on "
        "the trailing stop instead of closing flat. Off unless scale_out_pct is "
        "set. The remainder is a runner, not a slower exit: the target stops "
        "applying to it, so it leaves on the trail, a stop, a broken thesis or "
        "time — whichever comes first.\n\n"
        "Judge it on expectancy in R, never on win rate. Scaling out raises the "
        "win rate almost by construction while it may lower expectancy, which is "
        "the classic way this idea flatters itself."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        pct = params.get("scale_out_pct", 0.0)
        if pct <= 0 or pct >= 100:
            return None
        # Once already scaled, this trade is a runner and this rule is done with
        # it. Without the guard it would sell a further 70% of the remainder on
        # every pass price sat above the target — a slow bleed dressed as a rule.
        if position.is_partial:
            return None
        if price < position.target_price:
            return None
        return ExitDecision(
            rule=self.key,
            level=position.target_price,
            fraction=Decimal(str(pct)) / Decimal(100),
            reason=(
                f"took {pct:.0f}% at the {position.target_price:.2f} target — "
                "the rest rides the trail"
            ),
        )


class IndicatorExit(ExitRule):
    key = "indicator"
    name = "Indicator Exit"
    description = (
        "Leave when the reason for owning it stops being true: price loses the "
        "20-session average, MACD momentum flips negative, or RSI runs above the "
        "blow-off level and rolls over. Every lookback is in sessions, so it means "
        "the same span on a 5-minute engine as on a daily one. Reads settled bars "
        "only — a thesis stated in closes is judged on closes, so this rule waits "
        "for the bar to finish while the stop keeps watching the live price. Held "
        "off for the first few sessions so a pullback entry is not sold by the "
        "very dip it was bought on."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        # A pullback entry is, by construction, below its 20-session average.
        # Without a grace period this rule sells it on the next scan for a
        # zero-P&L round trip. The stop still runs first, so capital is protected
        # the whole time.
        grace = params.get("indicator_grace_sessions", 3)
        if position.bars_held < sessions_to_bars(timeframe, grace):
            return None
        # Settled bars, not the forming one. This rule is a thesis check — "the
        # reason for owning it stopped being true" — and every branch below is
        # phrased as a close: closed below the average, the histogram flipped,
        # RSI peaked and turned. Read off a bar that is minutes old, none of
        # those statements is true yet.
        #
        # Observed live on 2026-08-19: three positions sold between 09:31 and
        # 09:36, one on a MACD histogram at -0.06 and one 8.00 under a 487.79
        # average — readings taken from six minutes of trade, either of which
        # could plausibly have been the other side of the line by 16:00. The
        # backtest never reproduced it, because a replay only ever sees settled
        # bars, so the rule that validated over 3,603 trades was not the rule
        # that was running.
        #
        # Deliberately NOT applied to stop, trail or target: a stop that waits
        # for the close is not a stop. Those protect capital against the live
        # price and must keep doing so.
        if not settled:
            return None
        value = float(settled[-1].close)
        sma_period = sessions_to_bars(timeframe, INDICATOR_SMA_SESSIONS)
        sma20 = last(indicator("sma", settled, period=sma_period)["value"])
        if sma20 is not None and value < sma20:
            return ExitDecision(
                rule=self.key,
                reason=(
                    f"closed below the {INDICATOR_SMA_SESSIONS}-session average "
                    f"({sma20:.2f}) — short-term trend lost"
                ),
            )

        fast, slow, signal = (sessions_to_bars(timeframe, n) for n in INDICATOR_MACD_SESSIONS)
        hist_series = indicator("macd", settled, fast=fast, slow=slow, signal=signal)["hist"]
        hist, hist_prev = last(hist_series), prior(hist_series, 1)
        if hist is not None and hist_prev is not None and hist < 0 <= hist_prev:
            return ExitDecision(
                rule=self.key,
                reason=f"MACD histogram flipped negative ({hist:+.2f}) — momentum rolled over",
            )

        rsi_series = indicator(
            "rsi", settled, period=sessions_to_bars(timeframe, INDICATOR_RSI_SESSIONS)
        )["value"]
        rsi, rsi_prev = last(rsi_series), prior(rsi_series, 1)
        hot = params.get("rsi_exit", 80.0)
        if rsi is not None and rsi_prev is not None and rsi_prev >= hot and rsi < rsi_prev:
            return ExitDecision(
                rule=self.key,
                reason=f"RSI peaked at {rsi_prev:.0f} and turned down — blow-off cooling",
            )
        return None


class TimeExit(ExitRule):
    key = "time"
    name = "Time Exit"
    description = (
        "Close a trade that has gone nowhere for N sessions. Dead money is still "
        "money: capital parked in a stalled name is capital not in the next setup. "
        "On a day engine the bell usually gets there first, which is correct — "
        "session_close is that engine's time exit."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        sessions = params.get("max_sessions", 10)
        if position.bars_held < sessions_to_bars(timeframe, sessions):
            return None
        move = position.pnl_pct_at(price)
        drift = f"{move:+.1f}%" if move is not None else "flat"
        return ExitDecision(
            rule=self.key,
            reason=(f"held {sessions:g} sessions and only moved {drift} — freeing the capital"),
        )


# How long before a 13:00 early close a day engine goes flat. A 15:55 flat time on
# a half-day is three hours after the bell: without this the position rode the
# weekend (SB-1775). Five minutes is the margin 15:55 already keeps on 16:00.
EARLY_CLOSE_FLAT_LEAD_MINUTES = 5


def flat_at_on(flat_at: int, on: date) -> int:
    """The HHMM a day engine goes flat on `on`: its `flat_at_minute`, pulled in to
    five minutes before the bell on an early close — 12:55 on a 13:00 half-day.

    A regular session returns `flat_at` untouched. 0 (swing) stays 0. Only the
    early closes in the market calendar are known (`session_close`); a half-day
    outside its range is treated as a full session.
    """
    if flat_at <= 0 or session_close(on) == REGULAR_CLOSE:
        return flat_at
    latest = session_close_minute(on) - EARLY_CLOSE_FLAT_LEAD_MINUTES
    return min(flat_at, (latest // 60) * 100 + latest % 60)


class SessionClose(ExitRule):
    key = "session_close"
    name = "Session Close"
    description = (
        "Flat by the bell. Off unless flat_at_minute is set, because a swing engine "
        "is built to carry positions overnight — this is what turns one into a "
        "day-mode engine, where the whole point is to hold no risk through a gap."
    )

    def check(
        self,
        position: EnginePosition,
        bars: Sequence[Bar],
        settled: Sequence[Bar],
        price: Decimal,
        params: dict[str, float],
        now: datetime,
        timeframe: str,
    ) -> ExitDecision | None:
        flat_at = flat_at_on(int(params.get("flat_at_minute", 0)), now.date())
        if flat_at <= 0:
            return None
        # A position still open from an earlier session should not exist on a day
        # engine, and the correct response is to close it at the first
        # opportunity rather than to wait for today's bell. Measured on
        # 2026-09-09 (SB-1054): the engine went dark at 12:20 holding four
        # trades, and because 09:31 the next morning is before 15:55 this rule
        # stayed silent and let them run. Three gapped through their stops at the
        # open for -3.13R, -2.88R and -1.48R — a 7R loss on a rule whose entire
        # purpose is holding no risk through a gap.
        stranded = position.opened_at.date() < now.date()
        if not stranded and now.hour * 100 + now.minute < flat_at:
            return None
        move = position.pnl_pct_at(price)
        drift = f"{move:+.1f}%" if move is not None else "flat"
        if stranded:
            reason = (
                f"opened {position.opened_at:%b %-d} and still open — a day engine "
                f"carries nothing overnight, so this is closed on sight at {drift}. "
                "It survived a bell only because no scan ran."
            )
        else:
            reason = (
                f"session close at {flat_at // 100:02d}:{flat_at % 100:02d} — "
                f"out at {drift}, holding nothing through the overnight gap"
            )
        return ExitDecision(rule=self.key, reason=reason)


# Order matters: capital protection first, profit-taking second, housekeeping last.
# session_close sits at the end deliberately: if price is already through the stop
# at 15:55 the stop is the truer reason, and the R-multiple should say so.
RULES: list[ExitRule] = [
    StopLoss(),
    TrailingStop(),
    # Before the target, which would otherwise close the whole position at the
    # very level this rule exists to only partly sell.
    ScaleOut(),
    ProfitTarget(),
    IndicatorExit(),
    TimeExit(),
    SessionClose(),
]
REGISTRY: dict[str, ExitRule] = {rule.key: rule for rule in RULES}

# The rule recorded on an exit a person asked for (`trd engine close`, SB-1741).
# Deliberately NOT in RULES/REGISTRY: `evaluate` runs every registered rule, and a
# manual close is never decided by one. Its trades are the owner's call, so the
# per-strategy scorecards leave them out (`is_manual_exit`).
MANUAL_EXIT_RULE = "manual"


def is_manual_exit(rule: str | None) -> bool:
    """Whether an exit was a person's decision rather than the strategy's."""
    return rule == MANUAL_EXIT_RULE


# The rule recorded when a full book sells its coldest holding to take a stronger
# signal (`rotate_min_score`, SB-1539/SB-1938; paper scan SB-1941). Not in
# RULES/REGISTRY either: it is decided by the entry pass, not by `evaluate`. Its
# trades DO count in the scorecards — the swap is the engine's own decision.
ROTATE_EXIT_RULE = "rotate"
# How a report names it; registered rules carry their own `name`.
ROTATE_EXIT_NAME = "Rotation"


def is_rotate_exit(rule: str | None) -> bool:
    """Whether an exit was a rotation: sold to free its slot for a new signal."""
    return rule == ROTATE_EXIT_RULE


# The rule recorded when the laggard exit sells (SB-2192, `laggard_gap`). Not in
# RULES/REGISTRY: it needs the whole market's day (SPY, breadth), which no
# registered rule is handed, so the scan and the backtest decide it after
# `evaluate` has passed. Its trades count in the scorecards, as rotation's do.
LAGGARD_EXIT_RULE = "laggard"
LAGGARD_EXIT_NAME = "Laggard"


def is_laggard_exit(rule: str | None) -> bool:
    """Whether an exit was the laggard rule: far behind SPY on a hot day."""
    return rule == LAGGARD_EXIT_RULE


# Exit params that are inert without their rule. A stored config can outlive the
# build that understands it — a database configured by a current CLI, read by a
# pod running older code — and the failure is silent: the param is simply never
# consulted, so a day engine quietly behaves like a swing engine and carries the
# overnight risk its configuration exists to forbid. Only meaningful when the
# param is switched on; a `flat_at_minute` of 0 needs no rule.
PARAM_RULES: dict[str, str] = {
    "flat_at_minute": "session_close",
    # An engine configured to scale out, run by a build without the rule, would
    # close every winner flat at the target and report it as the strategy's
    # result. Silent, and wrong in the direction that looks like a finding.
    "scale_out_pct": "scale_out",
}


def missing_rules(params: dict[str, float]) -> list[tuple[str, str]]:
    """(param, rule) pairs the config asks for that this build cannot provide."""
    return [
        (param, rule)
        for param, rule in PARAM_RULES.items()
        if float(params.get(param, 0)) > 0 and rule not in REGISTRY
    ]


# Below this, a remainder is dust rather than a runner: a fraction that would
# leave less than the quantisation step behind sells the lot instead. Otherwise a
# position lingers at a millionth of a share, holds a slot and reports an
# R-multiple on nothing.
QUANTITY_STEP = Decimal("0.000001")


def exit_quantity(position: EnginePosition, decision: ExitDecision) -> Decimal:
    """How much of what is still held this decision sells.

    Shared by the live scanner and the backtest, for the same reason `plan_entry`
    is: the two must score an identical scaled-out trade identically, and a second
    copy of this rounding is how they would quietly stop doing so.
    """
    remaining = position.remaining_quantity
    if decision.fraction >= 1:
        return remaining
    sold = (remaining * decision.fraction).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)
    if sold <= 0 or remaining - sold < QUANTITY_STEP:
        return remaining
    return sold


def evaluate(
    position: EnginePosition,
    bars: Sequence[Bar],
    settled: Sequence[Bar],
    price: Decimal,
    params: dict[str, float],
    now: datetime,
    timeframe: str,
    skip: frozenset[str] = frozenset(),
) -> ExitDecision | None:
    """First rule to fire wins. Rules keyed in `skip` are not consulted — a
    "let it run" human position skips its profit target and time exit (SB-1742)."""
    for rule in RULES:
        if rule.key in skip:
            continue
        decision = rule.check(position, bars, settled, price, params, now, timeframe)
        if decision is not None:
            return decision
    return None

"""Turning a scan into the handful of lines worth interrupting someone for.

Scans are quiet the overwhelming majority of the time, so notifying on every pass
would train you to ignore the channel. Only fills are pushed: a position opening
or closing is the engine actually doing something. Signals it declined stay in the
log and the dashboard.

A closed trade gets sections — trade, risk, thesis, execution — because the
questions a human asks afterwards are always the same four: what happened, what
did it cost, why was it on, and did it fill where it should have. Every figure
comes off `ScanFill`, which carries what the position already knew; nothing here
recomputes a stop or a risk number.

Sections whose data is absent are dropped rather than printed with dashes. An
indicator exit has no trigger price, so it has no execution section, and a message
padded with "—" reads as broken rather than as inapplicable.

Most messages are plain text, no markup — see TelegramNotifier for why. The two
post-market reports a person reads on a phone, the live engine's and the
allocation plan's, are Telegram HTML (`send(..., html=True)`): every piece of data
in them goes through `_h`, and `strip_html` turns them back into plain text for a
terminal.
"""

import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from html import escape, unescape
from typing import Any

from trd.engine import (
    EXIT_REGISTRY,
    LAGGARD_EXIT_NAME,
    ROTATE_EXIT_NAME,
    is_laggard_exit,
    is_manual_exit,
    is_rotate_exit,
)
from trd.engine import REGISTRY as STRATEGIES
from trd.engine.bars import DAILY
from trd.models import (
    ALL_DAY_HOURS,
    FillIngestResult,
    IntentStatus,
    OrderIntent,
    OrderIntentRow,
    OutboxAck,
    Side,
    StrategyStat,
    WaitingExit,
    intent_expires_at,
)
from trd.models.alloc import AllocReport, BenchmarkScore, FundScore
from trd.notify.telegram import LIVE_LABEL
from trd.services.benchmark import BENCHMARK
from trd.services.daily_report import DailyReport, EngineDay, ExitEvent, TwinDivergence
from trd.services.engine import ScanFill, ScanResult
from trd.services.human_brief import GreenDots, HumanBrief, WeekendDots
from trd.services.ira_compare import AccountResult, CompareReport, WindowResult
from trd.services.live_now import LiveNow, NowPosition, Sleeve
from trd.services.live_report import LivePosition, LiveReport
from trd.services.market_read import TREND_MEANING, MarketRead
from trd.services.record import BY_HAND, ENGINE, HUMAN, Tally, WinLoss
from trd.services.review import EnginePack, ReviewResult
from trd.services.streaks import MomentKind, StreakMoment
from trd.services.sunday_prep import FuturesQuote, KeyLevel, SectorMove, SundayPrepBriefing

# Every command these live messages ask the owner to run WRITES the live home,
# and a write from the Mac races the scan pods: it runs in a pod (SB-1910).
LIVE_POD = "TRD_HOME=<live home> deploy/trd-pod.sh"
# Where a fill snapshot written by hand goes: the only directory the pod sees.
LIVE_SNAPSHOT = "<live home>/runner-io/snapshot.json"


def _money(value: float | Decimal | None) -> str:
    return f"{float(value):,.2f}" if value is not None else "—"


def _signed(value: float | Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{'+' if float(value) >= 0 else '-'}{abs(float(value)):,.2f}"


def _stamp(moment: datetime | None) -> str | None:
    """ "Aug 18, 09:45" — the date a swing trade needs and the time an intraday one
    does. Times are the engine's own local clock, the same one every other trd
    surface prints."""
    return f"{moment:%b %-d, %H:%M}" if moment else None


def _clock(moment: datetime | None) -> str | None:
    return f"{moment:%H:%M}" if moment else None


def _leg(price: Decimal, moment: datetime | None, same_session: bool) -> str:
    """A price and when it happened. The exit drops the date when the trade opened
    and closed on the same session — repeating it is noise on a day trade, and its
    absence is what makes a multi-day hold visible at a glance."""
    when = _clock(moment) if same_session else _stamp(moment)
    return f"{_money(price)} · {when}" if when else _money(price)


def _duration(span: timedelta | None) -> str | None:
    """Whole units, largest two: "2h 14m", "3d 4h", "45m". A trade held eleven
    seconds and one held eleven minutes are different trades, and one held three
    days does not need its minutes."""
    if span is None:
        return None
    total = int(span.total_seconds())
    if total < 60:
        return f"{total}s"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def _strategy_name(key: str) -> str:
    """The rule's own display name. The registry already knows it is "MACD Cross";
    a notification that says "macd_cross" is leaking a dict key at a human."""
    rule = STRATEGIES.get(key)
    return rule.name if rule else key


def _rule_name(key: str | None) -> str | None:
    if key is None:
        return None
    if is_rotate_exit(key):
        # Not a registered rule (the entry pass decides it), so it has no `name`.
        return ROTATE_EXIT_NAME
    if is_laggard_exit(key):
        return LAGGARD_EXIT_NAME
    rule = EXIT_REGISTRY.get(key)
    return rule.name if rule else key


def _tag(label: str | None) -> str:
    """Which engine is talking. Two engines commonly share one chat — a swing one
    that carries positions overnight and a day one that is flat by the bell — and
    the same symbol can sit in both universes, so an unlabelled fill is ambiguous
    about the one thing that decides what to do with it."""
    return f"[{label}] " if label else ""


def _section(title: str, rows: list[tuple[str, str | None]]) -> list[str]:
    """A titled block, or nothing at all when every row is missing."""
    present = [(k, v) for k, v in rows if v is not None]
    if not present:
        return []
    return ["", title, *[f"{k}: {v}" for k, v in present]]


def _win_dot(pnl: float | None) -> str:
    """Green made money, red lost it, white neither (or unknown). Colour means
    the RESULT and nothing else, so a buy never wears green (SB-2336)."""
    if pnl is None or abs(pnl) < 0.005:
        return "⚪"
    return "🟢" if pnl > 0 else "🔴"


def _move(value: float) -> str:
    return f"{value:+.1f}%"


def _result_line(pnl: float | None, pct: float | None, r: float | None) -> str:
    """ "+9.14 · +8.4% · +0.83R": dollars, return on what was paid, and R."""
    parts = []
    if pnl is not None:
        parts.append(f"{'+' if pnl >= 0 else '-'}${abs(pnl):,.2f}")
    if pct is not None:
        parts.append(_move(pct))
    if r is not None:
        parts.append(f"{r:+.2f}R")
    return " · ".join(parts)


def open_message(fill: ScanFill, label: str | None = None) -> str:
    """A buy: what, how much, why, and where it is wrong and right (SB-2336).

    Line one is the trade, line two the plan as distances from the price, so
    "how far to the stop" is read, not worked out."""
    cost = fill.price * fill.quantity
    lines = [
        f"{_tag(label)}🛒 BUY {fill.symbol} · ${_money(cost)}",
        f"{fill.quantity:g} sh @ {_money(fill.price)} · {_strategy_name(fill.strategy)}",
    ]
    plan = []
    if fill.stop_price is not None and fill.price:
        plan.append(
            f"🛑 Stop {_money(fill.stop_price)} "
            f"({_move(float((fill.stop_price / fill.price - 1) * 100))})"
        )
    if fill.target_price is not None and fill.price:
        plan.append(
            f"🎯 Target {_money(fill.target_price)} "
            f"({_move(float((fill.target_price / fill.price - 1) * 100))})"
        )
    if plan:
        lines.append(" · ".join(plan))
    # The question a buy alert has to answer, on one line.
    lines += ["", f"📈 Why: {fill.reason}"]
    risk = []
    if fill.risk_per_share is not None:
        risk.append(f"{_money(fill.risk_per_share)}/share")
    if fill.planned_1r is not None:
        risk.append(f"1R {_money(fill.planned_1r)}")
    if risk:
        lines.append("Risk " + " · ".join(risk))
    return "\n".join(lines)


_OUTCOMES = {
    "stop": "STOPPED OUT",
    "trail": "TRAILED OUT",
    "target": "TARGET HIT",
    "time": "TIME EXIT",
    "indicator": "THESIS BROKEN",
    "session_close": "FLAT AT THE BELL",
    "manual": "CLOSED BY HAND",
    "rotate": "ROTATED OUT",
}


def _headline(fill: ScanFill, label: str | None) -> str:
    """The verdict first: green or red, by how much, in dollars, percent and R
    (SB-2336). "STOPPED OUT" follows on the next line; SELL says nothing."""
    pnl = float(fill.pnl) if fill.pnl is not None else None
    r = float(fill.r_multiple) if fill.r_multiple is not None else None
    pct = None
    if fill.entry_price:
        pct = float((fill.price / fill.entry_price - 1) * 100)
    result = _result_line(pnl, pct, r)
    head = f"{_tag(label)}{_win_dot(pnl)} {fill.symbol}"
    return f"{head} {result}" if result else head


def close_message(fill: ScanFill, label: str | None = None) -> str:
    """An exit, read top down: the result, how it ended, why in and why out, and
    the numbers last for whoever wants them (SB-2336)."""
    same_session = (
        fill.opened_at is not None
        and fill.closed_at is not None
        and fill.opened_at.date() == fill.closed_at.date()
    )
    outcome = _OUTCOMES.get(fill.rule or "", "CLOSED")
    story = [outcome]
    held = _duration(fill.held_for)
    if held:
        story.append(f"held {held}")
    if fill.entry_price is not None:
        story.append(f"{_money(fill.entry_price)} → {_money(fill.price)}")
    lines = [_headline(fill, label), " · ".join(story), ""]
    # Two questions with different answers, one line each: what put this trade
    # on, and what took it off. The rule's display name leads its own words.
    lines.append(
        f"📈 Bought · {_strategy_name(fill.strategy)}" + (f": {fill.setup}" if fill.setup else "")
    )
    lines.append(f"📤 Sold · {_rule_name(fill.rule) or 'exit'}: {fill.reason}")

    def pair(*rows: tuple[str, str | None]) -> str | None:
        shown = [f"{k} {v}".strip() for k, v in rows if v is not None]
        return " · ".join(shown) if shown else None

    lines += _section(
        "Details",
        [
            (
                "Entry",
                _leg(fill.entry_price, fill.opened_at, False)
                if fill.entry_price is not None
                else None,
            ),
            ("Exit", _leg(fill.price, fill.closed_at, same_session)),
            ("Size", f"{fill.quantity:g} sh ({_money(fill.price * fill.quantity)})"),
            (
                "Plan",
                pair(
                    ("stop", _money(fill.stop_price) if fill.stop_price is not None else None),
                    (
                        "target",
                        _money(fill.target_price) if fill.target_price is not None else None,
                    ),
                ),
            ),
            # Planned 1R in dollars: the unit the headline's realized R is in.
            (
                "Risk",
                pair(
                    (
                        "",
                        f"{_money(fill.risk_per_share)}/share"
                        if fill.risk_per_share is not None
                        else None,
                    ),
                    ("1R", _money(fill.planned_1r) if fill.planned_1r is not None else None),
                ),
            ),
        ],
    )
    # Only when a rule named a level. An indicator or time exit has no intended
    # price, so there is nothing for the fill to have slipped against.
    slip = fill.slippage_per_share
    lines += _section(
        "Execution",
        [
            # "Level", not "Triggered": the exit section above already uses
            # "Trigger" for the rule's own words.
            ("Level", _money(fill.trigger_price) if fill.trigger_price is not None else None),
            ("Fill", _money(fill.price) if fill.trigger_price is not None else None),
            (
                "Slippage",
                f"{_signed(slip)}/share ({_signed(fill.slippage_total)})"
                if slip is not None
                else None,
            ),
        ],
    )
    return "\n".join(lines)


# ------------------------------------------------------------------ live engine


def _live_head(label: str | None) -> str:
    """How a live call to action opens. "💵 LIVE:" already names the engine, so
    the bracketed label is added only when it says something else."""
    tag = "" if label in (None, LIVE_LABEL) else _tag(label)
    return f"{tag}💵 LIVE:"


def _shares(quantity: Decimal) -> str:
    """Every digit the order carries. A fractional order is approved by its exact
    size in the broker's app, so the message must not round it."""
    return f"{quantity.normalize():f}"


def _order_terms(intent: OrderIntent, symbol: str) -> str:
    if intent.limit_price is not None:
        return (
            f"{intent.side.value.upper()} {symbol} {_shares(intent.quantity)} sh "
            f"LIMIT {_money(intent.limit_price)} "
            f"{'overnight' if intent.market_hours == ALL_DAY_HOURS else 'after hours'}"
        )
    return (
        f"{intent.side.value.upper()} {symbol} {_shares(intent.quantity)} sh "
        f"(~${_money(intent.notional)} @ {_money(intent.ref_price)})"
    )


def _expires(intent: OrderIntent) -> str:
    """When it lapses, with the day when that is not the day it was written."""
    lapses = intent.lapses_at
    if lapses.date() == intent.created_at.date():
        return f"{lapses:%H:%M}"
    return f"{lapses:%a %H:%M}"


def _why(intent: OrderIntent) -> str:
    """The entry strategy that wanted a buy, the exit rule that wanted a sell."""
    if intent.side == Side.SELL:
        return f"{_rule_name(intent.rule) or 'exit'} exit"
    return _strategy_name(intent.strategy)


def intent_message(row: OrderIntentRow, label: str | None = None) -> str:
    """A live engine's order, stated as an order and not as a fill: nothing has
    traded yet, and nothing will until the outbox is drained and it is approved."""
    intent = row.intent
    if intent.not_before is not None:
        # Queued for the open (SB-1964): nothing reaches the broker app tonight.
        wait = (
            f"Queued for the open: placed {intent.not_before:%a %H:%M} ET as a market "
            f"order, approve it then; expires {_expires(intent)}"
        )
    else:
        wait = (
            "Waiting for the outbox; approve in your broker app when it arrives, "
            f"expires {_expires(intent)}"
        )
    return "\n".join(
        [
            f"{_live_head(label)} {_order_terms(intent, row.instrument.symbol)} — "
            f"{_why(intent)}. {wait}",
            intent.reason,
        ]
    )


def approval_message(ack: OutboxAck, label: str | None = None) -> str:
    """The order is at the broker, held for a person. This is the message that
    person acts on, so it carries what the app will show."""
    intent = ack.intent
    return "\n".join(
        [
            f"{_live_head(label)} approve {_order_terms(intent, ack.symbol)} in your "
            f"broker app — expires {_expires(intent)} ET",
            f"{_why(intent)}: {intent.reason}",
        ]
    )


def expired_exit_messages(result: ScanResult, label: str | None = None) -> list[str]:
    """An exit lapsed with nothing placed or approved (SB-1735). The position is
    still open past the rule that said to close it — loud, one per exit."""
    return [_expired_exit(row, label) for row in result.expired_exits]


def _expired_exit(row: OrderIntentRow, label: str | None) -> str:
    symbol = _h(row.instrument.symbol)
    if is_manual_exit(row.intent.rule):
        # No scan re-issues a person's close, and a sale in the app is a fill no
        # intent asked for, which the ingest does not book (SB-1741).
        return "\n".join(
            [
                f"🚨 {_live_head(label)} manual close of {symbol} expired unapproved — "
                f"{symbol} is still held",
                f"{_order_terms(row.intent, symbol)} was never filled: {_lapse_cause(row.intent)}.",
                f"Run '{LIVE_POD} engine close {symbol}' again in session.",
            ]
        )
    return "\n".join(
        [
            f"🚨 {_live_head(label)} {_why(row.intent).upper()} EXPIRED unfilled — "
            f"{symbol} is still held",
            f"{_order_terms(row.intent, symbol)} was never filled: {_lapse_cause(row.intent)}.",
            f"Why it wanted out: {_h(row.intent.reason)}",
            "The next scan in session re-issues it. To get out now, sell in your broker "
            f"app, then ingest the fill ('{LIVE_POD} engine fills {LIVE_SNAPSHOT}').",
        ]
    )


def rejected_exit_message(ack: OutboxAck, label: str | None = None) -> str:
    """The broker refused to place a SELL (`outbox ack --error`). The position is
    still held. A rule's exit is decided again by the next scan; a manual close
    is never re-issued, so the person has to ask again (SB-1741)."""
    intent = ack.intent
    symbol = _h(ack.symbol)
    error = _h(intent.error or "no reason given")
    if is_manual_exit(intent.rule):
        return "\n".join(
            [
                f"🚨 {_live_head(label)} manual close of {symbol} was REJECTED by the broker: "
                f"{error} — run '{LIVE_POD} engine close {symbol}' again",
                f"{_order_terms(intent, symbol)} never reached the market; {symbol} is still held.",
            ]
        )
    return "\n".join(
        [
            f"🚨 {_live_head(label)} {_why(intent).upper()} of {symbol} was REJECTED by the "
            f"broker: {error}",
            f"{_order_terms(intent, symbol)} never reached the market; {symbol} is still "
            "held. The next scan in session decides the exit again.",
        ]
    )


def exit_waiting_message(waiting: WaitingExit, minutes: int, label: str | None = None) -> str:
    """A live exit still waiting after `minutes` (SB-1735). Repeated while it
    waits: the push that should have reached the person may never have."""
    symbol = _h(waiting.symbol)
    if waiting.human and waiting.status == IntentStatus.AWAITING_APPROVAL:
        # Your pick, your call (SB-2196): the phone actions, not a pod command.
        where = (
            "waiting on YOUR approval in your broker app. Approve to sell; to keep it, "
            f"decline there AND send /run {symbol} — a decline alone is cancelled and the "
            "next scan asks again"
        )
    elif waiting.status == IntentStatus.AWAITING_APPROVAL:
        where = (
            "waiting on YOUR approval in the broker app. If no request shows there, "
            f"sell by hand and ingest the fill ('{LIVE_POD} engine fills {LIVE_SNAPSHOT}')"
        )
    else:
        where = "not placed yet — check the live runner (~/Library/Logs/trd-live-runner.log)"
    lapses = waiting.lapses_at or intent_expires_at(waiting.since)
    return "\n".join(
        [
            f"🚨 {_live_head(label)} {_why_rule(waiting.rule).upper()} waiting {minutes} min — "
            f"{symbol} @ {_money(waiting.ref_price)} when decided",
            f"{where}. Lapses unfilled at {lapses:%H:%M} ET.",
            f"Why: {_h(waiting.reason)}",
        ]
    )


def _lapse_cause(intent: OrderIntent) -> str:
    if intent.approval_id:
        return "the approval lapsed unanswered"
    return "it never reached the broker"


def _why_rule(rule: str | None) -> str:
    return f"{_rule_name(rule) or 'exit'} exit"


def fill_messages(result: FillIngestResult, label: str | None = None) -> list[str]:
    """One line per fill the ingest booked, against the price the scan saw. A sell
    adds what it realized, in dollars and in R."""
    booked = {b.position_id: b for b in [*result.closed, *result.trimmed]}
    out = []
    for applied in result.applied:
        if applied.to_status != IntentStatus.FILLED or applied.price is None:
            continue
        line = (
            f"filled {applied.side.value.upper()} {applied.symbol} "
            f"{_shares(applied.quantity)} @ {_money(applied.price)}"
        )
        if applied.ref_price:
            slip = (applied.price - applied.ref_price) / applied.ref_price * 100
            line += f" (scan saw {_money(applied.ref_price)}, {float(slip):+.2f}%)"
        sold = booked.get(applied.position_id) if applied.side == Side.SELL else None
        if sold is not None and sold.pnl is not None:
            # The verdict first (SB-2336): green or red and by how much. The
            # return is on what was paid: proceeds minus the P&L.
            pnl = float(sold.pnl)
            cost = float(applied.price * applied.quantity) - pnl
            pct = pnl / cost * 100 if cost > 0 else None
            r = float(sold.r_multiple) if sold.r_multiple is not None else None
            head = f"{_tag(label)}{_win_dot(pnl)} SOLD {applied.symbol} "
            out.append(head + _result_line(pnl, pct, r) + "\n" + line)
            continue
        icon = "🛒 " if applied.side == Side.BUY else ""
        out.append(f"{_tag(label)}{icon}{line}")
    return out


def fill_alert_message(result: FillIngestResult, label: str | None = None) -> str | None:
    """Everything the ingest could not book, in one message, or None. Rejected and
    expired intents bought or sold nothing; a conflict was not applied at all."""
    problems = []
    for applied in [*result.applied, *result.expired]:
        if applied.to_status not in (IntentStatus.REJECTED, IntentStatus.EXPIRED):
            continue
        problems.append(
            f"{applied.to_status.value.upper()} {applied.side.value.upper()} {applied.symbol} "
            f"{_shares(applied.quantity)}" + (f" — {applied.note}" if applied.note else "")
        )
    problems += [f"CONFLICT — {c.message}" for c in result.conflicts]
    if not problems:
        return None
    return "\n".join(
        [
            f"{_live_head(label)} {len(problems)} order(s) not booked",
            *problems,
            "Nothing was traded on these in trd; 'trd engine intents' has the detail.",
        ]
    )


def halt_message(reason: str, label: str | None = None) -> str:
    """The engine stopped itself. Nobody chose this, so it is the one message
    that must reach a person the moment it happens."""
    return "\n".join(
        [
            f"{_live_head(label)} HALTED — the loss stop tripped",
            reason,
            f"No buy intents until '{LIVE_POD} engine resume'. Exits are still decided "
            "and recorded, but nothing is placed while halted except manual closes "
            "('engine close').",
        ]
    )


def scan_messages(result: ScanResult, label: str | None = None) -> list[str]:
    """Fills, for the channel. Closes first — an exit that freed capital explains
    the entry that follows."""
    return [close_message(f, label) for f in result.closed] + [
        open_message(f, label) for f in result.opened
    ]


def scan_alert_messages(result: ScanResult, label: str | None = None) -> list[str]:
    """A live scan's order intents, for the alert chat: each one is a call to act,
    not a report of something done."""
    return [intent_message(row, label) for row in result.intents]


# ------------------------------------------------------------- daily report

# Longest a loss list is allowed to get. Past this the tail is a count: the
# reader wants the shape of a bad day, not every line of it.
MAX_LOSS_LINES = 5

# About as long as a daily message may get. The two engines that actually ship
# come in under it with every section; past it the optional ones give way, trade
# list first and losses summary second, because scrolling past detail to find out
# whether you are up is how a daily message stops being read. Sections 1, 2 and 4
# are never trimmed: they are bounded by the number of engines, not by the day.
MAX_LINES = 42

# Lines a loss list costs before any loss is in it: the blank, the heading, the
# worst-strategy line, and "today's losses by exit".
LOSS_OVERHEAD = 4

# Symbols named inside one exit rule's tally. Past this the reader has the shape
# of it and can get the rest from the trade list below.
MAX_NAMES_PER_RULE = 3

# Trades named per engine in TODAY'S TRADES. A day engine can close ten in a
# session; the best few and the worst few are the shape of the day, and the tail
# is a count. Sorted best-first, so the cut falls in the middle where it belongs.
MAX_TRADE_LINES = 6


def _rate(value: Decimal | None) -> str | None:
    return f"{float(value):.0f}% win" if value is not None else None


def _r(value: Decimal | None) -> str:
    return f"{float(value):+.2f}R" if value is not None else "—"


def _stat_line(stat: StrategyStat) -> str:
    """A strategy and what it actually did — named, because "the best strategy
    made +0.6R" is not something anyone can act on."""
    parts = [f"{_strategy_name(stat.strategy)} {_r(stat.expectancy_r)}", f"{stat.trades} trades"]
    rate = _rate(stat.win_rate)
    if rate:
        parts.append(rate)
    return " · ".join(parts)


def _pad(engines: list[EngineDay]) -> int:
    return max((len(e.engine) for e in engines), default=5)


def _total_label(count: int) -> str | None:
    """What the combined row is called: none for one engine, "both" for two,
    "all" past that."""
    if count < 2:
        return None
    return "both" if count == 2 else "all"


def _pct(value: Decimal | None) -> str:
    """A return as a person quotes one: "+9.0%". Two decimals on a percentage
    implies a precision that a mark taken at the last stored close does not have."""
    if value is None:
        return "—"
    return f"{'+' if value >= 0 else '-'}{abs(float(value)):.1f}%"


def _money_section(
    report: DailyReport,
    live: list[EngineDay],
    total_label: str | None,
    paper_only: bool = False,
) -> list[str]:
    """The headline a person actually asked for: I put in X, it is worth Y.

    Deliberately the first block and deliberately arithmetic anyone can check —
    bankroll, plus what was made on it, as a percentage. `realized` and
    `unrealized` are still here, under the names a first-time reader can act on:
    money taken out of finished trades, and a gain on paper that can still
    evaporate. That distinction is the reason the total is never shown alone.

    When bankroll is unknown (risk sizing, where the capital committed floats),
    the block says what it does not know rather than falling back to a bare NET
    that looks like it answered the question.
    """
    rows: list[tuple[str, str, str]] = []
    total = report.bankroll
    if total is None:
        scope = "these engines size" if total_label else "this engine sizes"
        rows.append(("invested", "—", f"{scope} by risk, so there is no fixed amount in"))
        rows.append(("made so far", _signed(report.net), ""))
    else:
        scope = f"{total_label} engines" if total_label else "the engine"
        rows.append(("invested", _money(total), f"what {scope} may put to work at once"))
        rows.append(("worth now", _money(report.worth_now), ""))
        rows.append(("return", _signed(report.net), _pct(report.return_pct)))
    rows.append(("  cash booked", _signed(report.realized_all), "out of trades that are done"))
    rows.append(("  still open", _signed(report.unrealized), "on paper, not sold yet"))

    label = max(len(k) for k, _, _ in rows)
    value = max(len(v) for _, v, _ in rows)
    # "paper" only when a live engine shares the message: alone, every engine is
    # paper and the word would be noise; beside real money it is the point.
    head = "MONEY (paper)" if paper_only else "MONEY"
    lines: list[str] = [f"{head} — what went in, what it is worth"]
    for key, val, note in rows:
        line = f"  {key.ljust(label)}  {val.rjust(value)}"
        lines.append(f"{line}  {note}" if note else line)

    return lines


def _aligned(rows: list[tuple[str, str, str]]) -> list[str]:
    label = max(len(k) for k, _, _ in rows)
    value = max(len(v) for _, v, _ in rows)
    out = []
    for key, val, note in rows:
        line = f"  {key.ljust(label)}  {val.rjust(value)}"
        out.append(f"{line}  {note}" if note else line)
    return out


def _live_section(
    engine: EngineDay, divergence: list[TwinDivergence], window_days: int
) -> list[str]:
    """A live engine's own block, above everything paper.

    Real money is never summed with paper, so it is never in MONEY or a combined
    row — it is here, with what only a live engine has: the cash the broker will
    let it spend (settled vs waiting on T+1), the orders still in flight, and
    whether the kill switch is on.
    """
    rows: list[tuple[str, str, str]] = [
        ("capital", _money(engine.capital), "real money this engine trades"),
        ("worth now", _money(engine.live_worth), ""),
        ("return", _signed(engine.net), _pct(engine.live_return_pct)),
        ("  cash booked", _signed(engine.realized_all), "out of trades that are done"),
        ("  still open", _signed(engine.unrealized), "not sold yet"),
        (
            "cash",
            f"{_money(engine.cash_settled)} settled",
            f"{_money(engine.cash_unsettled)} unsettled (T+1)",
        ),
        *(
            [
                (
                    "  bridge",
                    _money(engine.cash_bridge),
                    f"spare broker cash; buying power {_money(engine.cash_buying_power)}",
                )
            ]
            if engine.cash_bridge
            else []
        ),
        (
            "orders",
            f"{engine.open_intents} open",
            f"{engine.awaiting_approval} awaiting approval",
        ),
        (
            ("state", "HALTED", engine.halt_reason or "")
            if engine.halted
            else ("state", "trading", "kill switch off")
        ),
    ]
    lines = [f"💵 LIVE (real money) — {engine.engine}", *_aligned(rows)]
    for d in divergence:
        if d.live != engine.engine:
            continue
        line = (
            f"  vs {d.twin}: closed today {d.live_closed_today} live / "
            f"{d.twin_closed_today} paper · "
        )
        if d.shared_entries and d.avg_entry_gap_pct is not None:
            line += (
                f"entry {float(d.avg_entry_gap_pct):+.2f}% vs paper fill, avg of "
                f"n={d.shared_entries} shared buy(s) ({window_days}d)"
            )
        else:
            line += f"no shared buys in {window_days}d (n=0)"
        lines.append(line)
    return lines


def _money_legs(live: list[EngineDay], budget: int) -> list[str]:
    """The same question per engine: put in, worth now, made, percent.

    Only when there is more than one — with a single engine these rows restate
    the block above them verbatim. And the first thing on the whole message to
    give way when the screen runs out: the combined block has already answered
    "am I up", which is what this section is for, and knowing which rule is
    losing money outranks knowing which engine holds it.
    """
    if len(live) < 2 or budget < len(live):
        return []
    legs = [
        (
            e.engine,
            _money(e.bankroll) if e.bankroll is not None else "—",
            _money(e.worth_now) if e.worth_now is not None else "—",
            _signed(e.net),
            _pct(e.return_pct) if e.bankroll is not None else "sized by risk",
        )
        for e in live
    ]
    name = max(len(c[0]) for c in legs)
    put = max(len(c[1]) for c in legs)
    worth = max(len(c[2]) for c in legs)
    net = max(len(c[3]) for c in legs)
    return [
        f"  {engine.ljust(name)}  {into.rjust(put)} → {out.rjust(worth)}   {made.rjust(net)}  {pct}"
        for engine, into, out, made, pct in legs
    ]


def daily_report_message(report: DailyReport) -> str:
    """The post-market report as one message worth reading on a phone.

    Order is deliberate and is the order the questions get asked: am I up, what
    is working, what is not, and what is still exposed. Money is never a net on
    its own — realized and unrealized sit beside it, because an engine up only
    on open positions is a different engine from one up on closed ones.
    """
    engines = report.engines
    width = _pad(engines)
    # The combined row's name. "both" is only true of two; a third engine
    # (swing20) made it a word that miscounted the book it summed. Counted over
    # paper engines: a live engine is never in a combined row.
    total_label = _total_label(len(report.paper))

    def row(name: str, body: str) -> str:
        return f"{name.ljust(width)}  {body}"

    lines = [f"📊 trd daily — {report.on:%a %b %-d}"]

    # Before any number, not after: a stale mark makes every figure below it
    # wrong in a way that reads as a result.
    for engine in engines:
        if engine.error:
            lines.append(f"⚠ {engine.engine}: {engine.error}")
        elif engine.marks_are_stale:
            marked = f"{engine.marked_at:%b %-d}" if engine.marked_at else "an older session"
            lines.append(f"⚠ {engine.engine} marks are stale — priced at {marked}, not today")
    if not report.market_open:
        lines.append("⚠ no session stored for this date — the market may not have opened")

    live = [e for e in engines if e.error is None]
    if not live:
        return "\n".join(lines)

    # Real money first, in its own block, and never in a total below it.
    for engine in report.live:
        lines += ["", *_live_section(engine, report.divergence, report.window_days)]
    paper = [e for e in live if not e.is_live]
    if paper:
        lines += ["", *_money_section(report, paper, total_label, paper_only=bool(report.live))]
    # Where the per-engine breakdown goes if the screen can afford it. Recorded
    # now and spliced last, because it is the lowest-priority section on the
    # message and its cost cannot be known until everything else is built.
    legs_at = len(lines)

    lines += ["", "TODAY — trades that closed on this session"]
    for engine in live:
        count = len(engine.exits_today)
        detail = f"{count} exit{'' if count == 1 else 's'}" if count else "no exits"
        lines.append(row(engine.engine, f"{_signed(engine.realized_today)} · {detail}"))
    if total_label:
        lines.append(
            row(
                total_label,
                f"{_signed(report.realized_today)} · "
                f"{report.exits_today} exit{'' if report.exits_today == 1 else 's'}",
            )
        )

    lines += [
        "",
        f"WORKING ({report.window_days}d) — best strategy by expectancy, "
        "the average R a trade of that kind returns",
    ]
    for engine in live:
        best = engine.best
        lines.append(
            row(engine.engine, _stat_line(best) if best else "not enough closed trades to say")
        )

    lines += ["", "OPEN BOOK (now)"]
    for engine in live:
        if engine.open_positions == 0:
            lines.append(row(engine.engine, "flat"))
            continue
        lines.append(
            row(
                engine.engine,
                f"{engine.open_positions} open · unrealized {_signed(engine.unrealized)} · "
                f"at risk {_money(engine.risk_at_stop)}",
            )
        )
    if total_label:
        lines.append(row(total_label, f"at risk {_money(report.risk_at_stop)}"))
    # The two terms every line above leans on, defined once at the bottom where
    # they cost a reader who already knows them a single glance.
    lines.append(
        "at risk = what the open book loses if every stop hits · "
        "1R = what one trade had at risk between its entry and its stop"
    )

    # Both optional sections are built last, sized by what is left of the screen,
    # and spliced back in above the open book so the reading order still runs
    # up/down -> working -> not working -> the trades -> exposure.
    #
    # The trade list gives way first and the losses summary second: knowing you
    # are down matters more than knowing which rule did it, which in turn matters
    # more than knowing which ticker. Sections 1, 2 and 4 are never cut.
    bad = _losses_section(report, live, row, budget=MAX_LINES - len(lines))
    trades = _trades_section(live, budget=MAX_LINES - len(lines) - len(bad))
    if bad or trades:
        insert = lines.index("OPEN BOOK (now)") - 1
        lines[insert:insert] = bad + trades
    # Last, and at an index recorded before the splice above — which lands
    # further down the list, so this one is still where it was.
    legs = _money_legs(paper, budget=MAX_LINES - len(lines))
    lines[legs_at:legs_at] = legs
    return "\n".join(lines)


def _losses_section(
    report: DailyReport,
    live: list[EngineDay],
    row: Callable[[str, str], str],
    budget: int,
) -> list[str]:
    """The worst strategy over the window, and today's losing exits by rule.

    Each loss names its `exit_reason` rather than being summed with the rest: a
    day of stops is a broken thesis, a day of session_close is a day engine that
    never got paid, and one total cannot tell them apart.

    `budget` is how many lines are left on the screen. Too few for the heading
    and one loss and the section is dropped whole — a truncated "what went
    badly" is worse than none, because it looks like the full list.
    """
    if budget < LOSS_OVERHEAD + 1:
        return []
    lines: list[str] = ["", f"NOT WORKING ({report.window_days}d)"]
    named = False
    for engine in live:
        if engine.worst is None:
            continue
        lines.append(row(engine.engine, _stat_line(engine.worst)))
        named = True
    if not named:
        lines.append("no strategy has enough closed trades to blame yet")

    losses = [(e.engine, loss) for e in live for loss in e.losses_today]
    if not losses:
        return lines
    lines.append("today's losses by exit")
    groups: dict[str, list[ExitEvent]] = {}
    for _, loss in losses:
        groups.setdefault(_rule_name(loss.rule) or "closed", []).append(loss)
    # Worst group first, and one line per rule: five stops is a different day
    # from five bells, and that is the whole reason these are not summed. The
    # symbols are not repeated here — the trade list below names every one.
    ranked = sorted(groups.items(), key=lambda kv: sum(e.pnl for e in kv[1]))
    shown = max(1, min(MAX_LOSS_LINES, budget - len(lines) - 1))
    for rule, events in ranked[:shown]:
        total = sum((e.pnl for e in events), Decimal(0))
        lines.append(f"  {rule} x{len(events)} {_signed(total)}")
    if len(ranked) > shown:
        lines.append(f"  +{len(ranked) - shown} more exit rules")
    return lines


def _held(event: ExitEvent, timeframe: str) -> str | None:
    """How long the trade was on, in the unit the engine thinks in.

    Sessions on a swing engine, because that is what its rules count and what
    "held 10 sessions and only moved +6.5%" means. Elapsed time on an intraday
    one, where the same trade is 3 bars and 19 minutes, and only one of those
    tells a reader anything.
    """
    if timeframe != DAILY:
        return _duration(event.held_for)
    if event.bars_held <= 0:
        return None
    return f"{event.bars_held} session{'' if event.bars_held == 1 else 's'}"


def _trade_line(event: ExitEvent, timeframe: str) -> str:
    """One closed trade, whole: what it made, what it paid and sold for, how long
    it was on, and which rule ended it."""
    parts = [f"{event.symbol} {_signed(event.pnl)} ({_r(event.r_multiple)})"]
    if event.entry_price is not None and event.exit_price is not None:
        parts.append(f"{_money(event.entry_price)} → {_money(event.exit_price)}")
    held = _held(event, timeframe)
    if held:
        parts.append(held)
    parts.append(_rule_name(event.rule) or "closed")
    return "  " + " · ".join(parts)


def _trades_section(live: list[EngineDay], budget: int) -> list[str]:
    """Every exit today, best first, so the win of the day is the top line.

    The count in TODAY provokes exactly one question — which trades? — and until
    this existed the answer meant filtering `engine positions --all --json` by
    date. Capped per engine because a day engine closes ten in a session, and the
    cut falls in the middle of a best-first list, which is where a reader misses
    it least.
    """
    traded = [engine for engine in live if engine.exits_today]
    if not traded:
        return []
    # The blank line, the heading, and one label per engine when there is more
    # than one to tell apart.
    overhead = 2 + (len(traded) if len(live) > 1 else 0)
    room = budget - overhead
    # Not even one trade each: a list that names one engine's day and silently
    # omits the other's is worse than no list.
    if room < len(traded):
        return []
    allotment = min(MAX_TRADE_LINES, room // len(traded))

    lines: list[str] = ["", "TODAY'S TRADES"]
    for engine in traded:
        if len(live) > 1:
            lines.append(engine.engine)
        events = engine.exits_today
        if len(events) <= allotment:
            lines += [_trade_line(e, engine.timeframe) for e in events]
            continue
        # Both ends, not the top: the list is sorted best-first, so taking a
        # prefix would hide every loser behind "+5 more" — and "what went badly"
        # is half of what the report is for. The elision costs a line, so it
        # comes out of the allotment rather than on top of it.
        head = max(1, (allotment - 1) - (allotment - 1) // 2)
        tail = (allotment - 1) - head
        lines += [_trade_line(e, engine.timeframe) for e in events[:head]]
        lines.append(f"  +{len(events) - head - tail} more")
        if tail:
            lines += [_trade_line(e, engine.timeframe) for e in events[-tail:]]
    return lines


# ------------------------------------------------------------ live report
#
# Real money, read on a phone, once a day. Sent with Telegram's HTML parse mode
# (the only message that is): bold for the verdict and the symbols, italics for
# the detail, and every piece of text that came from data goes through
# `escape` — an unescaped `<` rejects the whole message, which is the reason
# every other message is plain text.

# How the day is called, as a percentage of what the account was worth at the
# previous close. Below FLAT either way is noise on a $100 book. The headline
# is the money and nothing else: a stop taken today is named on the line under
# it, whatever the headline, but it never overrides the total — a stop on a
# +15% day once headlined BAD DAY, which nobody can read as true (SB-1738).
LIVE_FLAT_PCT = Decimal("0.25")
LIVE_BIG_PCT = Decimal("1.5")


def _h(value: object) -> str:
    return escape(str(value), quote=False)


def _lusd(value: Decimal | None, signed: bool = True) -> str:
    """'+$1.23' / '-$0.17'."""
    if value is None:
        return "—"
    if not signed:
        return f"${float(value):,.2f}"
    sign = "+" if value >= 0 else "-"
    return f"{sign}${abs(float(value)):,.2f}"


def _lpc(value: Decimal | None) -> str:
    if value is None:
        return "—"
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(float(value)):.1f}%"


def _dot(value: Decimal | None) -> str:
    if value is None:
        return "⚪"
    return "🟢" if value > 0 else "🔴" if value < 0 else "⚪"


def _verdict(report: LiveReport) -> list[str]:
    """The first thing read: was today good or bad, in one line that cannot be
    misread, then the line that says why."""
    change, pct = report.today_change, report.today_change_pct
    stopped = [c for c in report.closed_today if c.trade.rule == "stop"]
    if change is None or pct is None:
        return ["⚠️ <b>Can't score today</b> — prices aren't today's yet."]
    money = f"{_lusd(change)} ({_lpc(pct)})"
    movers = [p for p in report.positions if p.day_change is not None]
    green = sum(1 for p in movers if p.day_change and p.day_change > 0)
    breadth = (
        f"{green} of {len(movers)} positions finished green."
        if movers
        else "No open positions — today was the trades that closed."
    )
    if pct <= -LIVE_BIG_PCT:
        head, why = f"🩸 <b>BAD DAY  {money}</b>", breadth
    elif pct <= -LIVE_FLAT_PCT:
        head, why = f"🔴 <b>DOWN DAY  {money}</b>", breadth
    elif pct < LIVE_FLAT_PCT:
        head = f"⚪ <b>FLAT DAY  {money}</b>"
        why = "Basically unchanged — nothing to see, which is fine."
    elif pct < LIVE_BIG_PCT:
        head, why = f"🟢 <b>GOOD DAY  {money}</b>", f"{breadth} Nice. 💪"
    else:
        head = f"🚀 <b>GREAT DAY  {money}</b> 🚀"
        why = f"{breadth} The book is working. 🔥"
    if stopped:
        # Said whatever the headline: a stop is the outcome the plan exists to
        # keep rare, so it is never left for the Today section to mention.
        why = (
            "Stopped out of "
            + ", ".join(f"<b>{_h(c.trade.symbol)}</b> ({_r(c.trade.r_multiple)})" for c in stopped)
            + "."
        )
    return [head, why]


def _live_position_lines(p: LivePosition) -> list[str]:
    """Two lines a position: how it did, then where it gets out."""
    held = "new today" if p.opened_today else f"day {p.sessions_held + 1}"
    today = _lpc(p.day_change_pct) if p.day_change is not None else "—"
    head = (
        f"{_dot(p.unrealized)} <b>{_h(p.symbol)}</b>  {today} today · "
        f"{_lusd(p.unrealized)} ({_r(p.r_now)})"
    )
    stop = f"{_money(p.stop_in_force)}{'↑' if p.trailing else ''}"
    detail = (
        f"     <i>{_money(p.entry_price)} → {_money(p.mark)} · stop {stop} "
        f"({_distance(p.stop_distance_pct, 'away', 'THROUGH by')}) · "
        f"target {_money(p.target)} · {held}</i>"
    )
    return [head, detail]


def _distance(value: Decimal | None, ahead: str, crossed: str) -> str:
    """How far the mark is from a level, in words that cannot be misread: "7.3%
    away" for a stop still ahead, "THROUGH by 0.4%" for one already crossed
    between scans — a signed percentage leaves the reader to work out which."""
    if value is None:
        return "—"
    if value >= 0:
        return f"{float(value):.1f}% {ahead}"
    return f"{crossed} {abs(float(value)):.1f}%"


def _cents_down(value: Decimal) -> str:
    """Buying power floored to the cent. $19.9993 is not $20.00 — rounding it up
    printed a full wallet over a slot it could not fill (SB-1628)."""
    return f"${value.quantize(Decimal('0.01'), rounding=ROUND_DOWN):,.2f}"


def _cash_lines(day: EngineDay) -> list[str]:
    """The live engine's cash, the same figures `trd engine cash` prints (SB-1628).

    Leads with what an entry may spend. With a bridge (SB-1445) settled cash can
    read below zero while spare broker cash fronts the sales still settling, so
    the bridge and how much of it is in use are named. A free slot buying power
    cannot fill is said outright, with what lifts it.
    """
    if day.cash_settled is None:
        return []
    power = day.cash_buying_power if day.cash_buying_power is not None else day.cash_settled
    lines = [f"💵 <b>Buying power {_cents_down(power)}</b>"]
    parts = [f"capital {_lusd(day.capital, signed=False)}", f"settled {_lusd(day.cash_settled)}"]
    unsettled = f"unsettled {_lusd(day.cash_unsettled, signed=False)}"
    if day.cash_unsettled and day.cash_next_settle is not None:
        nxt = (
            f"{_lusd(day.cash_next_amount, signed=False)} settles {day.cash_next_settle:%a %b %-d}"
        )
        unsettled += f" ({nxt})"
    parts.append(unsettled)
    if day.cash_bridge:
        parts.append(
            f"bridge {_lusd(day.cash_bridge, signed=False)} "
            f"({_lusd(day.cash_bridged or Decimal(0), signed=False)} in use)"
        )
    lines.append("<i>" + " · ".join(parts) + "</i>")
    if day.cash_block is not None:
        lines.append(f"⚠️ <b>{_h(day.cash_block.line())}</b>")
    if day.cash_refused_today:
        names = ", ".join(
            f"{_h(r.symbol)} ({_h(r.strategy)} {r.score:.2f})" for r in day.cash_refused_today[:5]
        )
        more = len(day.cash_refused_today) - 5
        lines.append(
            f"<i>Passed over for cash today: {names}"
            + (f" +{more} more" if more > 0 else "")
            + "</i>"
        )
    return lines


def cash_alert_message(result: ScanResult, label: str | None = None) -> str | None:
    """A live scan refused a signal it ranked because settled cash could not pay,
    with a slot free (SB-1628). Sent once a session, to the alert chat: an empty
    slot and a green watchlist otherwise read as 'nothing to buy'."""
    if not result.cash_alert or not result.cash_refused:
        return None
    top = result.cash_refused[0]
    names = ", ".join(
        f"{_h(r.symbol)} ({_h(r.strategy)} {r.score:.2f})" for r in result.cash_refused[:5]
    )
    lines = [
        f"{_live_head(label)} slot free, cash short",
        f"Buying power {_cents_down(top.buying_power)} — ${top.short:,.2f} short of a "
        f"${top.cost:,.2f} entry.",
        f"Passed over: {names}",
    ]
    if top.settles_on is not None:
        lines.append(
            f"{_lusd(top.settles_amount, signed=False)} settles {top.settles_on:%a %b %-d}; "
            f"the slot refills then. Adding capital ('{LIVE_POD} engine cash --set') fills "
            "it sooner."
        )
    else:
        lines.append("Nothing pending settlement — only more capital refills it.")
    return "\n".join(lines)


def live_report_message(report: LiveReport, label: str | None = None) -> str:
    """The live engine's post-market message, as Telegram HTML.

    Warnings first — a stale mark or a halt makes every number below it read
    differently — then the verdict on the day, the account, every position best
    first, and what the session did.
    """
    day = report.day
    tag = "" if label in (None, LIVE_LABEL) else f" [{_h(label)}]"
    lines = [f"💵 <b>trd LIVE{tag}</b> · {report.on:%a %b %-d}", ""]

    if day.halted:
        lines.append(f"⛔ <b>HALTED</b> — {_h(day.halt_reason or 'kill switch on')}; no new buys")
    if day.marks_are_stale:
        marked = f"{day.marked_at:%b %-d}" if day.marked_at else "an older session"
        lines.append(f"⚠️ marks are stale — priced at {marked}, not today")
    if not report.market_open:
        lines.append("⚠️ no session stored for this date — the market may not have opened")
        return "\n".join(lines)

    lines += _verdict(report)
    if report.temperature is not None:
        lines.append(f"<i>Market: {_h(report.temperature.line())}</i>")

    lines += [
        "",
        f"💰 Worth <b>{_lusd(day.live_worth, signed=False)}</b> — "
        f"{'up' if (day.net or 0) >= 0 else 'down'} {_lusd(abs(day.net), signed=False)} "
        f"({_lpc(day.live_return_pct)}) on the {_lusd(day.capital, signed=False)} you started with",
        f"<i>{_lusd(day.realized_all)} locked in from sold trades · "
        f"{_lusd(day.unrealized)} on positions still open</i>",
    ]
    lines += _cash_lines(day)
    if day.open_intents or day.awaiting_approval:
        lines.append(
            f"📨 {day.open_intents} order(s) open · "
            f"{day.awaiting_approval} waiting on your approval"
        )

    lines += ["", f"📊 <b>Positions</b> ({len(report.positions)})"]
    if not report.positions:
        lines.append("Flat — all cash.")
    for position in report.positions:
        lines += _live_position_lines(position)
    movers = [p for p in report.positions if p.day_change_pct is not None]
    if len(movers) >= 2:
        best = max(movers, key=lambda p: p.day_change_pct or 0)
        worst = min(movers, key=lambda p: p.day_change_pct or 0)
        lines.append(
            f"🏆 {_h(best.symbol)} {_lpc(best.day_change_pct)}   "
            f"😬 {_h(worst.symbol)} {_lpc(worst.day_change_pct)}"
        )
    if report.positions:
        lines.append(f"🛡 At risk if every stop hits: {_lusd(day.risk_at_stop, signed=False)}")

    activity: list[str] = []
    if report.opened_today:
        spent = sum((o.quantity * o.entry_price for o in report.opened_today), Decimal(0))
        names = ", ".join(_h(o.symbol) for o in report.opened_today)
        activity.append(f"🛒 Bought {names} — {_lusd(spent, signed=False)} put to work")
    for c in report.closed_today:
        t = c.trade
        icon = "✅" if t.pnl > 0 else "❌"
        activity.append(
            f"{icon} Sold <b>{_h(t.symbol)}</b> {_lusd(t.pnl)} ({_r(t.r_multiple)}) · "
            f"{_h(_rule_name(t.rule) or 'closed')}"
        )
    for u in report.unfilled_today:
        why = f" — {_h(u.error)}" if u.error else ""
        activity.append(
            f"⚠️ {u.status.value} {u.side.value.upper()} {_h(u.symbol)} "
            f"{_shares(u.quantity)} sh{why}"
        )
    lines += ["", "📝 <b>Today</b>"]
    lines += activity or ["No fills, no exits."]

    if report.record is not None:
        lines += ["", *win_loss_lines(report.record)]

    lines += [
        "",
        "<i>R: each trade risks 1R (entry to stop). +1R = made what it risked, "
        "-1R = stop hit. ↑ = stop has moved up to lock in gains.</i>",
    ]
    return "\n".join(lines)


_RECORD_ROWS = ((ENGINE, "🤖 Engine"), (HUMAN, "🧑 Human"), (BY_HAND, "✋ By hand"))


def _tally(t: Tally) -> str:
    if not t.trades:
        return "—"
    text = f"{t.wins}W {t.losses}L"
    if t.scratches:
        text += f" {t.scratches}S"
    return text


def win_loss_lines(record: WinLoss) -> list[str]:
    """The W/L block (SB-2197): each bucket today and since the first close."""
    lines: list[str] = []
    money = record.money
    if money is not None:
        icon = "🟢" if money.change > 0 else ("🔴" if money.change < 0 else "⚪")
        word = "UP" if money.change > 0 else ("DOWN" if money.change < 0 else "FLAT")
        lines.append(
            f"{icon} <b>{word} {_lusd(money.change)} ({_lpc(money.change_pct)})</b> since live "
            f"{money.started:%b %-d} — {_lusd(money.worth, signed=False)} on "
            f"{_lusd(money.capital, signed=False)} capital"
        )
    since = f"{record.since:%b %-d}" if record.since else "start"
    lines.append(f"🏁 <b>Wins vs losses</b> · today | since {since}")
    rows = [*_RECORD_ROWS, ("total", "Σ All")]
    for key, name in rows:
        bucket = record.total if key == "total" else record.buckets[key]
        if not bucket.all.trades:
            continue
        rate = f" ({bucket.all.win_rate}%)" if bucket.all.win_rate is not None else ""
        streak = f" · {bucket.all.streak}" if bucket.all.streak else ""
        if bucket.all.best_win_run:
            streak += f" (best W{bucket.all.best_win_run})"
        lines.append(
            f"{name}: {_tally(bucket.today)} | {_tally(bucket.all)}{rate} · "
            f"{_lusd(bucket.all.net)}{streak}"
        )
    if lines[-1].startswith("🏁"):
        lines.append("No closed trades yet.")
    elif record.best_green_days:
        record_day = " — your best run" if record.green_days == record.best_green_days > 1 else ""
        lines.append(
            f"📅 Green days: {record.green_days} in a row (best {record.best_green_days})"
            f"{record_day}"
        )
    lines.append(
        "<i>Win = closed above $0, loss = below, S = scratch at $0. Streak = the run "
        "the newest trades are on; best = the longest ever. Green day = a day whose "
        "closed trades added up above $0. By hand = engine trades you closed "
        "yourself.</i>"
    )
    return lines


def win_loss_message(record: WinLoss, label: str | None = None) -> str:
    """/record (SB-2197): the W/L block on its own."""
    return "\n".join([f"{_live_head(label)} {record.on:%a %b %-d}", "", *win_loss_lines(record)])


_STREAK_NAMES = {**dict(_RECORD_ROWS), "total": "Σ All trades"}


def _wins_word(n: int) -> str:
    return f"{n} straight win{'s' if n != 1 else ''}"


def streak_message(moments: list[StreakMoment], label: str | None = None) -> str:
    """Streak alerts (SB-2198): one message for whatever changed this check."""
    lines = [f"{_live_head(label)} 🔥 Streaks", ""]
    for m in moments:
        name = _STREAK_NAMES.get(m.bucket, m.bucket)
        if m.kind == MomentKind.NEW_BEST:
            lines.append(f"🏆 {name}: new record — {_wins_word(m.run)}")
        elif m.kind == MomentKind.MILESTONE:
            lines.append(f"🔥 {name}: {_wins_word(m.run)}")
        elif m.kind == MomentKind.ENDED:
            lines.append(f"🧊 {name}: win streak ended at {m.run} — {_lusd(m.net)} over the run")
        else:
            lines.append(f"📅 Green days: new record — {m.run} in a row")
    lines.append("")
    lines.append(
        "<i>Display only: nothing that trades reads a streak. /record has the full tally.</i>"
    )
    return "\n".join(lines)


def strip_html(text: str) -> str:
    """The same message for a terminal: tags dropped, entities restored."""
    return unescape(re.sub(r"</?[a-z]+>", "", text))


# ---------------------------------------------------------------- the review

# Telegram rejects a message over 4096 characters outright — the whole thing,
# not the tail. A review with six findings and their rationales can get there,
# so the message is built to a budget and says when it was cut.
REVIEW_MESSAGE_BUDGET = 3900
REVIEW_MAX_FINDINGS = 6
REVIEW_MAX_WATCH = 4
# Trades described in words, per engine. Ten closed trades is a normal day on
# the day engine and three sentences each would eat the whole budget before the
# findings get a line — so the biggest winner and the biggest loser are shown by
# default and the rest stay in `trd engine review`. Sorted by R already, which
# is why taking from both ends works.
REVIEW_MAX_TRADES = 4


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _ends(trades: list, keep: int) -> list:
    """The best and worst of a list already sorted best-first, in order.

    A day's trades described in full is a wall of text on a phone. The two ends
    are the two a reader actually wants — the win of the day and the one that
    hurt — and the middle is where the ordinary trades live.
    """
    if len(trades) <= keep:
        return trades
    head = (keep + 1) // 2
    return trades[:head] + trades[len(trades) - (keep - head) :]


def _verdict_section(pack: EnginePack) -> list[str]:
    """Each trade in two sentences: what the buy found, what the exit kept.

    Plain English on purpose and in the message rather than only in the terminal:
    this is the half of the review that answers "was that a good buy", and a
    reader on a phone should not have to open a laptop to get it.
    """
    shown = _ends(pack.trades, REVIEW_MAX_TRADES)
    if not shown:
        return []
    lines = ["", f"{pack.engine.upper()} — TRADE BY TRADE"]
    for trade in shown:
        rule = f" · {trade.rule_name}" if trade.rule_name else ""
        lines.append(f"{trade.symbol} {_signed(trade.pnl)} ({_r(trade.r_multiple)}){rule}")
        verdict = trade.verdict
        if verdict is None:
            lines.append("  not measured yet")
            continue
        lines.append(f"  Buy {verdict.entry.value} — {_clip(verdict.entry_note, 150)}")
        lines.append(f"  Exit {verdict.exit.value} — {_clip(verdict.exit_note, 150)}")
    hidden = len(pack.trades) - len(shown)
    if hidden:
        lines.append(f"  +{hidden} more in trd engine review")
    return lines


def review_message(result: ReviewResult, packs: list[EnginePack], judged: Any | None = None) -> str:
    """The nightly decision review as one message worth reading on a phone.

    The arithmetic first and the model's read below it, visually separate, the
    same order the terminal prints them: what a detector computed and what a
    model concluded are different kinds of claim, and a reader has to be able
    to tell which is which at a glance. `judged` is the agent's `AiReviewRun`,
    typed loosely here on purpose — this module must import nothing from
    `trd.agents`, which lives behind an optional extra.

    "Nothing conclusive" is written out as a real answer. It is the expected one
    on most days, and a message that looked broken on a quiet day would train
    its reader to ignore the day it says something.
    """
    lines = [f"🔍 trd review — {result.on:%a %b %-d}"]
    width = max((len(p.engine) for p in packs), default=0)
    for pack in packs:
        day = pack.day
        lines.append(
            f"{pack.engine.ljust(width)}  {pack.config.timeframe} · {len(pack.trades)} closed, "
            f"{len(pack.signals)} signals · {_signed(day.realized_today)}"
        )
    for caveat in result.caveats:
        if "stale" in caveat or "no outcome measured" in caveat:
            lines.append(f"⚠ {_clip(caveat, 160)}")

    for pack in packs:
        lines += _verdict_section(pack)

    findings = result.findings
    if findings:
        hyp = result.hypotheses
        head = f"{len(findings)} finding{'' if len(findings) == 1 else 's'}"
        if hyp:
            head += f", {hyp} of them hypotheses"
        lines += ["", f"ARITHMETIC — {head}"]
        for finding in findings[:REVIEW_MAX_FINDINGS]:
            label = "HYPOTHESIS" if finding.hypothesis else "FINDING"
            lines.append(
                f"{label} {finding.engine}/{finding.subject} · {_clip(finding.headline, 120)} "
                f"(n={finding.n} over {finding.window_days}d)"
            )
            if finding.evidence:
                evidence = " · ".join(f"{k} {v}" for k, v in finding.evidence.items())
                lines.append(f"  {_clip(evidence, 140)}")
        if len(findings) > REVIEW_MAX_FINDINGS:
            lines.append(f"  … and {len(findings) - REVIEW_MAX_FINDINGS} more in trd engine review")
    else:
        lines += ["", "ARITHMETIC — nothing conclusive today"]

    if judged is not None:
        review = judged.review
        usage = judged.usage
        cost = getattr(usage, "cost_usd", None)
        tag = usage.model + (f" · ${float(cost):.2f}" if cost is not None else "")
        lines += ["", f"THE MODEL'S READ ({tag})", _clip(review.summary, 600)]
        if review.nothing_conclusive and not review.findings:
            lines.append("Nothing conclusive today.")
        for finding in review.findings[:REVIEW_MAX_FINDINGS]:
            label = "HYPOTHESIS" if finding.hypothesis else "FINDING"
            lines.append(
                f"{label} {_clip(finding.headline, 200)} — {finding.engine} · "
                f"{finding.scope}: {_clip(finding.subject, 40)} · n={finding.trades}"
            )
            if finding.rests_on:
                lines.append(f"  rests on: {_clip(' · '.join(finding.rests_on), 200)}")
            lines.append(f"  test: {_clip(finding.test, 160)}")
        if review.watch_next:
            lines += ["", "WATCH NEXT"]
            lines += [f" · {_clip(w, 200)}" for w in review.watch_next[:REVIEW_MAX_WATCH]]

    text = "\n".join(lines)
    if len(text) > REVIEW_MESSAGE_BUDGET:
        text = (
            text[: REVIEW_MESSAGE_BUDGET - 40].rstrip()
            + "\n… cut; the rest is in trd engine review"
        )
    return text


# ------------------------------------------------------- nightly close (SB-2340)

_TREND_ICON = {"UPTREND": "🟢", "RECOVERING": "🟡", "PULLBACK": "🟡", "DOWNTREND": "🔴"}
_VIX_ICON = {"calm": "😌", "normal": "😐", "nervous": "😟", "fearful": "😱"}
_BREADTH_ICON = {"broad": "📈", "mixed": "↔️", "narrow": "📉"}
DIGEST_FINDING_CHARS = 220


def _one(value: Decimal | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    return f"{value:+.1f}" if signed else f"{value:.1f}"


def market_read_lines(read: MarketRead) -> list[str]:
    """The market at the close in three or four lines. Every word is a fixed
    threshold on a number printed beside it; none of it is a forecast."""
    if read.as_of is None or read.spy_close is None:
        return ["📊 Market: no S&P 500 bars stored"]
    lines = []
    trend = read.trend or "TREND UNKNOWN"
    day = f" {read.spy_day_pct:+.2f}%" if read.spy_day_pct is not None else ""
    lines.append(
        f"{_TREND_ICON.get(read.trend or '', '⚪')} S&P 500 {trend} · {read.spy_close:.2f}{day}"
    )
    where = [f"50-day {_one(read.spy_vs_50_pct)}%", f"200-day {_one(read.spy_vs_200_pct)}%"]
    if read.spy_off_high_pct is not None:
        where.append(f"{abs(read.spy_off_high_pct):.1f}% off the high")
    meaning = TREND_MEANING.get(read.trend or "")
    lines.append(f"   {meaning + ': ' if meaning else ''}{' · '.join(where)}")
    if read.vix is not None and read.vix_mood is not None:
        change = f" · {_one(read.vix_change)} in 5 days" if read.vix_change is not None else ""
        lines.append(
            f"{_VIX_ICON[read.vix_mood]} VIX {_one(read.vix, signed=False)} {read.vix_mood}{change}"
        )
    if read.breadth is not None:
        lines.append(
            f"{_BREADTH_ICON[read.breadth]} Breadth {read.breadth}: {read.above_50_pct}% of "
            f"{read.names} names above their 50-day · {read.up_today_pct}% up today"
        )
    if read.pulled_back:
        on = f": {', '.join(read.bounce_on)}" if read.bounce_on else ""
        lines.append(f"🔎 Bounce signals {len(read.bounce_on)} of {read.bounce_known} on{on}")
    return lines


def _digest_finding(result: ReviewResult, judged: Any | None) -> str:
    """The one finding worth a line: the model's first FINDING, else the
    arithmetic's first non-hypothesis, else the honest 'nothing conclusive'."""
    if judged is not None:
        for finding in judged.review.findings:
            if not finding.hypothesis:
                return f"⚠ {_clip(finding.headline, DIGEST_FINDING_CHARS)} (n={finding.trades})"
    for finding in result.findings:
        if not finding.hypothesis:
            return f"⚠ {_clip(finding.headline, DIGEST_FINDING_CHARS)} (n={finding.n})"
    return "Nothing conclusive in the review today."


def close_digest_message(
    result: ReviewResult,
    packs: list[EnginePack],
    judged: Any | None = None,
    market: MarketRead | None = None,
) -> str:
    """The nightly message (SB-2340): the market first, the engines second, in
    under a dozen lines. The full review stays in 'trd engine review'."""
    lines = [f"📊 Close · {result.on:%a %b %-d}"]
    if market is not None:
        lines += ["", *market_read_lines(market)]
    parts = []
    for pack in packs:
        closed = [t for t in pack.trades if t.pnl is not None]
        if not closed:
            parts.append(f"{pack.engine} no closes")
            continue
        won = sum(1 for t in closed if t.pnl is not None and t.pnl > 0)
        parts.append(
            f"{pack.engine} {won}W {len(closed) - won}L {_signed(pack.day.realized_today)}"
        )
    lines += ["", "🔍 Engines today", " · ".join(parts) or "no engine read"]
    lines.append(_digest_finding(result, judged))
    lines.append("More: trd engine review")
    return "\n".join(lines)


# ------------------------------------------------------------ allocation plan

# The day's verdict, as a share of what the account was worth at the prior
# close. The account is mostly cash while a staged plan deploys, so these are
# deliberately the live engine's thresholds rather than a market's.
ALLOC_FLAT_PCT = Decimal("0.25")
ALLOC_BIG_PCT = Decimal("1.5")
# Within this many percentage points of the S&P 500 today is "in line": a tenth
# of a point is a rounding difference between two ways of pricing the close.
ALLOC_IN_LINE_PP = Decimal("0.1")
# Above this share in cash, the whole-account return is mostly the cash, and the
# scoreboard says so.
ALLOC_CASH_NOTE_PCT = Decimal(20)
# Under a dollar apart is level, not ahead.
ALLOC_LEVEL_USD = Decimal(1)
# A stated cash yield older than this is said to be stale: a money-market rate
# moves with the Fed, and a month-old figure quoted as current would mislead.
ALLOC_YIELD_STALE_DAYS = 35
# "In line" / "level": a heavy minus sign, named so it is not read as a hyphen.
ALLOC_LEVEL_ICON = "\N{HEAVY MINUS SIGN}"


def _usd(value: Decimal | None, cents: bool = False) -> str:
    if value is None:
        return "—"
    return f"${value:,.2f}" if cents else f"${value:,.0f}"


def _apc(value: Decimal | None) -> str:
    """'+0.24%' — two places: an IRA's day is often a fraction of a percent."""
    if value is None:
        return "—"
    rounded = round(float(value), 2)  # so a -0.001% reads +0.00%, not -0.00%
    return f"{'+' if rounded >= 0 else '-'}{abs(rounded):.2f}%"


def _alloc_verdict(report: AllocReport) -> str:
    """The day in one line. How it compares with the S&P 500 is the next
    section's job, so it is said once."""
    change, pct = report.view.day_change, report.account.today_pct
    if change is None or pct is None:
        return "⚠️ <b>Can't score today</b> — a holding has no previous close."
    money = f"{_lusd(change)} ({_apc(pct)})"
    if pct <= -ALLOC_BIG_PCT:
        return f"🩸 <b>BAD DAY  {money}</b>"
    if pct <= -ALLOC_FLAT_PCT:
        return f"🔴 <b>DOWN DAY  {money}</b>"
    if pct < ALLOC_FLAT_PCT:
        return f"⚪ <b>FLAT DAY  {money}</b>"
    if pct < ALLOC_BIG_PCT:
        return f"🟢 <b>GOOD DAY  {money}</b>"
    return f"🚀 <b>GREAT DAY  {money}</b> 🚀"


def _spy(report: AllocReport) -> BenchmarkScore | None:
    return next((b for b in report.benchmarks if b.symbol == BENCHMARK), None)


def _compare(report: AllocReport) -> tuple[list[str], bool]:
    """How the money in funds compares with the same dollars in the S&P 500,
    today and since the first deposit, then the other markets today. Each line
    needs every number it states: a missing one drops the line, never prints a
    half-comparison. The second value says whether 'pts' was used."""
    spy = _spy(report)
    groups: list[list[str]] = []
    used_pts = False
    if spy is not None:
        sp = _h(spy.short)
        mine, theirs = report.invested.today_pct, spy.invested.today_pct
        if mine is not None and theirs is not None:
            # From the two figures as printed, so the line's subtraction checks
            # out on the phone (-0.26 vs -0.52 is 0.26 better, not 0.27).
            gap = round(mine, 2) - round(theirs, 2)
            if abs(gap) < ALLOC_IN_LINE_PP:
                verdict = f"{ALLOC_LEVEL_ICON} in line with the S&amp;P"
            else:
                word = "better" if gap > 0 else "worse"
                verdict = f"{'✅' if gap > 0 else '⚠️'} {abs(gap):.2f} pts {word} than the S&amp;P"
                used_pts = True
            groups.append([f"Today: your funds {_apc(mine)} vs {sp} {_apc(theirs)}", verdict])
        mine, theirs = report.invested.return_pct, spy.invested.return_pct
        if mine is not None and theirs is not None:
            when = f" ({report.funded_on:%b %-d})" if report.funded_on else ""
            group = [f"Since you started{when}: your funds {_apc(mine)} vs {sp} {_apc(theirs)}"]
            ours, same = report.invested.value, spy.invested.value
            if ours is not None and same is not None and report.invested.base:
                diff = ours - same
                whom = "the same money in the S&amp;P"
                if abs(diff) < ALLOC_LEVEL_USD:
                    group.append(f"{ALLOC_LEVEL_ICON} level with {whom}")
                elif diff > 0:
                    group.append(f"✅ {_usd(diff)} ahead of {whom}")
                else:
                    group.append(f"⚠️ {_usd(-diff)} behind {whom}")
            groups.append(group)
    others = [b for b in report.benchmarks if b.symbol not in (None, BENCHMARK)]
    if any(b.invested.today_pct is not None for b in others):
        groups.append(
            [
                "Other markets today: "
                + " · ".join(f"{_h(b.short)} {_apc(b.invested.today_pct)}" for b in others)
            ]
        )
    lines: list[str] = []
    for group in groups:
        lines += ([""] if lines else []) + group
    return lines, used_pts


def _fund_line(f: FundScore) -> str:
    icon = "🚀" if f.paced else _dot(f.gain)
    if f.value is None:
        return f"{icon} <b>{_h(f.symbol)}</b> no price"
    weight = ""
    if f.weight_pct is not None:
        weight = " (&lt;1%)" if 0 < f.weight_pct < 1 else f" ({float(f.weight_pct):.0f}%)"
    return (
        f"{icon} <b>{_h(f.symbol)}</b> {_apc(f.gain_pct)} · today {_apc(f.today_pct)} · "
        f"{_usd(f.value)}{weight}"
    )


def alloc_report_message(report: AllocReport) -> str:
    """The daily performance message for an allocation plan, as Telegram HTML
    (SB-1384, SB-1390, SB-1416).

    Read on a phone by someone who wants to know, at a glance, whether the money
    is all right: warnings first, then the day's verdict, what it is worth, how
    it compares with the market, which funds are doing best, and what the plan
    wants next. Every comparison is the same dollars on the same days, and says
    which base — the whole account (cash and all) or the money in funds. A value
    built on a missing price is never printed; it says it is unknown instead.
    """
    view, today = report.view, report.today
    plan = view.plan
    lines = [f"📈 <b>{_h(plan.name)}</b> · {today:%a %b %-d}", ""]
    glossary: list[str] = []

    if view.unpriced:
        lines.append(f"⚠️ no price for {_h(', '.join(view.unpriced))} — worth unknown")
    if view.stale:
        lines.append(f"⚠️ stale prices: {_h(', '.join(view.stale))} — last known, not live")
    if view.unpriced or view.stale:
        lines.append("")

    lines.append(_alloc_verdict(report))

    # --- the money
    lines.append("")
    total = view.total_value
    if total is None:
        lines.append("💰 Worth unknown")
    elif view.gain is not None:
        lines.append(
            f"💰 Worth <b>{_usd(total, cents=True)}</b> — "
            f"{'up' if view.gain >= 0 else 'down'} {_usd(abs(view.gain), cents=True)} "
            f"({_apc(view.simple_return_pct)}) since funding on "
            f"{_usd(view.cash.net_deposits)} deposited (simple)"
        )
        glossary.append("simple = gain ÷ money put in, not annualised")
    else:
        lines.append(f"💰 Worth <b>{_usd(total, cents=True)}</b>")
    if view.xirr is not None:
        lines.append(f"📐 Annualised (XIRR): {view.xirr * 100:+.2f}%")
        glossary.append("XIRR = the yearly rate that turns your deposits into today's worth")

    # --- how you compare
    cy = plan.cash_yield
    if total is not None and report.benchmarks:
        compare, used_pts = _compare(report)
        if compare:
            lines += ["", "📏 <b>How you compare</b>", *compare]
        if used_pts:
            glossary.insert(0, "pts = percentage points")
        cash_pct = report.cash_pct
        if cash_pct is not None and cash_pct > ALLOC_CASH_NOTE_PCT:
            lines.append(
                f"<i>{float(cash_pct):.0f}% is cash by plan, earning {cy.yield_pct:.2f}% in "
                "a money market fund while it waits.</i>"
                if cy is not None
                else f"<i>{float(cash_pct):.0f}% is cash by plan — the whole account lags in "
                "up markets and cushions in down ones.</i>"
            )

    # --- the funds
    if report.funds:
        held = view.holdings_value
        share = f" ({float(held / total * 100):.0f}%)" if held and total else ""
        lines += ["", f"📊 <b>Funds</b> · {_usd(held)} invested{share}"]
        lines += [_fund_line(f) for f in report.funds]
        movers = [f for f in report.funds if f.today_pct is not None]
        if len(movers) >= 2:
            best = max(movers, key=lambda f: f.today_pct or 0)
            worst = min(movers, key=lambda f: f.today_pct or 0)
            lines.append(
                f"🏆 {_h(best.symbol)} {_apc(best.today_pct)} today   "
                f"😬 {_h(worst.symbol)} {_apc(worst.today_pct)}"
            )

    # --- cash and the plan
    cash = view.cash.cash
    share = f" ({float(cash / total * 100):.0f}%)" if total else ""
    lines += ["", f"💵 Cash {_usd(cash)}{share}"]
    names = ", ".join(p.symbol for p in view.paced)
    if cy is not None:
        # Phone-short lines: the yield takes the header, the rest go under it.
        # Never the stored fund: a core money-market ticker names the brokerage,
        # and Telegram never says where money is held (SB-1421).
        lines[-1] += (
            f" — working in a money market fund at {cy.yield_pct:.2f}% ≈ "
            f"<b>+{_usd(view.cash_monthly_interest)}/mo</b>"
        )
        if view.reserved_cash:
            lines.append(f"   {_usd(view.reserved_cash)} set aside for {_h(names)}")
        if view.cash_interest_earned:
            lines.append(f"   earned so far {_lusd(view.cash_interest_earned)}")
        if (today - cy.as_of).days > ALLOC_YIELD_STALE_DAYS:
            lines.append(f"   rate as of {cy.as_of:%b %-d} — update: trd alloc edit --cash-yield N")
    elif view.reserved_cash:
        lines[-1] += f" · {_usd(view.reserved_cash)} set aside for {_h(names)}"
    off = [r for r in view.rows if r.action in ("underweight", "overweight")]
    if off:
        lines.append(
            f"⚠️ Off target (±{plan.drift_threshold.normalize():f} pts): "
            + ", ".join(f"{_h(r.symbol)} {r.drift_pp:+.1f} ({r.action})" for r in off)
        )
        if "pts = percentage points" not in glossary:
            glossary.insert(0, "pts = percentage points")
    elif any(r.drift_pp is not None for r in view.rows):
        lines.append(f"✅ On target (all within ±{plan.drift_threshold.normalize():f} pts)")
        if "pts = percentage points" not in glossary:
            glossary.insert(0, "pts = percentage points")
    for p in view.paced:
        # Buys made before a --pace-remaining re-pace are its offset, not
        # instalments of the new schedule (SB-2166).
        since = max(Decimal(0), p.invested - p.offset)
        done = min(p.months, int((since + Decimal(1)) / p.instalment)) if p.instalment else 0
        progress = f"{done} of {p.months} buys done"
        if p.behind:
            lines.append(f"🚀 {_h(p.symbol)}: {progress} · buy {_usd(p.behind, cents=True)} now")
        elif p.next_date:
            lines.append(
                f"🚀 {_h(p.symbol)}: {progress} · next {_usd(p.instalment, cents=True)} "
                f"on {p.next_date:%b %-d}"
            )
        else:
            lines.append(f"🚀 {_h(p.symbol)}: {progress}")
    pending = [
        p for p in view.progress if p.state in ("overdue", "partial", "planned", "postponed")
    ]
    if pending:
        nxt = pending[0]
        m = nxt.milestone
        label = "Initial purchase" if m.seq == 0 else f"Purchase {m.seq}"
        days = (m.due_date - today).days
        # Past its date is overdue whatever else is true: a tranche half bought
        # and a week late is late.
        if days < 0:
            when = f"<b>OVERDUE</b> by {-days} day(s)"
        elif days == 0:
            when = "due today"
        else:
            when = f"on {m.due_date:%b %-d} ({days} days)"
        lines.append(f"🗓 {label}: {_usd(m.amount)} {when}")
        if nxt.state == "partial":
            lines.append(f"   {_usd(nxt.invested_toward)} of {_usd(nxt.fund_target)} bought so far")
        if days <= 7:
            lines.append(
                "   <i>trd alloc propose → a split to review; you place it at your broker</i>"
            )
    elif view.progress:
        lines.append("🗓 Every scheduled purchase is done")

    if glossary:
        lines += ["", "<i>" + _h(". ".join(glossary)) + ".</i>"]
    return "\n".join(lines)


# --------------------------------------------------------------- sunday prep

# Telegram refuses a message over 4,096 characters. The briefing is cut to fit
# by dropping its least load-bearing sections first, never by truncating a line.
TELEGRAM_MAX_CHARS = 4096
PREP_EARNINGS_PER_DAY = 6


def _prep_mood(change: Decimal | None) -> str:
    if change is None:
        return "▫️"
    if change >= Decimal("0.25"):
        return "🟢"
    if change <= Decimal("-0.25"):
        return "🔴"
    return "⚪️"


def _prep_vix(band: str) -> str:
    head = band.split(" ")[0]
    return {
        "low": "😴",
        "low-to-normal": "🙂",
        "normal": "😐",
        "elevated": "😬",
        "extreme": "😱",
    }.get(head, "❔")


def _prep_quote(q: FuturesQuote) -> str:
    change = f"{q.change_pct:+.2f}%" if q.change_pct is not None else "—"
    flag = " ⚠️" if q.unusual else ""
    return f"{_prep_mood(q.change_pct)} {_h(q.label)} <b>{change}</b>{flag}"


def _prep_level(level: KeyLevel) -> str:
    if level.price is None:
        return f"<b>{_h(level.symbol)}</b> —"
    trend = ""
    if level.sma200 is not None:
        trend = " ✅ above 200d" if level.price > level.sma200 else " ⚠️ below 200d"
    sma50 = ""
    if level.sma50:
        gap = (level.price / level.sma50 - 1) * 100
        sma50 = f" · {abs(gap):.1f}% {'over' if gap >= 0 else 'under'} 50d"
    return f"<b>{_h(level.symbol)}</b> {level.price:,.2f}{sma50}{trend}"


# A section break (SB-2329): sb-notify draws it as a divider on Slack and a
# blank line on Telegram, whose HTML has no <hr>.
SECTION = "<hr>"


def _sectioned(*sections: list[str]) -> str:
    """Non-empty sections joined by section breaks."""
    return f"\n{SECTION}\n".join("\n".join(lines) for lines in sections if lines)


def _collapsed(lines: list[str]) -> str:
    """Lines inside Telegram's collapsed quote: tap to open. Elsewhere a quote."""
    return "<blockquote expandable>" + "\n".join(lines) + "</blockquote>"


def _board(rows: list[tuple[str, str]]) -> str:
    """Label/value rows as a monospace block, values aligned (no emoji inside:
    their width differs by platform)."""
    width = max((len(label) for label, _ in rows), default=0)
    body = "\n".join(f"{_h(label.ljust(width))}  {_h(value)}" for label, value in rows)
    return f"<pre>{body}</pre>"


def sunday_prep_message(briefing: SundayPrepBriefing) -> str:
    """The week-ahead briefing as one Telegram HTML message (SB-1436, SB-2329).

    Phone first, in sections (a divider on Slack, a blank line on Telegram):
    the tone, a board of what moves the open (futures, commodities, VIX), the
    short week, dated events and earnings by day, last week's sectors and the
    key levels, then themes, the watchlist and the risks collapsed (tap to
    open). The markdown snapshot keeps every row and every 'why'. Every string
    from the provider or the calendar is escaped. Market data only — no holding
    or account appears; the green dots are their own message.
    """
    b = briefing
    moods = "".join(_prep_mood(q.change_pct) for q in b.futures)
    head = [
        f"<b>🗓 Week ahead · {b.week_start:%b %-d} → {b.week_end:%b %-d}</b>",
        f"<i>{_h(b.tone)}</i>",
    ]

    def _row(q: FuturesQuote) -> tuple[str, str]:
        change = f"{q.change_pct:+.2f}%" if q.change_pct is not None else "—"
        # The heading says futures; a phone's monospace line is ~35 characters.
        return q.label.replace(" Futures", ""), change + (" !" if q.unusual else "")

    vol = b.volatility
    vix = f"{vol.vix:.2f}" if vol.vix is not None else "—"
    rows = [_row(q) for q in b.futures] + [_row(q) for q in b.commodities]
    rows.append(("VIX", vix))
    market = [
        f"🌙 <b>Futures into the open</b> {moods}",
        _board(rows),
        f"{_prep_vix(vol.band)} <i>VIX {_h(vol.band)}. {_h(vol.note)}</i>",
    ]
    if any(q.unusual for q in [*b.futures, *b.commodities]):
        market.append("<i>! = an unusual move</i>")

    # Never dropped to fit: a closed session changes what every other line means.
    closures: list[str] = []
    if b.closures:
        closures = ["🏖 <b>Short week</b>"]
        for c in b.closures:
            what = "market closed" if c.kind == "closed" else f"closes {_h(c.close_time_et)}"
            closures.append(f"• <b>{c.date:%a}</b> — {what} · {_h(c.name)}")

    calendar: list[str] = []
    if b.econ_events:
        calendar = ["📅 <b>Big events</b>"]
        for e in b.econ_events:
            when = f"{e.date:%a} {_h(e.time_et)}".strip()
            calendar.append(f"• <b>{when}</b> — {_h(e.name)}")
    if b.earnings:
        calendar += ["", f"💼 <b>Earnings</b> · {len(b.earnings)} notable"]
        by_day: dict[str, list[str]] = {}
        for item in sorted(b.earnings, key=lambda i: i.date):
            by_day.setdefault(f"{item.date:%a}", []).append(_h(item.symbol))
        for day, symbols in by_day.items():
            more = len(symbols) - PREP_EARNINGS_PER_DAY
            shown = " · ".join(symbols[:PREP_EARNINGS_PER_DAY]) + (f" +{more}" if more > 0 else "")
            calendar.append(f"<b>{day}</b> {shown}")

    def _moves(rows: list[SectorMove]) -> str:
        return " · ".join(
            f"{_h(m.name)} {m.week_pct:+.2f}%" if m.week_pct is not None else _h(m.name)
            for m in rows
        )

    sectors: list[str] = []
    if b.sector_leaders or b.sector_laggards:
        sectors = ["🏁 <b>Last week's sectors</b>"]
        if b.sector_leaders:
            sectors.append(f"🏆 {_moves(b.sector_leaders)}")
        if b.sector_laggards:
            sectors.append(f"🐢 {_moves(b.sector_laggards)}")

    levels: list[str] = []
    if b.key_levels:
        levels = ["📏 <b>Key levels</b>", *(_prep_level(level) for level in b.key_levels)]

    themes: list[str] = []
    if b.themes:
        themes = [
            "🎯 <b>Themes</b> <i>(tap to open)</i>",
            _collapsed([f"• <b>{_h(t.title)}</b> — {_h(t.why)}" for t in b.themes]),
        ]

    # Earnings names are listed by day above and the key-level ETFs have their
    # own lines; the watchlist adds the rest.
    shown = {level.symbol for level in b.key_levels}
    watch_items = [
        w
        for w in b.watchlist
        if not w.catalyst.lower().startswith("earnings") and w.symbol not in shown
    ]
    watch: list[str] = []
    if watch_items:
        watch = [
            "👀 <b>On the watchlist</b> <i>(tap to open)</i>",
            _collapsed(
                [f"• <b>{_h(w.symbol)}</b> — {_h(w.rationale)}" for w in watch_items]
                + ["<i>Candidates to study, not recommendations.</i>"]
            ),
        ]

    risks: list[str] = []
    if b.risks:
        risks = ["⚠️ <b>Risks</b>", _collapsed([f"• {_h(r)}" for r in b.risks])]

    close = [f"🧭 <b>{_h(b.prompt_question)}</b>"]

    # Least load-bearing first: what to drop when the week is too busy to fit.
    optional = [watch, themes, sectors, levels]
    while True:
        text = _sectioned(
            head,
            market,
            closures,
            calendar,
            sectors + ([""] if sectors and levels else []) + levels,
            themes,
            watch,
            risks,
            close,
        )
        if len(text) <= TELEGRAM_MAX_CHARS or not any(optional):
            return text
        for section in optional:
            if section:
                section.clear()
                break


def _cents(value: Decimal) -> str:
    return _usd(value, cents=True)


def weekend_dots_message(w: WeekendDots) -> str:
    """The Sunday brief's second message (SB-2329): green dots for the two ways
    in before Monday — the overnight session tonight (whole shares only, limit
    orders, inside one slot) and the Monday open (fractional, one slot) — plus
    the near dots to watch. Your sleeve first: with no free slot, nothing below
    can be bought until a position sells. A screen, never an order."""
    d = w.dots
    sleeve = w.sleeve
    read = f"{d.as_of:%a %b %-d} close" if d.as_of else "no session stored"
    head = [
        "<b>🎯 Green dots · your picks</b>",
        f"<i>Read on {read} · {d.fired} of {d.screened} fired · {w.near_found} near</i>",
    ]

    mine: list[str] = []
    if sleeve.configured and sleeve.size:
        cash = _cents(sleeve.buying_power) if sleeve.buying_power is not None else "—"
        mine = [
            "🧑 <b>Your sleeve</b>",
            _board(
                [
                    ("Slots", f"{sleeve.used}/{sleeve.slots} used · {sleeve.free} free"),
                    ("One slot", _cents(sleeve.size)),
                    ("Settled", cash),
                ]
            ),
        ]
        if sleeve.halted:
            mine.append("⛔ <b>Human buys halted</b> — " + _h(sleeve.halt_reason or "loss stop"))
        elif not sleeve.free:
            mine.append("⛔ <b>No free slot</b>: a buy waits until one of your picks sells.")
    else:
        mine = ["🧑 <i>No human sleeve on this engine: sizes left out.</i>"]

    def _fit(symbol: str) -> str:
        fit = w.overnight.get(symbol)
        if fit is None:
            return ""
        if fit.shares:
            return f"🌙 {fit.shares} sh @ ≤{_cents(fit.limit)} = {_cents(fit.cost)} ✅"
        return f"🌙 1 sh {_cents(fit.cost)} ✗ over a slot"

    slot = _cents(sleeve.size) if sleeve.size else "one slot"
    opens = w.overnight_opens
    overnight = [
        f"🌙 <b>Overnight · {opens:%a} {opens:%-I %p} ET</b>" if opens else "🌙 <b>Overnight</b>",
        f"<i>Whole shares only · limit orders · {slot} a slot</i>",
    ]
    tonight = [
        (x.symbol, w.overnight[x.symbol])
        for x in [*d.dots, *w.near]
        if x.owner is None and x.symbol in w.overnight
    ]
    fits = [(sym, f) for sym, f in tonight if f.shares]
    if fits:
        overnight += [f"• <b>{_h(sym)}</b> {_fit(sym)}" for sym, f in fits]
    else:
        overnight.append("Nothing on the list fits a slot as a whole share tonight.")
    if w.under_slot_count:
        cheap = " · ".join(_h(s) for s in w.under_slot)
        more = w.under_slot_count - len(w.under_slot)
        overnight.append(
            f"<i>{w.under_slot_count} of {d.screened} names have a share under {slot}:</i> "
            f"{cheap}{f' +{more}' if more > 0 else ''}"
        )

    so = w.session_opens
    monday = [
        f"☀️ <b>{so:%A} open · 9:30 AM ET</b>" if so else "☀️ <b>Next open</b>",
        f"<i>Fractional shares · market order · {slot} a slot</i>",
    ]
    if d.flush:
        monday.append(
            f"⚠️ Dots on {d.fired} of {d.screened} names at once: a market-wide dip and bounce."
        )
    if not d.dots:
        monday.append(f"🟢 No green dot fired on {d.as_of:%a}." if d.as_of else "🟢 No dots.")
    for dot in d.dots:
        if dot.owner:
            monday.append(f"🟢 <b>{_h(dot.symbol)}</b> {dot.close:,.2f} — <i>{_h(dot.owner)}</i>")
            continue
        size = f" · {dot.quantity.normalize():f} sh" if dot.quantity is not None else ""
        monday.append(
            f"🟢 <b>{_h(dot.symbol)}</b> {dot.close:,.2f} · "
            f"{_brief_pct(dot.above_200_pct)} vs 200d{size}"
        )
        plan = f"   stop {dot.stop_price:,.2f} · target {dot.target_price:,.2f}"
        if dot.risk is not None:
            plan += f" · risk {_cents(dot.risk)}"
        monday.append(plan)
        if dot.earnings_in_window and dot.earnings_on is not None:
            monday.append(f"   ⚠️ earnings {dot.earnings_on:%a %b %-d}, inside the hold")
    if d.fired > len(d.dots):
        monday.append(f"<i>+{d.fired - len(d.dots)} more, weaker.</i>")

    near: list[str] = []
    if w.near:
        near = ["👀 <b>Near dots</b> <i>— one cross away; watch, not a signal</i>"]
        for n in w.near:
            owner = f" — <i>{_h(n.owner)}</i>" if n.owner else ""
            near.append(
                f"• <b>{_h(n.symbol)}</b> {n.close:,.2f} · fast {n.fast:.0f} → slow "
                f"{n.slow:.0f} (gap {n.gap:.1f}){owner}"
            )
            fit = _fit(n.symbol)
            if fit and not n.owner:
                near.append(f"   {fit}")
        if w.near_found > len(w.near):
            near.append(f"<i>+{w.near_found - len(w.near)} more.</i>")
    else:
        near = ["👀 <b>Near dots</b>", "None one cross away."]

    foot = [f"<i>{_h(d.note)}</i>"]
    return _sectioned(head, mine, overnight, monday, near, foot)


Pick = Callable[[AccountResult], WindowResult]


def ira_compare_message(report: CompareReport) -> str:
    """The monthly head-to-head as Telegram HTML (SB-1420).

    Labels only — never an account name, which is private. Every return is after
    fees, money-weighted over the window, and the benchmarks are the same dollars
    on the same days. A managed account whose imports do not reach past the
    window is shown but kept out of the verdict, and says so."""
    month = f"{report.month_start:%B %Y}"
    through = f" (through {report.month_end:%b %-d})" if report.partial else ""
    lines = [f"📊 <b>IRA head-to-head</b> · {month}{through}", ""]

    def block(title: str, pick: Pick, leaders: list[str]) -> None:
        lines.append(f"<b>{_h(title)}</b> · after fees, vs the same dollars in")
        for a in report.accounts:
            w = pick(a)
            mark = " ⏳" if not a.fresh else ""
            vs = " · ".join(
                f"{_h(label)} {_pts(w.return_pct, w.benchmarks.get(key))}"
                for key, label in report.benchmark_labels.items()
            )
            lines.append(f"  {_h(a.label)}: <b>{_pct(w.return_pct)}</b>{mark}  <i>{vs}</i>")
        lines.append(_ira_verdict(report, pick, leaders))
        lines.append("")

    block(f"{report.month_start:%B}", lambda a: a.month, report.leaders_month)
    block(f"Since {report.since:%b %-d}", lambda a: a.since, report.leaders_since)

    managed = [a for a in report.accounts if a.fees is not None]
    if managed:
        lines.append("💸 <b>Advisory fees</b>")
        for a in managed:
            f = a.fees
            assert f is not None
            rate = f" · {float(f.annual_rate_pct):.2f}%/yr" if f.annual_rate_pct else ""
            lines.append(
                f"  {_h(a.label)}: ${_money(f.month)} this month · ${_money(f.ytd)} YTD"
                f" · ${_money(f.trailing_12m)} 12 mo{rate}"
            )
            gross, net = a.month.before_fees_pct, a.month.return_pct
            if gross is not None and net is not None and a.month.fees:
                lines.append(
                    f"    before fees {_pct(gross)} → kept {_pct(net)}"
                    f" ({float(net - gross):+.2f} pts)"
                )
        lines.append("")

    stale = [a for a in report.accounts if not a.fresh]
    imported = [a for a in report.accounts if a.imported_through is not None]
    if imported:
        stamps = sorted({a.imported_through for a in imported if a.imported_through})
        lines.append(f"🗂 Managed data imported {', '.join(f'{d:%b %-d}' for d in stamps)}")
    if stale:
        names = ", ".join(_h(a.label) for a in stale)
        lines.append(f"⏳ {names}: last import is before the window ends — not in the verdict")
    return "\n".join(lines).rstrip()


def _pts(mine: Decimal | None, theirs: Decimal | None) -> str:
    """How far ahead of a benchmark, in percentage points: "+0.4 pts"."""
    if mine is None or theirs is None:
        return "—"
    return f"{float(mine - theirs):+.1f} pts"


def _ira_verdict(report: CompareReport, pick: Pick, leaders: list[str]) -> str:
    if not leaders:
        return "  🏁 no verdict — an account is unpriced or out of date"
    rest = [
        r
        for a in report.accounts
        if a.fresh and a.label not in leaders and (r := pick(a).return_pct) is not None
    ]
    best = next(pick(a).return_pct for a in report.accounts if a.label == leaders[0])
    head = " = ".join(_h(x) for x in leaders)
    if not rest or best is None:
        return f"  🏁 {head}: level"
    return f"  🏁 {head} ahead by {float(best - max(rest)):.1f} pts"


# ----------------------------------------------------- human-slot brief (SB-1754)

_BRIEF_MARK = {True: "✅", False: "▫️", None: "❔"}


def _brief_pct(value: Decimal | None) -> str:
    return "—" if value is None else f"{value:+.0f}%"


def human_brief_message(brief: HumanBrief) -> str:
    """The human-slot brief for the PRIVATE alert chat, Telegram HTML.

    Market state first (it decides whether the list below is worth reading),
    then the stretched names that turned with the plan a buy would get, then
    what is still waiting and how much room the sleeve has. Public tickers and
    the sleeve's own size only — no account, fund or firm is named.
    """
    state = brief.state
    if state.as_of is None:
        return "🧭 <b>Human-slot brief</b>\nNo S&P 500 bars stored — nothing to read."
    known = state.known_count
    lines = [
        f"🧭 <b>Human-slot brief</b> · {state.as_of:%a %b %-d}",
        f"<i>Bounce signals on: {state.on_count} of {known}</i>",
        f"S&P 500 {state.spy_close:,.2f} · {_brief_pct(state.spy_vs_200_pct)} vs 200-day"
        + (f" · VIX {state.vix:.1f}" if state.vix is not None else ""),
        "",
        "<b>Market state</b>",
    ]
    lines += [f"{_BRIEF_MARK[s.on]} <b>{_h(s.name)}</b> — {_h(s.detail)}" for s in state.signals]

    lines += [
        "",
        f"<b>Stretched and turned</b> · {brief.stretched} of {brief.screened} names stretched",
    ]
    if not brief.candidates:
        lines.append("None has turned yet.")
    for c in brief.candidates:
        plan = f"stop {c.stop_price:,.2f} · target {c.target_price:,.2f}"
        if c.risk is not None:
            plan += f" · risk ${c.risk:,.2f}"
        lines.append(f"• <b>{_h(c.symbol)}</b> {c.close:,.2f} — {_h(c.reason)}")
        lines.append(f"  {plan}")
        if c.earnings_in_window and c.earnings_on is not None:
            lines.append(f"  ⚠️ earnings {c.earnings_on:%a %b %-d}, inside the hold")
    if brief.watching:
        waiting = " · ".join(
            f"{_h(w.symbol)} {_brief_pct(w.stretch_200_pct)}" for w in brief.watching
        )
        lines += ["", f"<b>Stretched, not turned</b>: {waiting}"]
    if brief.excluded:
        lines.append(f"<b>Set aside</b>: {', '.join(_h(x.symbol) for x in brief.excluded)}")

    lines += ["", *green_dot_lines(brief.dots)]

    sleeve = brief.sleeve
    lines.append("")
    if not sleeve.configured:
        lines.append("🪑 No human slots on this engine.")
    elif sleeve.halted:
        lines.append("🪑 Human sleeve <b>HALTED</b> — no buys until it is resumed.")
    else:
        size = f" · ${sleeve.size:,.2f} per slot" if sleeve.size is not None else ""
        lines.append(f"🪑 Room for <b>{sleeve.free}</b> of {sleeve.slots} human slots{size}")
    lines += [
        "",
        "<i>A screen, not a recommendation: measured, this rule has no edge over a random "
        f"name bought the same day. Nothing is ordered — to act: {escape(LIVE_POD)} engine human "
        "buy SYM.</i>",
    ]
    return "\n".join(lines)


def green_dot_lines(dots: GreenDots) -> list[str]:
    """The green-dot block (SB-2302): the brief's section and /dots' body."""
    head = f"🟢 <b>Green dots</b> · {dots.fired} of {dots.screened} names"
    if dots.as_of is not None:
        head += f" · {dots.as_of:%a %b %-d}"
    lines = [head]
    if dots.provisional:
        lines.append(
            "<i>Provisional: today's bar is the morning price — a dot can vanish by the close.</i>"
        )
    if dots.flush:
        lines.append(
            f"⚠️ Dots on {dots.fired} of {dots.screened} names at once: a market-wide dip and "
            "bounce. One dot means least on a day like this."
        )
    if not dots.dots:
        lines.append("None fired.")
    for d in dots.dots:
        plan = f"stop {d.stop_price:,.2f} · target {d.target_price:,.2f}"
        if d.risk is not None:
            plan += f" · risk ${d.risk:,.2f}"
        owner = f" — <i>{_h(d.owner)}</i>" if d.owner else ""
        lines.append(
            f"• <b>{_h(d.symbol)}</b> {d.close:,.2f} · {_brief_pct(d.above_200_pct)} vs 200-day"
            + owner
        )
        if not d.owner:
            lines.append(f"  {plan}")
        if d.earnings_in_window and d.earnings_on is not None:
            lines.append(f"  ⚠️ earnings {d.earnings_on:%a %b %-d}, inside the hold")
    if dots.fired > len(dots.dots):
        lines.append(f"<i>+{dots.fired - len(dots.dots)} more, weaker.</i>")
    lines.append(f"<i>{_h(dots.note)}</i>")
    return lines


def green_dots_message(dots: GreenDots) -> str:
    """/dots and `trd engine human dots --notify`."""
    return "\n".join(green_dot_lines(dots))


# ------------------------------------------------- /live: right now (SB-2105)

_OWNER_HEAD = {
    "engine": "🤖 ENGINE (the rules' picks)",
    "human": "🧑 HUMAN (your picks)",
}

_ORDER_STATUS = {
    "pending": "waiting for the runner",
    "submitted": "at the broker",
    "awaiting_approval": "APPROVE in your broker app",
}


def _signed_usd(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{'+' if value >= 0 else '-'}${abs(value):,.2f}"


def _now_position(p: NowPosition, on: date) -> list[str]:
    r = f", {p.r_now:+.2f}R" if p.r_now is not None else ""
    stale = "" if p.marked_on == on else f" (mark from {p.marked_on or 'no bar'})"
    today = "new today" if p.opened_today else f"today {_signed_usd(p.day_change)}"
    return [
        f"  {p.symbol}  {_signed_usd(p.unrealized)} ({_pct(p.unrealized_pct)}{r}) · {today}",
        f"     {p.quantity.normalize():f} sh @ ${p.entry_price:,.2f} → "
        f"{'$' + format(p.mark, ',.2f') if p.mark is not None else '—'}{stale} · "
        f"stop ${p.stop_in_force:,.2f} · target ${p.target:,.2f}",
    ]


def _now_sleeve(s: Sleeve, on: date) -> list[str]:
    head = f"{_OWNER_HEAD[s.owner.value]} — {s.used}/{s.slots} slots"
    if s.capital is not None:
        head += f" · ${s.capital:,.0f}"
    lines = [head]
    if s.owner.value == "human" and s.halted:
        lines.append("  ⛔ human buys halted (loss stop) — sells still go")
    lines.append(
        f"  today {_signed_usd(s.day_change)} · open {_signed_usd(s.unrealized)}"
        f" · booked today {_signed_usd(s.realized_today)}"
    )
    if not s.positions:
        lines.append("  no open positions")
    for p in s.positions:
        lines.extend(_now_position(p, on))
    for o in s.orders:
        what = _ORDER_STATUS.get(o.status.value, o.status.value)
        why = f" ({o.rule})" if o.rule else ""
        lines.append(
            f"  ⏳ {o.side.value.upper()} {o.symbol} {o.quantity.normalize():f}{why} — {what}"
        )
    for c in s.closed:
        r = f", {c.r_multiple:+.2f}R" if c.r_multiple is not None else ""
        lines.append(f"  ✔ closed {c.symbol} {_signed_usd(c.pnl)}{r} ({c.rule or 'exit'})")
    return lines


def live_now_message(now: LiveNow, label: str | None = None) -> str:
    """The live engine right now, ENGINE and HUMAN in their own blocks. Plain
    text (the bot sends no parse_mode)."""
    marks = "live quotes" if now.live_marks else "stored closes — may lag the market"
    tag = "" if label in (None, LIVE_LABEL) else _tag(label)
    lines = [f"{tag}💵 LIVE — {now.as_of:%a %H:%M} ET ({marks})"]
    if now.halted:
        lines.append(f"⛔ ENGINE HALTED: {now.halt_reason or 'no reason given'}")
    lines.append(
        f"Worth {_usd(now.worth, cents=True)} · today {_signed_usd(now.day_change)} "
        f"({_pct(now.day_change_pct)})"
    )
    since = None if now.unrealized is None else now.realized_all + now.unrealized
    lines.append(
        f"Since start {_signed_usd(since)}"
        f" (booked {_signed_usd(now.realized_all)}, open {_signed_usd(now.unrealized)})"
    )
    if now.cash_settled is not None:
        lines.append(
            f"Cash settled {_usd(now.cash_settled, cents=True)} · unsettled "
            f"{_usd(now.cash_unsettled or Decimal(0), cents=True)}"
        )
    if not now.market_open:
        lines.append("No session today — positions as of the last close.")
    for sleeve in now.sleeves():
        lines.append("")
        lines.extend(_now_sleeve(sleeve, now.on))
    return "\n".join(lines)

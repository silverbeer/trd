"""Wins vs losses on a live engine (SB-2197): every closed trade, counted.

A win is a trade that closed above $0, a loss one below, exactly $0 a scratch —
dollars, not R, because a human pick on percent exits and an engine trade on
the ATR plan risk different amounts, and the question is what reached the
account. Three buckets, because they answer to different people:

- engine: the rules' own exits — what the strategies are judged on;
- human: the owner's picks in human slots, whatever closed them;
- by hand: engine trades the owner closed ('trd engine close'), left out of the
  strategy scorecards and counted here so nothing disappears.

Read-only and no network: closed positions only.
"""

from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, computed_field

from trd.engine.exits import is_manual_exit
from trd.models import EnginePosition, is_human
from trd.services.engine import EngineService

ENGINE = "engine"
HUMAN = "human"
BY_HAND = "by_hand"
BUCKETS = (ENGINE, HUMAN, BY_HAND)


class Tally(BaseModel):
    """Closed trades in one bucket over one span."""

    wins: int = 0
    losses: int = 0
    scratches: int = 0
    won: Decimal = Decimal(0)
    lost: Decimal = Decimal(0)
    # The run the newest trades are on: "W3" = the last three closed above $0.
    # Scratches neither extend nor break it. None = no decided trade yet.
    streak: str | None = None
    # What the current streak's trades booked between them (SB-2198): an ended
    # win streak is announced with what it made.
    run_net: Decimal = Decimal(0)
    # The longest runs on record (SB-2197): the streak to beat, and the worst.
    best_win_run: int = 0
    worst_loss_run: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def trades(self) -> int:
        return self.wins + self.losses + self.scratches

    @computed_field  # type: ignore[prop-decorator]
    @property
    def win_rate(self) -> Decimal | None:
        decided = self.wins + self.losses
        return (Decimal(self.wins) / decided * 100).quantize(Decimal("1")) if decided else None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def net(self) -> Decimal:
        return self.won + self.lost

    def add(self, pnl: Decimal) -> None:
        if pnl > 0:
            self.wins += 1
            self.won += pnl
        elif pnl < 0:
            self.losses += 1
            self.lost += pnl
        else:
            self.scratches += 1


class BucketRecord(BaseModel):
    today: Tally
    all: Tally


class SinceLive(BaseModel):
    """Up or down since the engine went live: worth now against the capital."""

    started: date
    capital: Decimal
    worth: Decimal

    @computed_field  # type: ignore[prop-decorator]
    @property
    def change(self) -> Decimal:
        return self.worth - self.capital

    @computed_field  # type: ignore[prop-decorator]
    @property
    def change_pct(self) -> Decimal | None:
        return self.change / self.capital * 100 if self.capital else None


class WinLoss(BaseModel):
    on: date
    # The first close on record: "since start" means since this.
    since: date | None = None
    buckets: dict[str, BucketRecord]
    total: BucketRecord
    # The account's worth against its capital since the first fill. None when
    # the caller has no worth (an unpriced position) or the engine no capital.
    money: SinceLive | None = None
    # Green days: sessions whose closed trades added up above $0, in a row. A
    # session with no closes (or exactly $0) neither extends nor breaks it.
    green_days: int = 0
    best_green_days: int = 0


def bucket_of(position: EnginePosition) -> str:
    if is_human(position.strategy):
        return HUMAN
    if is_manual_exit(position.exit_rule):
        return BY_HAND
    return ENGINE


def win_loss(service: EngineService, on: date, worth: Decimal | None = None) -> WinLoss:
    """Every closed trade on this engine, through `on`, oldest first. `worth`
    is the account's worth now (capital + realized + unrealized), as the caller
    already priced it; with it the record says how far up or down it is since
    the first fill."""
    account = service.account()
    capital = service.config().capital
    fills = service.txns.list_chronological(account.id)
    money = (
        SinceLive(started=fills[0].executed_at.date(), capital=capital, worth=worth)
        if worth is not None and capital and fills
        else None
    )
    closed = sorted(
        (
            p
            for p, _ in service.positions.list_closed(account.id)
            if p.closed_at is not None and p.realized_pnl is not None and p.closed_at.date() <= on
        ),
        key=lambda p: p.closed_at or datetime.min,
    )
    buckets = {b: BucketRecord(today=Tally(), all=Tally()) for b in BUCKETS}
    total = BucketRecord(today=Tally(), all=Tally())
    outcomes: dict[str, list[Decimal]] = {b: [] for b in (*BUCKETS, "total")}
    for position in closed:
        pnl = position.realized_pnl or Decimal(0)
        name = bucket_of(position)
        for record, key in ((buckets[name], name), (total, "total")):
            record.all.add(pnl)
            if position.closed_at is not None and position.closed_at.date() == on:
                record.today.add(pnl)
            outcomes[key].append(pnl)
    for name, record in (*buckets.items(), ("total", total)):
        record.all.streak = _streak(outcomes[name])
        record.all.run_net = _run_net(outcomes[name])
        record.all.best_win_run, record.all.worst_loss_run = _longest(outcomes[name])
    by_day: dict[date, Decimal] = {}
    for position in closed:
        if position.closed_at is not None:
            day = position.closed_at.date()
            by_day[day] = by_day.get(day, Decimal(0)) + (position.realized_pnl or Decimal(0))
    green, best_green = _green_days([by_day[d] for d in sorted(by_day)])
    first = closed[0].closed_at if closed else None
    return WinLoss(
        on=on,
        since=first.date() if first is not None else None,
        buckets=buckets,
        total=total,
        money=money,
        green_days=green,
        best_green_days=best_green,
    )


def _streak(pnls: list[Decimal]) -> str | None:
    decided = [p for p in pnls if p != 0]
    if not decided:
        return None
    winning = decided[-1] > 0
    run = 0
    for pnl in reversed(decided):
        if (pnl > 0) != winning:
            break
        run += 1
    return f"{'W' if winning else 'L'}{run}"


def _run_net(pnls: list[Decimal]) -> Decimal:
    """P&L summed over the current streak's trades (scratches skipped)."""
    decided = [p for p in pnls if p != 0]
    if not decided:
        return Decimal(0)
    winning = decided[-1] > 0
    total = Decimal(0)
    for pnl in reversed(decided):
        if (pnl > 0) != winning:
            break
        total += pnl
    return total


def _longest(pnls: list[Decimal]) -> tuple[int, int]:
    """(longest win run, longest loss run); scratches skipped, as in `_streak`."""
    best = worst = run = 0
    winning: bool | None = None
    for pnl in pnls:
        if pnl == 0:
            continue
        won = pnl > 0
        run = run + 1 if won == winning else 1
        winning = won
        if won:
            best = max(best, run)
        else:
            worst = max(worst, run)
    return best, worst


def _green_days(days: list[Decimal]) -> tuple[int, int]:
    """(current run of green days, longest run) over sessions with closes."""
    run = best = 0
    for net in days:
        if net > 0:
            run += 1
            best = max(best, run)
        elif net < 0:
            run = 0
    return run, best

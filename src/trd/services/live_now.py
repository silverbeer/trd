"""The live engine right now, split by who picked each trade (SB-2105).

`trd engine live-report` is the post-market message and reads stored closes.
This is the mid-session read behind the bot's /live: the same report, marked at
live quotes when the caller has them, and every row tagged ENGINE (a rule's
trade) or HUMAN (the owner's pick in a human slot).

The two sleeves share one account and one capital, so the account lines are
the whole; each sleeve's lines are its part. A sleeve's day move is None when
any piece of it is unknown — a partial sum would read as the whole day.

Pure: no Typer, no Rich, no network. The quotes are handed in.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, computed_field

from trd.models import IntentStatus, Side, is_human
from trd.services.engine import EngineService
from trd.services.live_report import live_report


class Owner(StrEnum):
    ENGINE = "engine"
    HUMAN = "human"


def owner_of(strategy: str | None) -> Owner:
    return Owner.HUMAN if is_human(strategy) else Owner.ENGINE


class NowPosition(BaseModel):
    owner: Owner
    symbol: str
    strategy: str
    quantity: Decimal
    entry_price: Decimal
    mark: Decimal | None = None
    marked_on: date | None = None
    unrealized: Decimal | None = None
    unrealized_pct: Decimal | None = None
    r_now: Decimal | None = None
    day_change: Decimal | None = None
    stop_in_force: Decimal
    target: Decimal
    opened_today: bool = False


class NowOrder(BaseModel):
    """An intent still open: pending, at the broker, or awaiting approval."""

    owner: Owner
    symbol: str
    side: Side
    quantity: Decimal
    status: IntentStatus
    rule: str | None = None
    created_at: datetime


class NowClosed(BaseModel):
    """A trade closed today, with its part of today's move."""

    owner: Owner
    symbol: str
    strategy: str
    rule: str | None = None
    pnl: Decimal
    r_multiple: Decimal | None = None
    day_change: Decimal | None = None


def _sum(parts: list[Decimal | None]) -> Decimal | None:
    if any(p is None for p in parts):
        return None
    return sum((p for p in parts if p is not None), Decimal(0))


class Sleeve(BaseModel):
    owner: Owner
    slots: int
    capital: Decimal | None = None
    halted: bool = False
    positions: list[NowPosition] = []
    orders: list[NowOrder] = []
    closed: list[NowClosed] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def used(self) -> int:
        return len(self.positions)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unrealized(self) -> Decimal | None:
        return _sum([p.unrealized for p in self.positions])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def realized_today(self) -> Decimal:
        return sum((c.pnl for c in self.closed), Decimal(0))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def day_change(self) -> Decimal | None:
        return _sum([p.day_change for p in self.positions] + [c.day_change for c in self.closed])


class LiveNow(BaseModel):
    on: date
    as_of: datetime
    # True when positions were marked at live quotes; False = stored closes.
    live_marks: bool
    market_open: bool
    capital: Decimal | None = None
    realized_all: Decimal = Decimal(0)
    cash_settled: Decimal | None = None
    cash_unsettled: Decimal | None = None
    halted: bool = False
    halt_reason: str | None = None
    engine: Sleeve
    human: Sleeve | None = None

    def sleeves(self) -> list[Sleeve]:
        return [self.engine] + ([self.human] if self.human is not None else [])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unrealized(self) -> Decimal | None:
        return _sum([s.unrealized for s in self.sleeves()])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def worth(self) -> Decimal | None:
        if self.capital is None or self.unrealized is None:
            return None
        return self.capital + self.realized_all + self.unrealized

    @computed_field  # type: ignore[prop-decorator]
    @property
    def day_change(self) -> Decimal | None:
        return _sum([s.day_change for s in self.sleeves()])

    @computed_field  # type: ignore[prop-decorator]
    @property
    def day_change_pct(self) -> Decimal | None:
        """Against what the account was worth at yesterday's close."""
        change, worth = self.day_change, self.worth
        if change is None or worth is None or worth - change == 0:
            return None
        return change / (worth - change) * 100


def live_now(
    service: EngineService,
    name: str,
    on: date,
    now: datetime,
    marks: Mapping[str, Decimal] | None = None,
) -> LiveNow:
    """The live engine on `on`, split ENGINE / HUMAN. Refuses a paper engine
    (through `live_report`)."""
    report = live_report(service, name, on, marks=marks)
    config = service.config()
    account = service.account()
    human = service.human_sleeve(config, account)

    positions = [
        NowPosition(
            owner=owner_of(p.strategy),
            symbol=p.symbol,
            strategy=p.strategy,
            quantity=p.quantity,
            entry_price=p.entry_price,
            mark=p.mark,
            marked_on=p.marked_on,
            unrealized=p.unrealized,
            unrealized_pct=p.unrealized_pct,
            r_now=p.r_now,
            day_change=p.day_change,
            stop_in_force=p.stop_in_force,
            target=p.target,
            opened_today=p.opened_today,
        )
        for p in report.positions
    ]
    orders = [
        NowOrder(
            owner=owner_of(row.intent.strategy),
            symbol=row.instrument.symbol,
            side=row.intent.side,
            quantity=row.intent.quantity,
            status=row.intent.status,
            rule=row.intent.rule,
            created_at=row.intent.created_at,
        )
        for row in reversed(service.intent_rows())
        if row.intent.is_open
    ]
    closed = [
        NowClosed(
            owner=owner_of(c.trade.strategy),
            symbol=c.trade.symbol,
            strategy=c.trade.strategy,
            rule=c.trade.rule,
            pnl=c.trade.pnl,
            r_multiple=c.trade.r_multiple,
            day_change=c.day_change,
        )
        for c in report.closed_today
    ]

    def sleeve(owner: Owner, slots: int, capital: Decimal | None, halted: bool) -> Sleeve:
        return Sleeve(
            owner=owner,
            slots=slots,
            capital=capital,
            halted=halted,
            positions=[p for p in positions if p.owner == owner],
            orders=[o for o in orders if o.owner == owner],
            closed=[c for c in closed if c.owner == owner],
        )

    engine_capital = (
        config.capital - human.capital
        if config.capital is not None and human is not None
        else config.capital
    )
    day = report.day
    return LiveNow(
        on=on,
        as_of=now,
        live_marks=bool(marks),
        market_open=report.market_open,
        capital=config.capital,
        realized_all=day.realized_all,
        cash_settled=day.cash_settled,
        cash_unsettled=day.cash_unsettled,
        halted=day.halted,
        halt_reason=day.halt_reason,
        engine=sleeve(Owner.ENGINE, config.max_positions, engine_capital, day.halted),
        human=(
            sleeve(Owner.HUMAN, human.slots, human.capital, human.halted)
            if human is not None
            else None
        ),
    )

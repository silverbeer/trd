"""When and how an order decided by a person outside the session goes out (SB-1964).

The broker executes a FRACTIONAL order only as a market order in the regular
session (09:30 to the close), and only LIMIT orders for WHOLE shares outside it.
So a human buy or a manual close written after the bell takes one of two shapes:

- whole shares, between the close and the end of the after-hours session (20:00,
  17:00 after an early close): an extended-hours limit order, lapsing at that end;
- whole shares, overnight (20:00 to 04:00 ET before a session day, SB-2195): a
  limit order on the broker's 24 Hour Market (all_day_hours), lapsing at 04:00;
- anything else — a fraction, or a time with neither session (the weekend, a
  holiday's eve, 04:00 to the open): QUEUED, a market order handed over at the
  next session's 09:30 and lapsing at that session's close like any other.

Pure: no database, no network. The callers size, check and write.
"""

from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from enum import StrEnum

from pydantic import BaseModel

from trd.data.market_calendar import (
    OVERNIGHT_CLOSE,
    OVERNIGHT_OPEN,
    SESSION_OPEN,
    after_hours_close,
    is_session_day,
    next_session_open,
    session_close,
)
from trd.errors import TrdError
from trd.models import (
    AFTER_HOURS_LIMIT_BAND_PCT,
    ALL_DAY_HOURS,
    EXTENDED_HOURS,
    ORDER_LIMIT,
    Side,
)
from trd.models.engine import price_tick


class Window(StrEnum):
    SESSION = "session"  # 09:30 to the close: market order now, as before
    AFTER_HOURS = "after_hours"  # close to 20:00: whole-share limit order now
    OVERNIGHT = "overnight"  # 20:00 to 04:00: whole-share 24 Hour Market limit order
    QUEUED = "queued"  # market order at the next session's open


class OrderTiming(BaseModel):
    """The shape and timing of one order. Everything after `quantity` maps onto
    the intent's columns of the same name (migration 038)."""

    window: Window
    quantity: Decimal
    not_before: datetime | None = None
    expires_at: datetime | None = None
    order_type: str | None = None
    limit_price: Decimal | None = None
    market_hours: str | None = None


def in_session(now: datetime) -> bool:
    day = now.date()
    return is_session_day(day) and SESSION_OPEN <= now.time() < session_close(day)


def in_after_hours(now: datetime) -> bool:
    day = now.date()
    return is_session_day(day) and session_close(day) <= now.time() < after_hours_close(day)


def overnight_close(now: datetime) -> datetime | None:
    """When the overnight session `now` falls in ends (04:00 ET), or None when
    `now` is not in one. Overnight = 20:00 to 04:00 into a session day (SB-2195);
    the night before a weekend day or a holiday has none."""
    t = now.time()
    if t >= OVERNIGHT_OPEN:
        tomorrow = now.date() + timedelta(days=1)
        if is_session_day(tomorrow):
            return datetime.combine(tomorrow, OVERNIGHT_CLOSE)
    elif t < OVERNIGHT_CLOSE and is_session_day(now.date()):
        return datetime.combine(now.date(), OVERNIGHT_CLOSE)
    return None


def in_overnight(now: datetime) -> bool:
    return overnight_close(now) is not None


def default_limit(side: Side, ref_price: Decimal) -> Decimal:
    """The quote plus the band on a buy, minus it on a sell — rounded away from
    the quote, so the band is never narrower than stated."""
    band = AFTER_HOURS_LIMIT_BAND_PCT / Decimal(100)
    if side == Side.BUY:
        return price_tick(ref_price * (1 + band), ROUND_UP)
    return price_tick(ref_price * (1 - band), ROUND_DOWN)


def order_timing(
    now: datetime,
    side: Side,
    quantity: Decimal,
    ref_price: Decimal,
    limit: Decimal | None = None,
    budget: Decimal | None = None,
) -> OrderTiming:
    """Decide the order's shape at `now`.

    A buy passes `budget` (one slot's dollars): after hours it buys as many whole
    shares as the budget pays for at the limit, and queues `quantity` (the
    fractional size) for the open when that is none. A sell's `quantity` is what
    it sells: a whole number of shares goes out after hours, a fraction waits for
    the open. `limit` overrides the default limit and is refused anywhere but on
    an after-hours order, where it is the only kind that executes.
    """
    if limit is not None and limit <= 0:
        raise TrdError("--limit must be a positive price.")
    if in_session(now):
        if limit is not None:
            raise TrdError(
                "--limit is for orders written after the close: during the session "
                "the order is a market order, as every other one is."
            )
        return OrderTiming(window=Window.SESSION, quantity=quantity)

    after_hours = in_after_hours(now)
    night_end = None if after_hours else overnight_close(now)
    if after_hours or night_end is not None:
        # The owner's limit is the most they pay (buy) or the least they take
        # (sell): rounded to a tick on that side of what they typed, never past it.
        price = (
            price_tick(limit, ROUND_DOWN if side == Side.BUY else ROUND_UP)
            if limit is not None
            else default_limit(side, ref_price)
        )
        if side == Side.BUY:
            assert budget is not None, "a buy needs its slot's budget"
            whole = (budget / price).to_integral_value(rounding=ROUND_DOWN)
        else:
            whole = quantity if quantity == quantity.to_integral_value() else Decimal(0)
        if whole >= 1:
            if night_end is not None:
                return OrderTiming(
                    window=Window.OVERNIGHT,
                    quantity=whole,
                    expires_at=night_end,
                    order_type=ORDER_LIMIT,
                    limit_price=price,
                    market_hours=ALL_DAY_HOURS,
                )
            return OrderTiming(
                window=Window.AFTER_HOURS,
                quantity=whole,
                expires_at=datetime.combine(now.date(), after_hours_close(now.date())),
                order_type=ORDER_LIMIT,
                limit_price=price,
                market_hours=EXTENDED_HOURS,
            )
        if limit is not None:
            what = (
                f"one share at {price} costs more than the slot's ${budget:.2f}"
                if side == Side.BUY
                else f"{quantity.normalize():f} sh is not a whole number of shares"
            )
            raise TrdError(
                f"--limit needs whole shares, and {what}. The broker takes only "
                "whole-share limit orders outside the session; leave --limit off to queue a "
                "market order for the open."
            )
    elif limit is not None:
        raise TrdError(
            "--limit is for the after-hours session (the close to 20:00 ET on a "
            "session day) and the overnight one (20:00 to 04:00 ET into a session day). "
            "Nothing was written. Without --limit the order is queued for the next open "
            "as a market order."
        )
    return OrderTiming(window=Window.QUEUED, quantity=quantity, not_before=next_session_open(now))


__all__ = [
    "OrderTiming",
    "Window",
    "default_limit",
    "in_after_hours",
    "in_overnight",
    "in_session",
    "order_timing",
    "overnight_close",
]

"""When an order a person decides outside the session goes out (SB-1964).

Fractional = a market order in the regular session only, so it is queued for the
next open. Whole shares between the close and the end of the after-hours session
= an extended-hours limit order now. Pure functions; the calendar is the clock.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from trd.errors import TrdError
from trd.models import IntentStatus, OrderIntent, Side
from trd.services.off_hours import Window, default_limit, order_timing

D = Decimal
THU = datetime(2026, 12, 3, 17, 0)  # a Thursday, after hours
FRI_OPEN = datetime(2026, 12, 4, 9, 30)


@pytest.mark.parametrize(
    ("at", "window"),
    [
        (datetime(2026, 12, 3, 10, 0), Window.SESSION),
        (datetime(2026, 12, 3, 16, 0), Window.AFTER_HOURS),  # the bell itself
        (datetime(2026, 12, 3, 19, 59), Window.AFTER_HOURS),
        (datetime(2026, 12, 3, 20, 0), Window.OVERNIGHT),  # into Friday's session
        (datetime(2026, 12, 4, 3, 59), Window.OVERNIGHT),
        (datetime(2026, 12, 4, 4, 0), Window.QUEUED),  # overnight ended
        (datetime(2026, 12, 4, 8, 0), Window.QUEUED),  # pre-market
        (datetime(2026, 12, 4, 21, 0), Window.QUEUED),  # Friday night: no Saturday session
        (datetime(2026, 12, 6, 20, 30), Window.OVERNIGHT),  # Sunday night into Monday
        (datetime(2026, 12, 24, 21, 0), Window.QUEUED),  # Christmas Eve: no session next
        (datetime(2026, 12, 25, 17, 0), Window.QUEUED),  # Christmas: no session at all
        (datetime(2026, 12, 24, 13, 30), Window.AFTER_HOURS),  # half-day, after 13:00
        (datetime(2026, 12, 24, 17, 0), Window.QUEUED),  # ... and after 17:00
    ],
)
def test_the_window_follows_the_calendar(at, window):
    timing = order_timing(at, Side.SELL, D("3"), D("50"))
    assert timing.window == window


def test_a_fractional_sell_after_hours_is_queued_for_the_open():
    timing = order_timing(THU, Side.SELL, D("6.39"), D("3"))
    assert timing.window == Window.QUEUED and timing.quantity == D("6.39")
    assert timing.not_before == FRI_OPEN and timing.order_type is None


def test_a_queued_order_after_a_holiday_waits_for_the_next_session():
    timing = order_timing(datetime(2026, 12, 24, 18, 0), Side.SELL, D("1"), D("3"))
    assert timing.not_before == datetime(2026, 12, 28, 9, 30)  # past Christmas + weekend


def test_an_after_hours_buy_takes_the_whole_shares_its_budget_pays_for():
    timing = order_timing(THU, Side.BUY, D("9.4"), D("2.96"), budget=D("28"))
    assert timing.window == Window.AFTER_HOURS
    assert timing.limit_price == D("2.98")  # 2.96 x 1.005 = 2.9748, rounded up
    assert timing.quantity == D("9")  # 28 / 2.98 = 9.39
    assert timing.expires_at == datetime(2026, 12, 3, 20, 0)


def test_an_after_hours_buy_of_a_share_too_dear_for_the_slot_is_queued():
    timing = order_timing(THU, Side.BUY, D("0.057"), D("490"), budget=D("28"))
    assert timing.window == Window.QUEUED and timing.quantity == D("0.057")


def test_the_default_limit_leans_away_from_the_quote_by_the_band():
    assert default_limit(Side.BUY, D("100")) == D("100.50")
    assert default_limit(Side.SELL, D("100")) == D("99.50")
    assert default_limit(Side.BUY, D("0.5")) == D("0.5025")  # sub-dollar: 4 places


@pytest.mark.parametrize(
    ("at", "kwargs", "match"),
    [
        (datetime(2026, 12, 3, 10, 0), {}, "after the close"),
        (datetime(2026, 12, 4, 21, 0), {}, "after-hours session"),
        (THU, {"quantity": D("0.5")}, "whole number of shares"),
        (THU, {"limit": D("0")}, "positive"),
    ],
)
def test_a_limit_is_refused_where_it_cannot_be_an_after_hours_order(at, kwargs, match):
    args = {"quantity": D("2"), "limit": D("10"), **kwargs}
    with pytest.raises(TrdError, match=match):
        order_timing(at, Side.SELL, args["quantity"], D("10"), limit=args["limit"])


def _intent(**fields) -> OrderIntent:
    base = {
        "id": 1,
        "account_id": 1,
        "instrument_id": 1,
        "side": Side.SELL,
        "quantity": D("1"),
        "ref_price": D("10"),
        "notional": D("10"),
        "reason": "r",
        "strategy": "human",
        "ref_id": "x",
        "created_at": THU,
    }
    return OrderIntent.model_validate({**base, **fields})


def test_lapse_uses_its_own_expiry_or_the_session_it_starts_in():
    limit = _intent(expires_at=datetime(2026, 12, 3, 20, 0))
    assert not limit.lapsed_at(datetime(2026, 12, 3, 19, 59))
    assert limit.lapsed_at(datetime(2026, 12, 3, 20, 0))

    queued = _intent(not_before=FRI_OPEN)
    assert queued.queued_at(THU) and not queued.lapsed_at(THU)
    assert queued.lapses_at == datetime(2026, 12, 4, 16, 0)
    assert not queued.lapsed_at(datetime(2026, 12, 4, 15, 59))
    assert queued.lapsed_at(datetime(2026, 12, 4, 16, 0))

    # The old rule, unchanged: written in a session that has closed.
    assert _intent(created_at=datetime(2026, 12, 3, 11, 0)).lapsed_at(THU)
    assert not _intent(status=IntentStatus.SUBMITTED, expires_at=THU).lapsed_at(FRI_OPEN)


def test_an_owner_limit_never_rounds_past_what_was_typed():
    buy = order_timing(THU, Side.BUY, D("1"), D("10"), limit=D("10.005"), budget=D("100"))
    sell = order_timing(THU, Side.SELL, D("2"), D("10"), limit=D("10.001"))
    assert buy.limit_price == D("10.00") and sell.limit_price == D("10.01")


# ------------------------------------------------------------ overnight (SB-2195)


def test_an_overnight_buy_is_a_whole_share_24_hour_market_limit():
    night = datetime(2026, 12, 17, 20, 30)  # a Thursday night, Friday a session
    timing = order_timing(night, Side.BUY, D("1.05"), D("29.58"), budget=D("31"))
    assert timing.window == Window.OVERNIGHT
    assert timing.quantity == D("1") and timing.limit_price == D("29.73")
    assert timing.order_type == "limit" and timing.market_hours == "all_day_hours"
    assert timing.expires_at == datetime(2026, 12, 18, 4, 0)


def test_after_midnight_the_overnight_order_lapses_at_four_the_same_day():
    timing = order_timing(datetime(2026, 12, 18, 1, 0), Side.SELL, D("2"), D("50"))
    assert timing.window == Window.OVERNIGHT and timing.market_hours == "all_day_hours"
    assert timing.expires_at == datetime(2026, 12, 18, 4, 0)


def test_overnight_a_share_too_dear_or_a_fraction_still_waits_for_the_open():
    night = datetime(2026, 12, 17, 22, 0)
    buy = order_timing(night, Side.BUY, D("0.06"), D("490"), budget=D("31"))
    sell = order_timing(night, Side.SELL, D("0.4"), D("50"))
    assert buy.window == sell.window == Window.QUEUED
    assert buy.not_before == datetime(2026, 12, 18, 9, 30)


def test_overnight_takes_an_owner_limit():
    timing = order_timing(
        datetime(2026, 12, 17, 23, 0), Side.BUY, D("1"), D("29.58"), limit=D("30"), budget=D("31")
    )
    assert timing.limit_price == D("30") and timing.market_hours == "all_day_hours"

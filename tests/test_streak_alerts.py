"""Streak alerts on the live engine (SB-2198): milestones, new bests, ended runs
and green days, each said once."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from trd.cli import app as cli
from trd.config import get_settings
from trd.models import HUMAN_STRATEGY
from trd.notify.messages import streak_message
from trd.notify.privacy import guard
from trd.services.record import BUCKETS, ENGINE, HUMAN, BucketRecord, Tally, WinLoss, win_loss
from trd.services.streaks import (
    STATE_FILENAME,
    BucketSeen,
    MomentKind,
    StreakMoment,
    StreakState,
    load_state,
    state_of,
    streak_moments,
)

from .test_engine_live import MONDAY
from .test_win_loss import _trade, engine

__all__ = ["engine"]

D = Decimal


def _record(green=(0, 0), **tallies: Tally) -> WinLoss:
    buckets = {b: BucketRecord(today=Tally(), all=tallies.get(b, Tally())) for b in BUCKETS}
    return WinLoss(
        on=date(2026, 12, 18),
        buckets=buckets,
        total=BucketRecord(today=Tally(), all=tallies.get("total", Tally())),
        green_days=green[0],
        best_green_days=green[1],
    )


def _seen(**buckets: BucketSeen) -> StreakState:
    return StreakState(buckets=buckets)


def _w(run: int, best: int, net: str = "0") -> Tally:
    return Tally(streak=f"W{run}", best_win_run=best, run_net=D(net))


def test_milestone_when_a_win_run_reaches_five():
    before = _seen(engine=BucketSeen(streak="W4", best_win_run=9))
    moments = streak_moments(before, _record(engine=_w(5, 9)))
    assert moments == [StreakMoment(kind=MomentKind.MILESTONE, bucket=ENGINE, run=5)]
    # Already past it: nothing new at W6.
    again = _seen(engine=BucketSeen(streak="W5", best_win_run=9))
    assert streak_moments(again, _record(engine=_w(6, 9))) == []


def test_two_closes_in_one_check_still_cross_the_milestone():
    before = _seen(engine=BucketSeen(streak="W9", best_win_run=12))
    assert [m.run for m in streak_moments(before, _record(engine=_w(11, 12)))] == [11]


def test_new_best_replaces_the_milestone_line():
    before = _seen(human=BucketSeen(streak="W9", best_win_run=9))
    moments = streak_moments(before, _record(human=_w(10, 10)))
    assert moments == [StreakMoment(kind=MomentKind.NEW_BEST, bucket=HUMAN, run=10)]


def test_short_new_best_is_not_news():
    before = _seen(engine=BucketSeen(streak="W1", best_win_run=1))
    assert streak_moments(before, _record(engine=_w(2, 2))) == []


def test_ended_run_of_five_plus_names_what_it_made():
    before = _seen(engine=BucketSeen(streak="W6", run_net=D("14.20"), best_win_run=9))
    now = _record(engine=Tally(streak="L1", best_win_run=9, run_net=D("-3")))
    assert streak_moments(before, now) == [
        StreakMoment(kind=MomentKind.ENDED, bucket=ENGINE, run=6, net=D("14.20"))
    ]
    # A short run ending says nothing.
    short = _seen(engine=BucketSeen(streak="W4", best_win_run=9))
    assert streak_moments(short, now) == []


def test_total_row_repeating_a_bucket_is_dropped():
    before = _seen(
        engine=BucketSeen(streak="W4", best_win_run=9),
        total=BucketSeen(streak="W4", best_win_run=9),
    )
    moments = streak_moments(before, _record(engine=_w(5, 9), total=_w(5, 9)))
    assert [m.bucket for m in moments] == [ENGINE]


def test_green_day_best():
    before = StreakState(green_days=2, best_green_days=2)
    assert streak_moments(before, _record(green=(3, 3))) == [
        StreakMoment(kind=MomentKind.GREEN_BEST, bucket="days", run=3)
    ]
    # Tying the old best, or a best that is not the current run, is not news.
    assert streak_moments(StreakState(best_green_days=3), _record(green=(3, 3))) == []


def test_message_is_private_safe_and_names_each_moment():
    text = streak_message(
        [
            StreakMoment(kind=MomentKind.NEW_BEST, bucket=HUMAN, run=10),
            StreakMoment(kind=MomentKind.MILESTONE, bucket=ENGINE, run=5),
            StreakMoment(kind=MomentKind.ENDED, bucket="total", run=6, net=D("14.2")),
            StreakMoment(kind=MomentKind.GREEN_BEST, bucket="days", run=3),
        ],
        "live",
    )
    assert "new record — 10 straight wins" in text
    assert "5 straight wins" in text
    assert "ended at 6 — +$14.20 over the run" in text
    assert "Green days: new record — 3 in a row" in text
    guard(text)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    # The state file lands beside the database: keep it in this test's home.
    monkeypatch.setenv("TRD_HOME", str(tmp_path))


@pytest.fixture
def sent(monkeypatch):
    messages: list[str] = []

    def fake_send(batch, alert=False, live=False, kind=""):
        assert alert
        messages.extend(batch)
        return True

    monkeypatch.setattr(cli, "_send", fake_send)
    return messages


def _wins(engine, conn, n: int, start) -> None:
    for i in range(n):
        _trade(engine, conn, "momentum", "105", start + timedelta(minutes=i))


def test_first_check_records_silently_then_announces_once(engine, conn, sent):
    _wins(engine, conn, 4, MONDAY - timedelta(days=3))
    path = get_settings().db_path.parent / STATE_FILENAME
    cli._notify_streaks(engine, "live")
    assert sent == []  # a deploy never announces a run already going
    assert load_state(path) == state_of(win_loss(engine, date.today()))

    _wins(engine, conn, 1, MONDAY)
    cli._notify_streaks(engine, "live")
    cli._notify_streaks(engine, "live")  # the next scan: nothing twice
    assert len(sent) == 1
    assert "new record — 5 straight wins" in sent[0]


def test_failed_send_is_retried(engine, conn, monkeypatch):
    _trade(engine, conn, HUMAN_STRATEGY, "105", MONDAY - timedelta(days=3))
    cli._notify_streaks(engine, "live")
    _wins(engine, conn, 5, MONDAY)
    tries: list[str] = []
    monkeypatch.setattr(
        cli, "_send", lambda b, alert=False, live=False, kind="": tries.extend(b) or False
    )
    cli._notify_streaks(engine, "live")
    cli._notify_streaks(engine, "live")
    assert len(tries) == 2  # not delivered, so the state did not move on

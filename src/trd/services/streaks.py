"""Streak alerts on a live engine (SB-2198): the moments, not every win.

Built on the win/loss record (SB-2197). Each check compares the record now with
the record last seen, and names what changed:

- a win streak reaching a milestone (5, 10, 15 ...);
- a win streak setting a new best ("10 straight wins, a new record");
- a win streak of `ENDED_MIN`+ ending, with what the run made;
- the green-day run setting a new best.

What was last seen lives in a small file in the engine home (as the exit nudges
do), so a re-run or the next scan says nothing twice. The caller stores the new
state only once the message is delivered (or there was nothing to say), so a
send that failed is tried again on the next check. With no file yet the first
check only records where things stand: a deploy must not announce a streak that
was already running.

Display only. Nothing that trades reads a streak — sizing, stops and entries
ignore it. At the engine's win rate a run of wins is mostly chance, and a rule
that leaned on one would be trading noise.
"""

from __future__ import annotations

import contextlib
import json
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ValidationError

from trd.services.record import BUCKETS, Tally, WinLoss

STATE_FILENAME = ".streak-alerts.json"
MILESTONE_EVERY = 5
# A run shorter than this is not news when it sets a best or when it ends.
NEW_BEST_MIN = 3
ENDED_MIN = 5
GREEN_BEST_MIN = 2
TOTAL = "total"


class MomentKind(StrEnum):
    MILESTONE = "milestone"
    NEW_BEST = "new_best"
    ENDED = "ended"
    GREEN_BEST = "green_best"


class StreakMoment(BaseModel):
    kind: MomentKind
    bucket: str  # engine | human | by_hand | total; "days" for green days
    run: int
    net: Decimal | None = None  # what an ended run made


class BucketSeen(BaseModel):
    streak: str | None = None
    run_net: Decimal = Decimal(0)
    best_win_run: int = 0


class StreakState(BaseModel):
    buckets: dict[str, BucketSeen] = {}
    green_days: int = 0
    best_green_days: int = 0


def state_of(record: WinLoss) -> StreakState:
    tallies = {b: record.buckets[b].all for b in BUCKETS} | {TOTAL: record.total.all}
    return StreakState(
        buckets={
            name: BucketSeen(streak=t.streak, run_net=t.run_net, best_win_run=t.best_win_run)
            for name, t in tallies.items()
        },
        green_days=record.green_days,
        best_green_days=record.best_green_days,
    )


def _wins(streak: str | None) -> int:
    return int(streak[1:]) if streak and streak.startswith("W") else 0


def _bucket_moments(name: str, before: BucketSeen, now: Tally) -> list[StreakMoment]:
    was, run = _wins(before.streak), _wins(now.streak)
    # The same run went on when it is still a win run at least as long; anything
    # else means the old run ended (a loss came, perhaps followed by new wins).
    continued = was > 0 and run >= was
    moments: list[StreakMoment] = []
    if was >= ENDED_MIN and not continued:
        moments.append(
            StreakMoment(kind=MomentKind.ENDED, bucket=name, run=was, net=before.run_net)
        )
    if now.best_win_run > before.best_win_run and run == now.best_win_run >= NEW_BEST_MIN:
        moments.append(StreakMoment(kind=MomentKind.NEW_BEST, bucket=name, run=run))
    elif run >= MILESTONE_EVERY and run // MILESTONE_EVERY > (was if continued else 0) // (
        MILESTONE_EVERY
    ):
        moments.append(StreakMoment(kind=MomentKind.MILESTONE, bucket=name, run=run))
    return moments


def streak_moments(before: StreakState, record: WinLoss) -> list[StreakMoment]:
    """What changed between the record last seen and this one. Pure.

    The all-trades row repeats a bucket's moment whenever one bucket carried the
    whole run, so a total moment identical to a bucket's (same kind, same run)
    is left out."""
    moments: list[StreakMoment] = []
    for name in BUCKETS:
        moments += _bucket_moments(
            name, before.buckets.get(name, BucketSeen()), record.buckets[name].all
        )
    for moment in _bucket_moments(TOTAL, before.buckets.get(TOTAL, BucketSeen()), record.total.all):
        if not any(m.kind == moment.kind and m.run == moment.run for m in moments):
            moments.append(moment)
    if (
        record.best_green_days > before.best_green_days
        and record.green_days == record.best_green_days >= GREEN_BEST_MIN
    ):
        moments.append(
            StreakMoment(kind=MomentKind.GREEN_BEST, bucket="days", run=record.green_days)
        )
    return moments


def load_state(path: Path) -> StreakState | None:
    """None = never checked here (or unreadable): record, announce nothing."""
    try:
        return StreakState.model_validate_json(path.read_text())
    except (OSError, ValueError, ValidationError):
        return None


def save_state(path: Path, state: StreakState) -> None:
    with contextlib.suppress(OSError):
        path.write_text(json.dumps(state.model_dump(mode="json")))

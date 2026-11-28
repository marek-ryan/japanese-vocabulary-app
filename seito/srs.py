"""SM-2 scheduling, counted in calendar days.

A correct answer is graded as SM-2 quality 4, which leaves the ease where it
is. A wrong answer starts the word over with its ease down by 0.2, and it
stays due that day until it is typed right. A late answer, one whose time
ran out, does the same but keeps its ease, and counts against its accuracy
like a wrong one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from enum import Enum

DEFAULT_EASE = 2.5
MIN_EASE = 1.3
EASE_PENALTY = 0.2
FIRST_INTERVAL = 1
SECOND_INTERVAL = 6
MAX_INTERVAL = 365
MASTERED_INTERVAL = 21
DIFFICULT_ACCURACY = 0.7


class Outcome(str, Enum):
    """How one answer went. LATE means its time ran out."""

    RIGHT = "right"
    WRONG = "wrong"
    LATE = "late"


@dataclass(frozen=True)
class Progress:
    """What Seito knows about one word."""

    word_id: int
    interval: int = 0
    reps: int = 0
    ease: float = DEFAULT_EASE
    due: date | None = None
    last_reviewed: datetime | None = None
    seen: int = 0
    correct: int = 0
    wrong: int = 0
    introduced: date | None = None
    late: int = 0

    def is_due(self, today: date) -> bool:
        return self.due is None or self.due <= today

    @property
    def relearning(self) -> bool:
        """Missed at its last review and not typed right since."""
        return (
            self.reps == 0
            and self.last_reviewed is not None
            and self.due is not None
            and self.due <= self.last_reviewed.date()
        )

    def relearning_on(self, day: date) -> bool:
        """True if the word was missed on `day` and not typed right since."""
        return (
            self.relearning
            and self.last_reviewed is not None
            and self.last_reviewed.date() == day
        )

    @property
    def accuracy(self) -> float | None:
        return self.correct / self.seen if self.seen else None

    @property
    def is_difficult(self) -> bool:
        accuracy = self.accuracy
        return accuracy is not None and accuracy < DIFFICULT_ACCURACY

    @property
    def is_mastered(self) -> bool:
        return self.interval >= MASTERED_INTERVAL

    def introduced_on(self, day: date) -> bool:
        """True if the word was graded for the first time on `day`."""
        return self.introduced == day


def next_interval(interval: int, reps: int, ease: float) -> int:
    """Days until the next review after a correct answer."""
    if reps == 0:
        return FIRST_INTERVAL
    if reps == 1:
        return SECOND_INTERVAL
    # Round first so float noise such as 10 * 1.3 = 13.000000000000002
    # does not push the ceiling up a whole day.
    grown = math.ceil(round(interval * ease, 6))
    return min(max(grown, FIRST_INTERVAL), MAX_INTERVAL)


def review(progress: Progress, outcome: Outcome, now: datetime) -> Progress:
    """Grade one answer and return the updated progress."""
    today = now.date()
    if outcome is Outcome.RIGHT:
        interval = next_interval(
            progress.interval, progress.reps, progress.ease,
        )
        reps = progress.reps + 1
        ease = progress.ease
        due = today + timedelta(days=interval)
    else:
        interval = FIRST_INTERVAL
        reps = 0
        ease = progress.ease
        if outcome is Outcome.WRONG:
            ease = round(max(progress.ease - EASE_PENALTY, MIN_EASE), 2)
        due = today
    return replace(
        _counted(progress, outcome),
        interval=interval,
        reps=reps,
        ease=ease,
        due=due,
        last_reviewed=now.replace(microsecond=0),
        introduced=today if progress.seen == 0 else progress.introduced,
    )


def practice(progress: Progress, outcome: Outcome) -> Progress:
    """Count an answer towards a word's accuracy and leave its schedule."""
    return _counted(progress, outcome)


def relearn(progress: Progress) -> Progress:
    """Settle a missed word typed right: due the day after the miss.

    Nothing else changes, as a retry is not a review.
    """
    missed = progress.last_reviewed
    if not progress.relearning or missed is None:
        return progress
    return replace(
        progress, due=missed.date() + timedelta(days=FIRST_INTERVAL),
    )


def _counted(progress: Progress, outcome: Outcome) -> Progress:
    return replace(
        progress,
        seen=progress.seen + 1,
        correct=progress.correct + (outcome is Outcome.RIGHT),
        wrong=progress.wrong + (outcome is Outcome.WRONG),
        late=progress.late + (outcome is Outcome.LATE),
    )

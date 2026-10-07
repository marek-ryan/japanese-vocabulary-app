"""SM-2 scheduling, counted in calendar days.

A correct answer is graded as SM-2 quality 4, which leaves the ease where it
is. A wrong answer starts the word over: due tomorrow, ease down by 0.2.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

DEFAULT_EASE = 2.5
MIN_EASE = 1.3
EASE_PENALTY = 0.2
FIRST_INTERVAL = 1
SECOND_INTERVAL = 6
MAX_INTERVAL = 365
MASTERED_INTERVAL = 21
DIFFICULT_ACCURACY = 0.7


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

    def is_due(self, today: date) -> bool:
        return self.due is None or self.due <= today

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


def review(progress: Progress, correct: bool, now: datetime) -> Progress:
    """Grade one answer and return the updated progress."""
    today = now.date()
    if correct:
        interval = next_interval(
            progress.interval, progress.reps, progress.ease,
        )
        reps = progress.reps + 1
        ease = progress.ease
    else:
        interval = FIRST_INTERVAL
        reps = 0
        ease = round(max(progress.ease - EASE_PENALTY, MIN_EASE), 2)
    return replace(
        progress,
        interval=interval,
        reps=reps,
        ease=ease,
        due=today + timedelta(days=interval),
        last_reviewed=now.replace(microsecond=0),
        seen=progress.seen + 1,
        correct=progress.correct + int(correct),
        wrong=progress.wrong + int(not correct),
        introduced=today if progress.seen == 0 else progress.introduced,
    )


def practise(progress: Progress, correct: bool) -> Progress:
    """Count an answer towards a word's accuracy and leave its schedule."""
    return replace(
        progress,
        seen=progress.seen + 1,
        correct=progress.correct + int(correct),
        wrong=progress.wrong + int(not correct),
    )

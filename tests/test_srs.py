from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from seito.srs import (
    DEFAULT_EASE,
    MAX_INTERVAL,
    MIN_EASE,
    Outcome,
    Progress,
    next_interval,
    practice,
    relearn,
    review,
)

RIGHT, WRONG, LATE = Outcome.RIGHT, Outcome.WRONG, Outcome.LATE

NOW = datetime(2026, 10, 6, 21, 30, 15, 123456)


def answer_streak(results: list[bool], start: datetime = NOW) -> Progress:
    """Answer on each due day in turn and return the final state."""
    progress = Progress(word_id=1)
    now = start
    for correct in results:
        progress = review(progress, RIGHT if correct else WRONG, now)
        now = datetime.combine(progress.due, now.time())
    return progress


def test_first_answers_give_1_then_6_days():
    first = review(Progress(1), RIGHT, NOW)
    assert (first.interval, first.reps, first.due) == (1, 1, date(2026, 10, 7))
    second = review(first, RIGHT, NOW + timedelta(days=1))
    assert (second.interval, second.reps) == (6, 2)
    assert second.due == date(2026, 10, 13)


def test_later_intervals_grow_by_ease():
    progress = answer_streak([True] * 4)
    assert progress.interval == 38  # 1, 6, ceil(6 * 2.5) = 15, ceil(37.5)
    assert progress.reps == 4


def test_correct_answer_keeps_ease():
    assert answer_streak([True] * 8).ease == DEFAULT_EASE


def test_interval_is_capped():
    progress = answer_streak([True] * 12)
    assert progress.interval == MAX_INTERVAL
    assert progress.due == progress.last_reviewed.date() + timedelta(
        days=MAX_INTERVAL,
    )


def test_a_right_streak_follows_the_chosen_schedule():
    # 1 and 6 days, then times 2.5 rounded up, capped at a year.
    intervals = [answer_streak([True] * n).interval for n in range(1, 9)]
    assert intervals == [1, 6, 15, 38, 95, 238, 365, 365]


def test_wrong_answer_starts_over():
    learned = answer_streak([True] * 4)
    missed = review(learned, WRONG, NOW)
    assert (missed.interval, missed.reps) == (1, 0)
    assert missed.ease == pytest.approx(DEFAULT_EASE - 0.2)
    assert missed.due == NOW.date()
    again = review(missed, RIGHT, NOW + timedelta(days=1))
    assert again.interval == 1


def test_ease_never_drops_below_floor():
    assert answer_streak([False] * 10).ease == MIN_EASE


def test_ease_stays_tidy():
    eases = {answer_streak([False] * n).ease for n in range(1, 8)}
    assert eases == {2.3, 2.1, 1.9, 1.7, 1.5, 1.3}


def test_float_noise_does_not_add_a_day():
    assert next_interval(10, 2, 1.3) == 13
    assert next_interval(20, 3, 2.3) == 46


def test_due_counts_calendar_days():
    late_night = datetime(2026, 10, 6, 23, 59)
    progress = review(Progress(1), RIGHT, late_night)
    assert not progress.is_due(date(2026, 10, 6))
    assert progress.is_due(date(2026, 10, 7))
    morning = datetime(2026, 10, 7, 0, 1)
    assert progress.is_due(morning.date())


def test_counters_and_timestamp():
    progress = review(review(Progress(1), WRONG, NOW), RIGHT, NOW)
    assert (progress.seen, progress.correct, progress.wrong) == (2, 1, 1)
    assert progress.last_reviewed == NOW.replace(microsecond=0)


def test_review_returns_a_new_state():
    start = Progress(1)
    review(start, RIGHT, NOW)
    assert start == Progress(1)


def test_difficult_and_mastered():
    assert not Progress(1).is_difficult
    assert Progress(1, seen=10, correct=6).is_difficult
    assert not Progress(1, seen=10, correct=7).is_difficult
    assert Progress(1, interval=21).is_mastered
    assert not Progress(1, interval=20).is_mastered


def test_introduced_on_first_grade_day_only():
    first = review(Progress(1), WRONG, NOW)
    assert first.introduced == NOW.date()
    assert first.introduced_on(NOW.date())
    assert not first.introduced_on(NOW.date() + timedelta(days=1))
    second = review(first, RIGHT, NOW + timedelta(days=1))
    assert second.introduced == NOW.date()
    assert not second.introduced_on((NOW + timedelta(days=1)).date())


def test_practice_on_the_first_day_keeps_the_word_introduced():
    first = review(Progress(1), WRONG, NOW)
    practiced = practice(first, RIGHT)
    assert practiced.introduced_on(NOW.date())
    assert (practiced.seen, practiced.correct, practiced.wrong) == (2, 1, 1)


def test_practice_leaves_the_schedule_alone():
    learned = answer_streak([True] * 3)
    after = practice(learned, WRONG)
    assert (after.seen, after.correct, after.wrong) == (4, 3, 1)
    assert replace(
        after, seen=learned.seen, correct=learned.correct, wrong=learned.wrong,
    ) == learned


def test_imported_words_are_not_introduced_again():
    imported = Progress(1, interval=1, reps=1, seen=2, correct=1, wrong=1)
    assert review(imported, RIGHT, NOW).introduced is None


def test_late_answer_stays_due_today_and_keeps_ease():
    learned = answer_streak([True, False, True, True])
    late = review(learned, LATE, NOW)
    assert (late.interval, late.reps, late.ease) == (1, 0, learned.ease)
    assert learned.ease < DEFAULT_EASE
    assert late.due == NOW.date()
    assert late.last_reviewed == NOW.replace(microsecond=0)
    assert (late.seen, late.correct, late.wrong, late.late) == (
        learned.seen + 1, learned.correct, learned.wrong, 1,
    )


def test_late_first_answer_introduces_the_word():
    late = review(Progress(1), LATE, NOW)
    assert late.introduced_on(NOW.date())
    assert late.ease == DEFAULT_EASE


def test_late_answers_count_against_accuracy():
    progress = Progress(1, seen=10, correct=6, late=4)
    assert progress.accuracy == pytest.approx(0.6)
    assert progress.is_difficult


def test_practice_counts_a_late_answer_only():
    learned = answer_streak([True] * 3)
    after = practice(learned, LATE)
    assert (after.seen, after.correct, after.wrong, after.late) == (4, 3, 0, 1)
    assert replace(after, seen=learned.seen, late=0) == learned


def test_relearn_makes_a_missed_word_due_the_next_day():
    missed = review(answer_streak([True] * 3), WRONG, NOW)
    settled = relearn(missed)
    assert settled == replace(missed, due=NOW.date() + timedelta(days=1))
    assert not settled.relearning


def test_relearn_leaves_a_settled_word_alone():
    right = answer_streak([True] * 3)
    old_rule = replace(
        review(right, WRONG, NOW), due=NOW.date() + timedelta(days=1),
    )
    settled = relearn(review(right, LATE, NOW))
    for progress in (right, old_rule, settled):
        assert relearn(progress) == progress


def test_relearning_only_after_a_miss_that_day():
    learned = answer_streak([True] * 3)
    today = NOW.date()
    for outcome in (WRONG, LATE):
        missed = review(learned, outcome, NOW)
        assert missed.relearning_on(today)
        # Still not typed right the next day, but not missed on that day.
        assert missed.relearning
        assert not missed.relearning_on(today + timedelta(days=1))

    not_relearning = [
        review(learned, RIGHT, NOW),
        replace(
            review(learned, WRONG, NOW), due=today + timedelta(days=1),
        ),
        practice(learned, WRONG),
        Progress(1, reps=2, due=today, last_reviewed=NOW),
        Progress(1),
        Progress(1, last_reviewed=NOW),
    ]
    for progress in not_relearning:
        assert not progress.relearning
        assert not progress.relearning_on(today)

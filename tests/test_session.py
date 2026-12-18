import random
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from seito import labels
from seito.session import (
    MAX_REQUEUE_GAP,
    MIN_REQUEUE_GAP,
    TIMER_SECONDS,
    TIMER_WARNING,
    Countdown,
    HistoryNotSaved,
    InvalidRange,
    NothingToStudy,
    SessionError,
    Settings,
    Show,
    Status,
    TimerLevel,
    build_overview,
    build_word_rows,
    difficult_rows,
    parse_range,
    start_session,
    word_row_matches,
)
from seito.srs import Outcome, Progress, review
from seito.store import Mode, Store, StoreError

RANGE_1_10 = Settings(mode=Mode.RANGE, range_start=1, range_end=10)


def begin(words, store, clock, settings, seed=1):
    return start_session(
        words, store, settings, clock=clock, rng=random.Random(seed),
    )


def answer_all(session, clock=None):
    """Type every word correctly until the session ends."""
    while (word := session.current) is not None:
        session.submit(word.kana)
        if clock is not None:
            clock.advance(seconds=5)


def gap_after(session, answer):
    """Answer the current word, then count the words asked before it returns."""
    word = session.current
    session.submit(answer)
    gap = 0
    while session.current != word:
        session.submit(session.current.kana)
        gap += 1
    return gap


def asked_order(session):
    """Answer every word right and return the ids in the order asked."""
    asked = []
    while (word := session.current) is not None:
        asked.append(word.id)
        session.submit(word.kana)
    return asked


def learned(word_id, due, **fields):
    return Progress(
        word_id=word_id,
        interval=fields.pop("interval", 6),
        reps=fields.pop("reps", 2),
        due=due,
        last_reviewed=datetime.combine(due, datetime.min.time())
        - timedelta(days=6),
        seen=fields.pop("seen", 2),
        correct=fields.pop("correct", 2),
        wrong=fields.pop("wrong", 0),
        **fields,
    )


# ----------------------------------------------------------------------
# Range drills
# ----------------------------------------------------------------------


def test_range_asks_exactly_its_words_including_the_first(
    words, store, clock,
):
    session = begin(words, store, clock, RANGE_1_10)
    asked = set()
    while (word := session.current) is not None:
        asked.add(word.id)
        session.submit(word.kana)
    assert asked == set(range(1, 11))
    assert session.summary.answers == 10
    assert session.summary.completed


def test_single_word_range(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=5, range_end=5)
    session = begin(words, store, clock, settings)
    assert session.total == 1
    assert session.current.id == 5


def test_duplicate_entry_is_asked_once(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=350, range_end=510)
    session = begin(words, store, clock, settings)
    asked = []
    while (word := session.current) is not None:
        asked.append(word.japanese)
        session.submit(word.kana)
    assert asked.count("何") == 1
    assert len(asked) == 161 - 1


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("0", "10", "at least 1"),
        ("1", "1001", "at most 1000"),
        ("11", "10", "larger than To"),
        ("-3", "10", "at least 1"),
        ("one", "10", "whole numbers"),
        ("", "10", "whole numbers"),
        ("1.5", "10", "whole numbers"),
    ],
)
def test_bad_ranges_are_explained(words, start, end, message):
    with pytest.raises(InvalidRange, match=message):
        parse_range(start, end, words)


def test_range_fields_accept_spaces_and_full_width_digits(words):
    assert parse_range(" 1 ", "１０", words) == (1, 10)


@pytest.mark.parametrize("text", ["1_0", "\u0663", "+5", "1e2", "５ ０"])
def test_range_fields_take_plain_digits_only(words, text):
    with pytest.raises(InvalidRange, match="whole numbers"):
        parse_range(text, "100", words)


def test_range_settings_are_checked_too(words, store, clock):
    with pytest.raises(InvalidRange):
        begin(words, store, clock, replace(RANGE_1_10, range_end=2000))


def test_range_order_is_shuffled(words, store, clock):
    firsts = {
        begin(words, store, clock, RANGE_1_10, seed=seed).current.id
        for seed in range(8)
    }
    assert len(firsts) > 1


def test_drill_over_the_repeated_entry_asks_the_studied_one(
    words, store, clock,
):
    # 何 is in the list twice, at 358 and 506. A drill over 506 once 358 is
    # studied asks 358, so the word keeps one schedule.
    first, second = [word.id for word in words if word.japanese == "何"]
    resting = learned(first, clock().date() + timedelta(days=5))
    store.save_progress(resting)
    settings = Settings(mode=Mode.RANGE, range_start=501, range_end=510)
    session = begin(words, store, clock, settings)
    assert session.new_count == 9 and session.review_count == 0
    asked = asked_order(session)
    assert first in asked and second not in asked
    assert store.get_progress(first) == resting
    assert second not in store.all_progress()


def test_range_grades_only_new_or_due_words(words, store, clock):
    today = clock().date()
    resting = learned(1, today + timedelta(days=4))
    due = learned(2, today)
    store.save_progress(resting)
    store.save_progress(due)

    session = begin(words, store, clock, RANGE_1_10)
    assert session.new_count == 8
    assert session.review_count == 1
    graded = {}
    while (word := session.current) is not None:
        result = session.submit(word.kana)
        graded[word.id] = result.graded

    assert graded[1] is False
    assert graded[2] is True
    assert all(graded[i] for i in range(3, 11))
    assert store.get_progress(1) == resting
    assert store.get_progress(2).reps == 3
    assert store.get_progress(3).seen == 1


# ----------------------------------------------------------------------
# Answering
# ----------------------------------------------------------------------


def test_missed_word_comes_back_later(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    missed = session.current
    assert MIN_REQUEUE_GAP <= gap_after(session, "まちがい") <= MAX_REQUEUE_GAP
    retry = session.submit(missed.kana)
    assert retry.correct and not retry.first_attempt
    answer_all(session)
    assert session.summary.answers == 11
    assert session.summary.mistakes == 1
    assert session.summary.first_try == 9


def test_missed_word_comes_back_at_a_random_gap(words, store, clock):
    gaps = {
        gap_after(begin(words, store, clock, RANGE_1_10, seed), "まちがい")
        for seed in range(100)
    }
    assert gaps == set(range(MIN_REQUEUE_GAP, MAX_REQUEUE_GAP + 1))


def test_missed_word_comes_back_last_when_few_are_left(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=3)
    for seed in range(20):
        session = begin(words, store, clock, settings, seed)
        missed = session.current
        assert gap_after(session, "まちがい") == 2
        assert session.submit(missed.kana).finished


def test_last_word_missed_comes_straight_back(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=7, range_end=7)
    session = begin(words, store, clock, settings)
    word = session.current
    assert not session.submit("x").finished
    assert session.current == word
    assert session.submit(word.japanese).finished


def test_only_the_first_attempt_is_graded(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    first = session.submit("いいえ")
    assert first.graded and first.first_attempt
    assert store.get_progress(1).due == clock().date()
    second = session.submit("いく")
    assert second.correct and not second.graded
    progress = store.get_progress(1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 1)
    assert progress.interval == 1
    assert progress.due == clock().date() + timedelta(days=1)


def test_blank_input_is_ignored(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    word = session.current
    for blank in ("", " ", "　", "\n"):
        assert session.submit(blank) is None
    assert session.current == word
    assert session.answers == 0
    assert store.get_progress(word.id) is None


def test_trailing_and_full_width_spaces_are_fine(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    first = session.submit(session.current.kana + " ")
    second = session.submit(session.current.kana + "　")
    assert first.correct and second.correct
    assert first.answer == first.word.kana


def test_second_enter_after_an_answer_does_nothing(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    session.submit(session.current.kana)
    following = session.current
    assert session.submit("") is None
    assert session.current == following
    assert session.answers == 1
    assert len(store.sessions()) == 0


def test_katakana_typed_for_hiragana(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    assert session.submit("イク").correct


def test_partner_spelling_is_right_but_the_asked_word_comes_back(
    words, store, clock,
):
    # 女 and 妻 both mean "woman". つま shows that 妻 is known, not 女, so
    # nothing is saved and 女 is asked again until おんな is typed.
    settings = Settings(mode=Mode.RANGE, range_start=395, range_end=395)
    session = begin(words, store, clock, settings)
    result = session.submit("つま")
    assert result.correct and result.borrowed and not result.graded
    assert result.word.japanese == "女"
    assert result.matched.japanese == "妻"
    assert not result.finished
    assert store.all_progress() == {}
    assert session.current.japanese == "女"
    assert labels.answer_state(result) == "again"
    assert labels.verdict(result) == (
        "Right, that is 妻. Another word fits too and comes back."
    )
    assert labels.feedback_words(words, result) == (None, [])

    last = session.submit("おんな")
    assert last.graded and last.first_attempt and last.finished
    assert set(store.all_progress()) == {395}
    summary = session.summary
    assert (summary.words, summary.answers, summary.mistakes) == (1, 2, 0)
    assert summary.first_try == 1


def test_partner_spelling_brings_the_word_back_at_a_random_gap(
    words, store, clock,
):
    settings = Settings(mode=Mode.RANGE, range_start=390, range_end=400)
    gaps = {
        gap_after(session, "つま")
        for seed in range(300)
        if (session := begin(words, store, clock, settings, seed)).current.id
        == 395
    }
    assert len(gaps) > 1
    assert gaps <= set(range(MIN_REQUEUE_GAP, MAX_REQUEUE_GAP + 1))


def test_sibling_already_credited_brings_the_other_word_back(
    words, store, clock,
):
    # おんな grades 女. Typed again for 妻, it only shows that 女 is known,
    # so 妻 comes back until つま is typed.
    settings = Settings(mode=Mode.RANGE, range_start=395, range_end=396)
    session = next(
        session for seed in range(20)
        if (session := begin(words, store, clock, settings, seed)).current.id
        == 395
    )
    assert session.submit("おんな").graded
    again = session.submit("おんな")
    assert again.correct and again.borrowed and not again.graded
    assert again.word.japanese == "妻" and not again.finished
    assert set(store.all_progress()) == {395}
    assert session.current.japanese == "妻"
    assert session.done == 1
    # つま is not shown, so typing it next is still a first attempt.
    assert labels.answer_state(again) == "again"
    assert labels.verdict(again) == (
        "Right, that is 女. Another word fits too and comes back."
    )
    assert labels.feedback_words(words, again) == (None, [])

    last = session.submit("つま")
    assert last.graded and last.first_attempt and last.finished
    assert set(store.all_progress()) == {395, 396}
    summary = session.summary
    assert (summary.words, summary.answers, summary.mistakes) == (2, 3, 0)
    assert summary.first_try == 2


def test_neither_word_is_scheduled_on_the_other_spelling(
    words, store, clock,
):
    # おんな typed for 妻 and then つま typed for 女 are both right, but
    # each word is only scheduled once its own spelling is typed.
    settings = Settings(mode=Mode.RANGE, range_start=395, range_end=396)
    session = next(
        session for seed in range(20)
        if (session := begin(words, store, clock, settings, seed)).current.id
        == 396
    )
    first = session.submit("おんな")
    assert first.correct and first.borrowed and not first.graded
    assert first.matched.id == 395
    assert session.current.id == 395

    again = session.submit("つま")
    assert again.correct and again.borrowed and not again.graded
    assert store.all_progress() == {}
    assert session.current.id == 396

    assert session.submit("つま").graded
    last = session.submit("おんな")
    assert last.graded and last.first_attempt and last.finished
    assert set(store.all_progress()) == {395, 396}
    summary = session.summary
    assert (summary.answers, summary.mistakes, summary.first_try) == (4, 0, 2)


def test_review_needs_its_own_spelling_with_the_other_word_unstudied(
    words, store, clock,
):
    # 誰 was never studied. だれ still doesn't count for どなた, which could
    # otherwise reach mastered without ever being typed.
    settings = Settings(mode=Mode.RANGE, range_start=721, range_end=721)
    drill = begin(words, store, clock, settings)
    assert drill.submit("だれ").borrowed
    assert drill.submit("どなた").graded
    clock.advance(days=1)
    review = begin(words, store, clock, Settings(categories=frozenset()))
    assert review.current.id == 721
    result = review.submit("だれ")
    assert result.correct and result.borrowed and not result.graded
    assert store.get_progress(721).reps == 1
    assert store.get_progress(89) is None


def test_sibling_studied_before_brings_the_other_word_back(
    words, store, clock,
):
    # 誰 and どなた both mean "who". With 誰 studied in an earlier session,
    # だれ shows that 誰 is known, not どなた, which is asked again.
    studied = learned(89, clock().date() + timedelta(days=30))
    store.save_progress(studied)
    settings = Settings(mode=Mode.RANGE, range_start=721, range_end=721)
    session = begin(words, store, clock, settings)
    result = session.submit("だれ")
    assert result.correct and result.borrowed and not result.graded
    assert result.matched.id == 89
    assert store.get_progress(721) is None
    assert store.get_progress(89) == studied
    assert session.current.id == 721

    again = session.submit("どなた")
    assert again.graded and again.first_attempt and again.finished
    assert store.get_progress(721).seen == 1


def test_review_needs_its_own_spelling_once_the_sibling_is_studied(
    words, store, clock,
):
    today = clock().date()
    store.save_progress(learned(395, today + timedelta(days=30)))
    store.save_progress(learned(396, today))
    settings = Settings(categories=frozenset(), length=5)
    session = begin(words, store, clock, settings)
    assert session.current.id == 396
    result = session.submit("おんな")
    assert result.correct and result.borrowed and not result.graded
    assert store.get_progress(396) == learned(396, today)
    assert session.current.id == 396
    assert labels.feedback_words(words, result) == (None, [])

    # Nothing gave つま away, so this is a real first recall.
    assert session.submit("つま").graded
    assert session.is_finished
    assert store.get_progress(396).reps == 3


def test_answers_after_the_end_are_ignored(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    session.submit("いく")
    assert session.is_finished
    assert session.current is None
    assert session.submit("いく") is None
    assert len(store.sessions()) == 1


# ----------------------------------------------------------------------
# Finishing and stopping
# ----------------------------------------------------------------------


def test_finished_session_is_saved_once(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    started = clock()
    clock.advance(seconds=1)
    session.submit("x")
    answer_all(session, clock)
    rows = store.sessions()
    assert len(rows) == 1
    row = rows[0]
    assert (row.mode, row.range_start, row.range_end) == (Mode.RANGE, 1, 10)
    assert (row.words, row.answers, row.mistakes) == (10, 11, 1)
    assert row.started == started
    assert row.finished > started
    assert row.percent == 90
    assert session.stop() is session.summary
    assert len(store.sessions()) == 1


def test_stop_saves_what_was_done(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    session.submit(session.current.kana)
    session.submit("x")
    summary = session.stop()
    assert not summary.completed
    assert (summary.words, summary.answers, summary.mistakes) == (2, 2, 1)
    assert summary.record is not None
    assert session.current is None
    session.stop()
    assert len(store.sessions()) == 1


def test_stop_without_answers_saves_nothing(words, store, clock, data_dir):
    session = begin(words, store, clock, RANGE_1_10)
    summary = session.stop()
    assert summary.record is None
    assert not data_dir.exists()


def fail_once(monkeypatch, target, name):
    """Make `target.name` raise StoreError on its next call only."""
    real = getattr(target, name)
    calls = []

    def broken(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise StoreError("disk full")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, broken)


def test_failed_save_leaves_the_word_to_answer_again(
    words, store, clock, monkeypatch,
):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=3)
    session = begin(words, store, clock, settings)
    word = session.current
    fail_once(monkeypatch, store, "save_progress")
    with pytest.raises(StoreError):
        session.submit(word.kana)
    assert session.current == word
    assert (session.answers, session.done, session.mistakes) == (0, 0, 0)
    assert store.all_progress() == {}

    retry = session.submit(word.kana)
    assert retry.word == word and retry.first_attempt and retry.graded
    answer_all(session)
    assert set(store.all_progress()) == {1, 2, 3}
    summary = session.summary
    assert (summary.words, summary.answers, summary.mistakes) == (3, 3, 0)


def test_failed_history_row_still_ends_the_session(
    words, store, clock, monkeypatch,
):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    fail_once(monkeypatch, store, "add_session")
    with pytest.raises(StoreError):
        session.submit(session.current.kana)
    assert session.is_finished and session.current is None
    assert session.summary.completed and session.summary.record is None
    assert session.submit("いく") is None
    assert session.stop() is session.summary
    assert store.get_progress(1).seen == 1
    assert store.sessions() == []


def test_failed_history_row_still_gives_the_last_answer(
    words, store, clock, monkeypatch,
):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    word = session.current
    fail_once(monkeypatch, store, "add_session")
    with pytest.raises(HistoryNotSaved, match="disk full") as caught:
        session.submit(word.kana)
    assert isinstance(caught.value, StoreError)
    result = caught.value.result
    assert result.word == word and result.correct and result.finished
    assert result.answer == word.kana and result.graded


# ----------------------------------------------------------------------
# SRS sessions
# ----------------------------------------------------------------------


def test_reviews_come_first(words, store, clock):
    today = clock().date()
    for word_id in (50, 60, 70):
        store.save_progress(learned(word_id, today - timedelta(days=1)))
    store.save_progress(learned(80, today + timedelta(days=3)))

    session = begin(words, store, clock, Settings(length=20))
    assert session.review_count == 3
    assert session.new_count == 10
    first_three = []
    for _ in range(3):
        first_three.append(session.current.id)
        session.submit(session.current.kana)
    assert sorted(first_three) == [50, 60, 70]


def test_new_words_follow_frequency_order(words, store, clock):
    session = begin(words, store, clock, Settings(length=20))
    asked = []
    while (word := session.current) is not None:
        asked.append(word.id)
        session.submit(word.kana)
    assert asked == list(range(1, 11))


def test_new_words_skip_studied_ones_and_respect_categories(
    words, store, clock,
):
    store.save_progress(learned(201, clock().date() + timedelta(days=5)))
    settings = Settings(categories=frozenset({2}), length=5)
    session = begin(words, store, clock, settings)
    asked = []
    while (word := session.current) is not None:
        asked.append(word.id)
        session.submit(word.kana)
    assert asked == [202, 203, 204, 205, 206]


def test_daily_new_word_cap(words, store, clock):
    answer_all(begin(words, store, clock, Settings(length=6)))
    clock.advance(hours=2)
    second = begin(words, store, clock, Settings(length=20))
    assert second.new_count == 4
    assert second.review_count == 0
    answer_all(second)

    clock.advance(hours=1)
    with pytest.raises(NothingToStudy, match="new words have been started"):
        begin(words, store, clock, Settings(length=20))

    clock.advance(days=1)
    tomorrow = begin(words, store, clock, Settings(length=20))
    assert tomorrow.review_count == 10
    assert tomorrow.new_count == 10


def test_words_first_met_in_a_drill_count_towards_the_cap(
    words, store, clock,
):
    drill = Settings(mode=Mode.RANGE, range_start=501, range_end=506)
    answer_all(begin(words, store, clock, drill))
    srs = begin(words, store, clock, Settings(length=20))
    assert srs.new_count == 4
    answer_all(srs)
    with pytest.raises(NothingToStudy, match="drills included"):
        begin(words, store, clock, Settings(length=20))


def test_reviews_fill_the_session_before_new_words(words, store, clock):
    today = clock().date()
    for word_id in range(1, 26):
        store.save_progress(learned(word_id, today - timedelta(days=2)))
    session = begin(words, store, clock, Settings(length=20))
    assert session.review_count == 20
    assert session.new_count == 0


def test_most_overdue_reviews_win(words, store, clock):
    today = clock().date()
    store.save_progress(learned(1, today))
    store.save_progress(learned(2, today - timedelta(days=9)))
    store.save_progress(learned(3, today - timedelta(days=4)))
    session = begin(
        words, store, clock, Settings(length=2, categories=frozenset()),
    )
    ids = {session.current.id}
    session.submit(session.current.kana)
    ids.add(session.current.id)
    assert ids == {2, 3}


def test_due_by_calendar_day(words, store, clock):
    clock.now = datetime(2026, 10, 5, 23, 59)
    first = begin(words, store, clock, Settings(length=1))
    first.submit(first.current.kana)
    clock.now = datetime(2026, 10, 6, 0, 1)
    second = begin(words, store, clock, Settings(length=1))
    assert second.review_count == 1
    assert second.current.id == 1


def test_reviews_are_shuffled(words, store, clock):
    today = clock().date()
    for days, word_id in enumerate(range(1, 9)):
        store.save_progress(learned(word_id, today - timedelta(days=days)))
    settings = Settings(length=8, categories=frozenset())
    firsts = {
        begin(words, store, clock, settings, seed=seed).current.id
        for seed in range(8)
    }
    assert len(firsts) > 1


def test_words_sharing_a_prompt_wait_for_another_session(
    words, store, clock,
):
    assert words.get(396).english == words.get(395).english
    future = clock().date() + timedelta(days=30)
    for word_id in range(201, 395):
        store.save_progress(learned(word_id, future))
    settings = Settings(categories=frozenset({2}), length=4)
    assert asked_order(begin(words, store, clock, settings)) == [
        395, 397, 398, 399,
    ]

    for word_id in (395, 397, 398, 399):
        store.save_progress(learned(word_id, future))
    assert begin(words, store, clock, settings).current.id == 396


def test_due_reviews_sharing_a_prompt_wait_for_another_session(
    words, store, clock,
):
    today = clock().date()
    store.save_progress(learned(395, today))
    store.save_progress(learned(396, today))
    settings = Settings(categories=frozenset(), length=10)
    assert asked_order(begin(words, store, clock, settings)) == [395]
    assert asked_order(begin(words, store, clock, settings)) == [396]


def test_a_repeated_entry_is_not_new_once_studied(words, store, clock):
    first, second = [word.id for word in words if word.japanese == "何"]
    future = clock().date() + timedelta(days=30)
    for word in words.in_categories([1, 2]):
        store.save_progress(learned(word.id, future))
    for word_id in range(401, second):
        store.save_progress(learned(word_id, future))
    assert first < 401
    session = begin(
        words, store, clock, Settings(categories=frozenset({3}), length=1),
    )
    assert session.current.id == second + 1


def test_srs_grades_every_word(words, store, clock):
    session = begin(words, store, clock, Settings(length=3))
    while (word := session.current) is not None:
        assert session.submit(word.kana).graded
    assert len(store.all_progress()) == 3


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        (Settings(categories=frozenset()), "Pick at least one group"),
        (Settings(new_per_day=0), "new words have been started"),
    ],
)
def test_nothing_to_study_is_explained(words, store, clock, settings, message):
    with pytest.raises(NothingToStudy, match=message):
        begin(words, store, clock, settings)


def test_exhausted_category_is_explained(words, store, clock):
    future = clock().date() + timedelta(days=30)
    for word in words.in_categories([5]):
        store.save_progress(learned(word.id, future))
    with pytest.raises(NothingToStudy, match="every word"):
        begin(words, store, clock, Settings(categories=frozenset({5})))


def test_session_length_is_checked(words, store, clock):
    with pytest.raises(SessionError, match="between"):
        begin(words, store, clock, Settings(length=0))


# ----------------------------------------------------------------------
# Difficult words
# ----------------------------------------------------------------------


def test_difficult_mode_picks_low_accuracy_words(words, store, clock):
    today = clock().date()
    store.save_progress(learned(10, today, seen=5, correct=1, wrong=4))
    resting = learned(
        11, today + timedelta(days=3), seen=4, correct=2, wrong=2,
    )
    store.save_progress(resting)
    store.save_progress(learned(12, today, seen=10, correct=9, wrong=1))
    settings = Settings(mode=Mode.DIFFICULT, length=10)
    session = begin(words, store, clock, settings)
    assert session.total == 2
    results = {}
    while (word := session.current) is not None:
        results[word.id] = session.submit(word.kana).graded
    assert results == {10: True, 11: False}
    practiced = store.get_progress(11)
    assert (practiced.seen, practiced.correct) == (5, 3)
    assert replace(practiced, seen=4, correct=2) == resting


def test_difficult_mode_takes_the_weakest_first(words, store, clock):
    future = clock().date() + timedelta(days=3)
    for word_id, correct in ((20, 3), (21, 0), (22, 2), (23, 1)):
        store.save_progress(
            learned(
                word_id, future, seen=5, correct=correct, wrong=5 - correct,
            )
        )
    settings = Settings(mode=Mode.DIFFICULT, length=2)
    session = begin(words, store, clock, settings)
    assert set(asked_order(session)) == {21, 23}


def test_difficult_rows_are_what_the_session_draws_from(
    words, store, clock,
):
    today = clock().date()
    future = today + timedelta(days=3)
    # A difficult word that is also due reads as due in the word list.
    store.save_progress(learned(40, today, seen=5, correct=1, wrong=4))
    store.save_progress(learned(41, future, seen=5, correct=0, wrong=5))
    store.save_progress(learned(42, future, seen=4, correct=2, wrong=2))
    store.save_progress(learned(43, future, seen=8, correct=4, wrong=4))
    store.save_progress(learned(44, future, seen=10, correct=9, wrong=1))
    rows = build_word_rows(words, store, today)
    assert {row.word.id: row.status for row in rows}[40] is Status.DUE

    hard = difficult_rows(rows)
    assert [row.word.id for row in hard] == [41, 40, 43, 42]
    overview = build_overview(words, store, Settings(), today)
    assert len(hard) == overview.difficult
    settings = Settings(mode=Mode.DIFFICULT, length=2)
    session = begin(words, store, clock, settings)
    assert set(asked_order(session)) == {41, 40}


def test_practice_can_take_a_word_off_the_difficult_list(words, store, clock):
    future = clock().date() + timedelta(days=5)
    store.save_progress(learned(30, future, seen=4, correct=1, wrong=3))
    settings = Settings(mode=Mode.DIFFICULT, length=10)
    for _ in range(6):
        answer_all(begin(words, store, clock, settings))
    progress = store.get_progress(30)
    assert not progress.is_difficult
    assert progress.due == future
    with pytest.raises(NothingToStudy):
        begin(words, store, clock, settings)


def test_no_difficult_words_yet(words, store, clock):
    with pytest.raises(NothingToStudy, match="No difficult words"):
        begin(words, store, clock, Settings(mode=Mode.DIFFICULT))


# ----------------------------------------------------------------------
# Missed words
# ----------------------------------------------------------------------

SRS_5 = Settings(length=5)


def miss_then_stop(words, store, clock, settings=SRS_5):
    """Miss the first word of a new session, stop it and return the word."""
    session = begin(words, store, clock, settings)
    word = session.current
    session.submit("まちがい")
    session.stop()
    return word


def test_missed_word_stays_due_today_until_typed_right(words, store, clock):
    today = clock().date()
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    missed_at = clock()
    session.submit("まちがい")
    progress = store.get_progress(1)
    assert progress.due == today and progress.relearning_on(today)

    clock.advance(minutes=1)
    retry = session.submit(session.current.kana)
    assert retry.correct and not retry.graded and retry.finished
    progress = store.get_progress(1)
    assert progress.due == today + timedelta(days=1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 1)
    assert progress.last_reviewed == missed_at


def test_stopped_lesson_leaves_the_missed_word_due_today(words, store, clock):
    today = clock().date()
    word = miss_then_stop(words, store, clock)
    assert build_overview(words, store, Settings(), today).due == 1
    rows = {row.word.id: row for row in build_word_rows(words, store, today)}
    assert rows[word.id].status is Status.DUE

    clock.advance(hours=1)
    session = begin(words, store, clock, SRS_5)
    assert session.review_count == 1
    assert session.current == word


def test_retry_in_a_later_lesson_grades_nothing(words, store, clock):
    word = miss_then_stop(words, store, clock)
    missed = store.get_progress(word.id)
    clock.advance(hours=1)
    session = begin(words, store, clock, SRS_5)
    result = session.submit(word.kana)
    assert result.word == word and result.correct
    assert result.first_attempt and not result.graded
    tomorrow = clock().date() + timedelta(days=1)
    assert store.get_progress(word.id) == replace(missed, due=tomorrow)
    assert session.stop().first_try == 1


def test_wrong_retry_in_a_later_lesson_changes_nothing(words, store, clock):
    word = miss_then_stop(words, store, clock)
    missed = store.get_progress(word.id)
    clock.advance(hours=1)
    session = begin(words, store, clock, Settings(length=10))
    result = session.submit("まちがい")
    assert result.word == word and not result.correct
    assert result.first_attempt and not result.graded
    assert store.get_progress(word.id) == missed
    gap = 0
    while session.current != word:
        session.submit(session.current.kana)
        gap += 1
    assert MIN_REQUEUE_GAP <= gap <= MAX_REQUEUE_GAP
    assert session.stop().mistakes == 1


def test_late_retry_in_a_later_lesson_changes_nothing(words, store, clock):
    word = miss_then_stop(words, store, clock)
    missed = store.get_progress(word.id)
    clock.advance(hours=1)
    session = begin(words, store, clock, SRS_5)
    result = session.time_out()
    assert result.word == word and result.late
    assert result.first_attempt and not result.graded
    assert store.get_progress(word.id) == missed
    assert session.late == 1


def test_borrowed_answer_does_not_settle_a_missed_word(words, store, clock):
    today = clock().date()
    settings = Settings(mode=Mode.RANGE, range_start=395, range_end=395)
    word = miss_then_stop(words, store, clock, settings)
    assert word.japanese == "女"
    missed = store.get_progress(395)

    session = begin(words, store, clock, settings)
    borrowed = session.submit("つま")
    assert borrowed.borrowed and not borrowed.graded
    assert store.get_progress(395) == missed
    last = session.submit("おんな")
    assert last.first_attempt and not last.graded and last.finished
    assert store.get_progress(395).due == today + timedelta(days=1)


def test_missed_word_is_a_retry_in_a_range_drill(words, store, clock):
    word = miss_then_stop(words, store, clock)
    missed = store.get_progress(word.id)
    settings = Settings(
        mode=Mode.RANGE, range_start=word.id, range_end=word.id + 2,
    )
    session = begin(words, store, clock, settings)
    assert session.review_count == 1 and word.id in session.gradable
    graded = {}
    while (current := session.current) is not None:
        graded[current.id] = session.submit(current.kana).graded
    assert graded == {word.id: False, word.id + 1: True, word.id + 2: True}
    tomorrow = clock().date() + timedelta(days=1)
    assert store.get_progress(word.id) == replace(missed, due=tomorrow)


def test_missed_word_is_a_retry_in_a_difficult_drill(words, store, clock):
    today = clock().date()
    store.save_progress(learned(40, today, seen=5, correct=2, wrong=3))
    word = miss_then_stop(words, store, clock)
    assert word.id == 40
    missed = store.get_progress(40)

    session = begin(words, store, clock, Settings(mode=Mode.DIFFICULT))
    assert 40 in session.gradable and 40 not in session.practiced
    result = session.submit(word.kana)
    assert result.first_attempt and not result.graded
    tomorrow = today + timedelta(days=1)
    assert store.get_progress(40) == replace(missed, due=tomorrow)


def test_practiced_words_are_unaffected(words, store, clock):
    resting = learned(
        11, clock().date() + timedelta(days=3), seen=4, correct=2, wrong=2,
    )
    store.save_progress(resting)
    session = begin(words, store, clock, Settings(mode=Mode.DIFFICULT))
    assert session.practiced == {11}
    session.submit("まちがい")
    practiced = store.get_progress(11)
    assert practiced == replace(resting, seen=5, wrong=3)
    assert not practiced.relearning
    assert not session.submit(words.get(11).kana).graded
    assert store.get_progress(11) == practiced


def test_two_windows_grade_a_missed_word_once(words, store, clock, data_dir):
    today = clock().date()
    store.save_progress(learned(5, today))
    settings = Settings(length=1, categories=frozenset())
    with Store(data_dir) as other:
        first = begin(words, store, clock, settings)
        second = begin(words, other, clock, settings)
        word = first.current
        assert first.submit("まちがい").graded
        missed = store.get_progress(5)

        assert not second.submit("まちがい").graded
        assert other.get_progress(5) == missed
        assert not second.submit(word.kana).graded
        settled = replace(missed, due=today + timedelta(days=1))
        assert store.get_progress(5) == settled

        assert not first.submit(word.kana).graded
        assert store.get_progress(5) == settled


def test_two_windows_settle_once(words, store, clock, data_dir):
    today = clock().date()
    store.save_progress(learned(5, today))
    settings = Settings(length=1, categories=frozenset())
    with Store(data_dir) as other:
        first = begin(words, store, clock, settings)
        second = begin(words, other, clock, settings)
        word = first.current
        first.submit("まちがい")
        assert not second.submit(word.kana).graded
        settled = store.get_progress(5)
        assert settled.due == today + timedelta(days=1)

        first.submit("まちがい")
        assert not first.submit(word.kana).graded
        assert store.get_progress(5) == settled


def test_second_window_does_not_grade_a_word_graded_first(
    words, store, clock, data_dir,
):
    store.save_progress(learned(1, clock().date()))
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    with Store(data_dir) as other:
        first = begin(words, store, clock, settings)
        second = begin(words, other, clock, settings)
        assert first.submit(first.current.kana).graded
        graded = store.get_progress(1)
        assert graded.reps == 3

        result = second.submit("まちがい")
        assert result.first_attempt and not result.graded
        assert other.get_progress(1) == graded


def test_second_window_cannot_undo_a_settle(words, store, clock, data_dir):
    store.save_progress(learned(1, clock().date()))
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    with Store(data_dir) as other:
        first = begin(words, store, clock, settings)
        second = begin(words, other, clock, settings)
        word = first.current
        first.submit("まちがい")
        first.submit(word.kana)
        settled = store.get_progress(1)
        assert settled.due == clock().date() + timedelta(days=1)

        result = second.submit("まちがい")
        assert result.first_attempt and not result.graded
        assert other.get_progress(1) == settled


def test_practiced_word_missed_in_another_window_is_a_retry(
    words, store, clock,
):
    clock.now = datetime(2026, 10, 6, 23, 50)
    resting = learned(
        11, date(2026, 10, 9), seen=4, correct=2, wrong=2,
    )
    store.save_progress(resting)
    session = begin(words, store, clock, Settings(mode=Mode.DIFFICULT))
    assert session.practiced == {11}

    # Another window misses it after midnight.
    clock.now = datetime(2026, 10, 7, 0, 5)
    missed = review(resting, Outcome.WRONG, clock())
    store.save_progress(missed)
    assert not session.submit("まちがい").graded
    assert store.get_progress(11) == missed
    assert not session.submit(words.get(11).kana).graded
    assert store.get_progress(11) == replace(missed, due=date(2026, 10, 8))


def test_missed_word_typed_right_after_midnight(words, store, clock):
    clock.now = datetime(2026, 10, 6, 23, 58)
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    word = session.current
    session.submit("まちがい")
    clock.now = datetime(2026, 10, 7, 0, 1)
    retry = session.submit(word.kana)
    assert retry.correct and not retry.graded
    progress = store.get_progress(1)
    assert progress.due == date(2026, 10, 7)
    assert not progress.relearning

    later = begin(words, store, clock, settings)
    assert later.review_count == 1
    assert later.submit(word.kana).graded
    assert store.get_progress(1).reps == 1


def test_unsettled_miss_from_yesterday_is_graded_normally(
    words, store, clock,
):
    word = miss_then_stop(words, store, clock)
    clock.advance(days=1)
    session = begin(words, store, clock, SRS_5)
    assert session.review_count == 1 and session.current == word
    assert session.submit(word.kana).graded
    progress = store.get_progress(word.id)
    assert (progress.seen, progress.correct, progress.reps) == (2, 1, 1)


def test_old_rule_miss_stays_due_tomorrow(words, store, clock):
    today = clock().date()
    old = Progress(
        7, interval=1, ease=2.3, due=today + timedelta(days=1),
        last_reviewed=clock(), seen=3, correct=2, wrong=1,
    )
    store.save_progress(old)
    assert not old.relearning
    assert build_overview(words, store, Settings(), today).due == 0
    session = begin(words, store, clock, SRS_5)
    assert session.review_count == 0
    assert 7 not in asked_order(session)
    assert store.get_progress(7) == old


def test_missed_word_wins_the_review_cut(words, store, clock):
    today = clock().date()
    for word_id in range(1, 6):
        store.save_progress(learned(word_id, today - timedelta(days=5)))
    store.save_progress(learned(10, today))
    range_10 = Settings(mode=Mode.RANGE, range_start=10, range_end=10)
    miss_then_stop(words, store, clock, range_10)
    session = begin(
        words, store, clock, Settings(length=3, categories=frozenset()),
    )
    assert session.review_count == 3
    assert 10 in asked_order(session)


def test_failed_save_of_a_settle_leaves_the_word(
    words, store, clock, monkeypatch,
):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    word = session.current
    session.submit("まちがい")
    missed = store.get_progress(1)
    fail_once(monkeypatch, store, "save_progress")
    with pytest.raises(StoreError):
        session.submit(word.kana)
    assert session.current == word
    assert (session.answers, session.done, session.mistakes) == (1, 0, 1)
    assert store.get_progress(1) == missed

    assert session.submit(word.kana).finished
    assert store.get_progress(1).due == clock().date() + timedelta(days=1)


# ----------------------------------------------------------------------
# Settings and overview
# ----------------------------------------------------------------------


def test_settings_round_trip():
    settings = Settings(
        mode=Mode.RANGE,
        length=30,
        categories=frozenset({2, 4}),
        range_start=11,
        range_end=40,
    )
    assert Settings.from_dict(settings.to_dict()) == settings


def test_bad_saved_settings_fall_back_to_defaults():
    loaded = Settings.from_dict(
        {
            "mode": "mixed",
            "length": "20",
            "categories": [1, 9],
            "range_start": True,
            "range_end": 10**9,
        }
    )
    assert loaded.mode is Mode.SRS
    assert loaded.length == Settings().length
    assert loaded.categories == Settings().categories
    assert loaded.range_start == 1
    assert loaded.range_end == 10**6
    assert Settings.from_dict({}) == Settings()


def test_overview_counts(words, store, clock):
    today = clock().date()
    assert build_overview(words, store, Settings(), today).studied == 0

    store.save_progress(learned(1, today, interval=30))
    store.save_progress(learned(2, today + timedelta(days=2)))
    store.save_progress(
        replace(
            learned(201, today, seen=1, correct=0, wrong=1),
            introduced=today,
        )
    )
    overview = build_overview(words, store, Settings(), today)
    assert overview.studied == 3
    assert overview.due == 2
    assert overview.mastered == 1
    assert overview.difficult == 1
    assert overview.new_today == 9
    assert overview.accuracy == 80
    first, second = overview.categories[:2]
    assert (first.label, first.new) == ("Beginner (1-200)", 198)
    assert (second.number, second.new) == (2, 199)
    assert [c.name for c in overview.categories][-1] == "Expert"


def test_overview_counts_the_repeated_entry_once(words, store, clock):
    today = clock().date()
    for word in words:
        if word.japanese == "何":
            store.save_progress(learned(word.id, today))
    overview = build_overview(words, store, Settings(), today)
    assert (overview.studied, overview.due) == (1, 1)


def test_repeated_entry_is_not_new_in_its_group_once_studied(
    words, store, clock,
):
    first, second = [word.id for word in words if word.japanese == "何"]
    today = clock().date()
    store.save_progress(learned(first, today + timedelta(days=5)))
    overview = build_overview(words, store, Settings(), today)
    group = next(
        info for info in overview.categories
        if info.first <= second <= info.last
    )
    assert group.new == group.last - group.first


def test_overview_ignores_unknown_ids(words, store):
    store.save_progress(learned(5000, date(2026, 1, 1)))
    assert build_overview(words, store, Settings(), date(2026, 10, 6)).due == 0


# ----------------------------------------------------------------------
# Word list
# ----------------------------------------------------------------------


def rows_by_id(words, store, today):
    return {row.word.id: row for row in build_word_rows(words, store, today)}


def shown_ids(rows, today, query="", show=Show.ALL, group=None):
    return [
        row.word.id for row in rows
        if word_row_matches(row, query, show, group, today)
    ]


def test_word_list_starts_with_every_word_new(words, store, clock):
    rows = build_word_rows(words, store, clock().date())
    assert len(rows) == len(words) - 1
    ids = [row.word.id for row in rows]
    assert ids == sorted(ids)
    assert all(row.status is Status.NEW for row in rows)
    assert all(row.progress is None and row.percent is None for row in rows)


def test_word_status_takes_the_first_rule_that_fits(words, store, clock):
    today = clock().date()
    later = today + timedelta(days=5)
    store.save_progress(
        learned(1, today, interval=30, seen=10, correct=2, wrong=8),
    )
    store.save_progress(learned(2, today - timedelta(days=3)))
    store.save_progress(
        learned(3, later, interval=30, seen=10, correct=6, wrong=4),
    )
    store.save_progress(learned(4, later, interval=30))
    store.save_progress(learned(5, later))
    store.save_progress(Progress(6))
    store.save_progress(replace(learned(7, today), due=None))
    rows = rows_by_id(words, store, today)
    assert {word_id: rows[word_id].status for word_id in range(1, 9)} == {
        1: Status.DUE,
        2: Status.DUE,
        3: Status.DIFFICULT,
        4: Status.MASTERED,
        5: Status.LEARNING,
        6: Status.NEW,
        7: Status.DUE,
        8: Status.NEW,
    }


def test_word_list_shows_the_repeated_entry_once(words, store, clock):
    first, second = [word.id for word in words if word.japanese == "何"]
    today = clock().date()
    rows = rows_by_id(words, store, today)
    assert first in rows and second not in rows
    store.save_progress(learned(second, today + timedelta(days=5)))
    # Still in rank order, with the second 何 where the first was.
    ids = [row.word.id for row in build_word_rows(words, store, today)]
    assert ids == sorted(ids)
    rows = rows_by_id(words, store, today)
    assert first not in rows
    assert rows[second].status is Status.LEARNING
    assert len(rows) == len(words) - 1


def test_word_list_ignores_unknown_ids(words, store, clock):
    store.save_progress(learned(5000, date(2026, 1, 1)))
    rows = build_word_rows(words, store, clock().date())
    assert len(rows) == len(words) - 1
    assert all(row.status is Status.NEW for row in rows)


def test_word_row_accuracy_rounds_down_like_the_tile(words, store, clock):
    today = clock().date()
    store.save_progress(learned(1, today, seen=3, correct=2, wrong=1))
    rows = rows_by_id(words, store, today)
    assert rows[1].percent == 66
    assert rows[2].percent is None


@pytest.mark.parametrize(
    "query", ["行く", "いく", "イク", "ｲｸ", "  go ", "GO", "ｇｏ"],
)
def test_word_search_reads_kanji_kana_and_english(words, store, clock, query):
    today = clock().date()
    rows = build_word_rows(words, store, today)
    assert 1 in shown_ids(rows, today, query)
    assert 2 not in shown_ids(rows, today, query)


def test_word_search_finds_part_of_the_english(words, store, clock):
    today = clock().date()
    rows = build_word_rows(words, store, today)
    assert 2 in shown_ids(rows, today, "LOOK")
    assert shown_ids(rows, today, "zzz") == []
    assert len(shown_ids(rows, today, " 　")) == len(rows)


def test_word_search_by_rank(words, store, clock):
    today = clock().date()
    rows = build_word_rows(words, store, today)
    assert shown_ids(rows, today, "12") == [12]
    assert shown_ids(rows, today, "１２") == [12]
    # The second 何, listed under the first.
    assert shown_ids(rows, today, "506") == []


def test_show_filters_follow_the_progress_tiles(words, store, clock):
    today = clock().date()
    later = today + timedelta(days=5)
    store.save_progress(
        learned(1, today, interval=30, seen=10, correct=2, wrong=8),
    )
    store.save_progress(learned(2, later, seen=10, correct=2, wrong=8))
    store.save_progress(learned(3, later, interval=30))
    store.save_progress(learned(4, later))
    rows = build_word_rows(words, store, today)
    assert shown_ids(rows, today, show=Show.STUDIED) == [1, 2, 3, 4]
    assert shown_ids(rows, today, show=Show.DUE) == [1]
    assert shown_ids(rows, today, show=Show.DIFFICULT) == [1, 2]
    assert shown_ids(rows, today, show=Show.MASTERED) == [1, 3]
    new = shown_ids(rows, today, show=Show.NEW)
    assert len(new) == len(rows) - 4 and new[0] == 5
    assert len(shown_ids(rows, today, show=Show.ALL)) == len(rows)
    assert shown_ids(rows, later, show=Show.DUE) == [1, 2, 3, 4]


def test_word_never_answered_is_new_not_due(words, store, clock):
    today = clock().date()
    store.save_progress(Progress(6))
    rows = build_word_rows(words, store, today)
    assert 6 in shown_ids(rows, today, show=Show.NEW)
    assert shown_ids(rows, today, show=Show.DUE) == []
    assert shown_ids(rows, today, show=Show.STUDIED) == []


def test_group_filter(words, store, clock):
    today = clock().date()
    rows = build_word_rows(words, store, today)
    second = shown_ids(rows, today, group=2)
    assert (second[0], second[-1], len(second)) == (201, 400, 200)
    # The second 何 is listed in group 2 with the first.
    assert len(shown_ids(rows, today, group=3)) == 199
    assert shown_ids(rows, today, "行く", group=2) == []
    assert shown_ids(rows, today, "go", Show.NEW, group=1)[0] == 1


# ----------------------------------------------------------------------
# Timer
# ----------------------------------------------------------------------


def test_timer_settings_round_trip():
    settings = Settings(timer=True, timer_level=TimerLevel.HARD)
    data = settings.to_dict()
    assert (data["timer"], data["timer_level"]) == (True, "hard")
    assert Settings.from_dict(data) == settings
    assert settings.timer_seconds == 5
    assert replace(settings, timer=False).timer_seconds is None


def test_old_settings_get_timer_off_medium():
    old = Settings(mode=Mode.RANGE, length=30).to_dict()
    del old["timer"], old["timer_level"]
    loaded = Settings.from_dict(old)
    assert (loaded.timer, loaded.timer_level) == (False, TimerLevel.MEDIUM)
    assert (loaded.mode, loaded.length) == (Mode.RANGE, 30)
    assert replace(loaded, timer=True).timer_seconds == 10


@pytest.mark.parametrize("value", ["yes", 1, "slow", [1]])
def test_bad_timer_values_fall_back(value):
    loaded = Settings.from_dict({"timer": value, "timer_level": value})
    assert (loaded.timer, loaded.timer_level) == (False, TimerLevel.MEDIUM)


def gap_after_time_out(session):
    """Time the current word out, then count the words asked before it."""
    word = session.current
    session.time_out()
    gap = 0
    while session.current != word:
        session.submit(session.current.kana)
        gap += 1
    return gap


def test_time_out_counts_late_and_requeues(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    word = session.current
    result = session.time_out()
    assert result.word == word and result.late
    assert result.answer == "" and not result.correct
    assert result.matched is None and not result.borrowed
    assert result.first_attempt and result.graded and not result.finished
    assert (session.answers, session.late, session.mistakes) == (1, 1, 0)
    assert session.done == 0
    gaps = {
        gap_after_time_out(begin(words, store, clock, RANGE_1_10, seed))
        for seed in range(100)
    }
    assert gaps == set(range(MIN_REQUEUE_GAP, MAX_REQUEUE_GAP + 1))


def test_time_out_on_the_last_word_asks_it_again(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=7, range_end=7)
    session = begin(words, store, clock, settings)
    word = session.current
    assert not session.time_out().finished
    assert session.current == word and not session.is_finished
    again = session.time_out()
    assert again.late and not again.first_attempt
    assert session.current == word
    assert session.submit(word.japanese).finished
    summary = session.summary
    assert (summary.answers, summary.mistakes, summary.late) == (3, 0, 2)
    assert (summary.words, summary.first_try) == (1, 0)


def test_retry_after_time_out_is_not_graded(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    word = session.current
    session.time_out()
    retry = session.submit(word.kana)
    assert retry.correct and not retry.first_attempt and not retry.graded
    assert retry.finished
    progress = store.get_progress(1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 0)
    assert progress.late == 1


def test_time_out_grades_the_first_attempt_late(words, store, clock):
    today = clock().date()
    store.save_progress(learned(5, today, interval=15, reps=3, ease=2.3))
    settings = Settings(mode=Mode.RANGE, range_start=5, range_end=5)
    session = begin(words, store, clock, settings)
    assert session.time_out().graded
    progress = store.get_progress(5)
    assert (progress.interval, progress.reps, progress.ease) == (1, 0, 2.3)
    assert progress.due == today
    assert (progress.seen, progress.correct, progress.late) == (3, 2, 1)


def test_time_out_only_counts_practiced_words(words, store, clock):
    resting = learned(
        11, clock().date() + timedelta(days=3), seen=4, correct=2, wrong=2,
    )
    store.save_progress(resting)
    session = begin(words, store, clock, Settings(mode=Mode.DIFFICULT))
    result = session.time_out()
    assert result.late and result.first_attempt and not result.graded
    assert store.get_progress(11) == replace(resting, seen=5, late=1)


def test_time_out_after_the_session_ends_does_nothing(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=1)
    session = begin(words, store, clock, settings)
    session.submit(session.current.kana)
    assert session.time_out() is None
    assert (session.summary.answers, session.summary.late) == (1, 0)
    stopped = begin(words, store, clock, RANGE_1_10)
    stopped.stop()
    assert stopped.time_out() is None
    assert stopped.late == 0


def test_summary_and_record_count_late(words, store, clock):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=3)
    session = begin(words, store, clock, settings)
    session.time_out()
    session.submit("まちがい")
    answer_all(session)
    summary = session.summary
    assert (summary.answers, summary.mistakes, summary.late) == (5, 1, 1)
    assert (summary.correct_answers, summary.percent) == (3, 60)
    assert summary.record.late == 1
    assert summary.record.percent == 60
    assert store.sessions() == [summary.record]


def test_stopped_session_keeps_its_late_count(words, store, clock):
    session = begin(words, store, clock, RANGE_1_10)
    session.time_out()
    summary = session.stop()
    assert (summary.answers, summary.late, summary.percent) == (1, 1, 0)
    assert store.sessions()[0].late == 1


@pytest.mark.parametrize("timer", [False, True])
def test_summary_knows_if_the_timer_was_on(words, store, clock, timer):
    settings = replace(RANGE_1_10, timer=timer)
    session = begin(words, store, clock, settings)
    session.submit(session.current.kana)
    assert session.stop().timed is timer


def test_time_out_store_error_leaves_the_session(
    words, store, clock, monkeypatch,
):
    settings = Settings(mode=Mode.RANGE, range_start=1, range_end=3)
    session = begin(words, store, clock, settings)
    word = session.current
    fail_once(monkeypatch, store, "save_progress")
    with pytest.raises(StoreError):
        session.time_out()
    assert session.current == word
    assert (session.answers, session.late) == (0, 0)
    assert store.all_progress() == {}
    assert session.time_out().first_attempt
    assert store.get_progress(word.id).late == 1


def test_overview_counts_late(words, store, clock):
    today = clock().date()
    store.save_progress(learned(1, today, seen=5, correct=3, late=2))
    store.save_progress(learned(2, today, seen=4, correct=3, late=1))
    overview = build_overview(words, store, Settings(), today)
    assert overview.late == 3
    # Late answers aren't right ones: 6 of 9.
    assert overview.accuracy == 66
    assert overview.difficult == 1


def test_countdown_runs_and_expires(ticker):
    countdown = Countdown(10, ticker)
    assert not countdown.running and not countdown.expired()
    assert countdown.fraction() == 1.0
    countdown.start()
    assert countdown.running and not countdown.paused
    ticker.advance(4)
    assert countdown.remaining() == 6
    assert countdown.fraction() == pytest.approx(0.6)
    assert not countdown.expired()
    ticker.advance(6)
    assert countdown.expired()
    ticker.advance(5)
    assert (countdown.remaining(), countdown.fraction()) == (0, 0)
    countdown.start()
    assert countdown.remaining() == 10 and not countdown.expired()


def test_countdown_pause_excludes_paused_time(ticker):
    countdown = Countdown(10, ticker)
    countdown.start()
    ticker.advance(3)
    countdown.pause()
    countdown.pause()
    assert countdown.paused and not countdown.running
    ticker.advance(100)
    assert countdown.remaining() == 7 and not countdown.expired()
    countdown.resume()
    countdown.resume()
    assert countdown.running
    ticker.advance(2)
    assert countdown.remaining() == 5
    ticker.advance(5)
    assert countdown.expired()


def test_countdown_start_keeps_paused_state(ticker):
    countdown = Countdown(5, ticker)
    countdown.pause()
    countdown.start()
    assert countdown.paused and not countdown.running
    ticker.advance(60)
    assert countdown.remaining() == 5
    countdown.resume()
    ticker.advance(1)
    assert countdown.remaining() == 4
    # Paused part way, a new word waits with its full time.
    countdown.pause()
    countdown.start()
    ticker.advance(60)
    assert countdown.paused and countdown.remaining() == 5


def test_countdown_warns_in_the_last_three_seconds(ticker):
    assert TIMER_WARNING == 3
    countdown = Countdown(TIMER_SECONDS[TimerLevel.HARD], ticker)
    assert not countdown.warning()
    countdown.start()
    ticker.advance(1.5)
    assert not countdown.warning()
    ticker.advance(0.5)
    assert countdown.warning()
    ticker.advance(10)
    assert countdown.warning() and countdown.expired()


def test_countdown_stop(ticker):
    countdown = Countdown(10, ticker)
    countdown.start()
    ticker.advance(10)
    assert countdown.expired()
    countdown.stop()
    assert not countdown.running and not countdown.expired()
    assert not countdown.warning()
    assert (countdown.remaining(), countdown.fraction()) == (10, 1.0)
    # Resuming doesn't start it.
    countdown.pause()
    countdown.resume()
    ticker.advance(20)
    assert countdown.remaining() == 10 and not countdown.running

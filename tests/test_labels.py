from dataclasses import replace
from datetime import date, datetime, timedelta
from functools import cmp_to_key
from types import SimpleNamespace

import pytest

from seito import labels
from seito.session import (
    AnswerResult,
    Overview,
    SessionSummary,
    Show,
    Status,
    TimerLevel,
    WordRow,
    word_status,
)
from seito.srs import Progress
from seito.store import Mode, SessionRecord

TODAY = date(2026, 10, 6)


def row(words, word_id, **fields):
    """The row for a word, never met unless progress `fields` are given."""
    progress = Progress(word_id, **fields) if fields else None
    return WordRow(words.get(word_id), progress, word_status(progress, TODAY))


def studied(words, word_id, days=6, **fields):
    return row(
        words,
        word_id,
        interval=fields.pop("interval", 6),
        reps=2,
        ease=fields.pop("ease", 2.3),
        due=TODAY + timedelta(days=days),
        last_reviewed=datetime(2026, 10, 6, 9, 30),
        seen=fields.pop("seen", 5),
        correct=fields.pop("correct", 4),
        wrong=fields.pop("wrong", 1),
        **fields,
    )


def test_new_word_cells(words):
    assert labels.word_cells(row(words, 1), TODAY) == (
        "1", "行く", "いく", "go", "New", "-", "-", "-", "0", "-", "-",
    )


def test_studied_word_cells(words):
    assert labels.word_cells(studied(words, 2), TODAY) == (
        "2", "見る", "みる", "see, look at", "Learning", "80% (4/1)",
        "in 6 days", "6 days", "5", "2026-10-06", "2.3",
    )


def test_every_row_has_a_cell_and_a_key_per_column(words):
    last = len(labels.WORD_COLUMNS) - 1
    assert len(labels.WORD_NUMERIC) == len(labels.WORD_COLUMNS)
    for item in (row(words, 1), studied(words, 2)):
        assert len(labels.word_cells(item, TODAY)) == len(labels.WORD_COLUMNS)
    assert labels.word_sort_keys(studied(words, 2))[last] == 2.3


def test_accuracy_is_rounded_down_with_right_and_wrong(words):
    item = studied(words, 3, seen=3, correct=2, wrong=1)
    assert labels.accuracy_text(item) == "66% (2/1)"
    assert labels.accuracy_text(row(words, 3)) == "-"


def test_status_names(words):
    column = labels.WORD_COLUMNS.index("Status")
    difficult = studied(words, 4, seen=10, correct=3, wrong=7)
    mastered = studied(words, 5, days=30, interval=30)
    due = studied(words, 6, days=0, seen=10, correct=3, wrong=7)
    assert [
        labels.word_cells(item, TODAY)[column]
        for item in (difficult, mastered, due)
    ] == ["Difficult", "Mastered", "Due"]
    assert set(labels.STATUS_NAMES) == set(Status)


@pytest.mark.parametrize(
    ("days", "text"),
    [
        (-3, "3 days overdue"),
        (-1, "1 day overdue"),
        (0, "today"),
        (1, "tomorrow"),
        (6, "in 6 days"),
        (None, "overdue"),
    ],
)
def test_next_review_wording(days, text):
    due = None if days is None else TODAY + timedelta(days=days)
    assert labels.next_review_text(due, TODAY) == text


def test_numbers_sort_as_numbers(words):
    rank = labels.WORD_COLUMNS.index("#")
    gap = labels.WORD_COLUMNS.index("Gap")
    ninth = labels.word_sort_keys(studied(words, 9, interval=10))
    tenth = labels.word_sort_keys(studied(words, 10))
    assert ninth[rank] < tenth[rank]
    assert tenth[gap] < ninth[gap]


@pytest.mark.parametrize(
    "column", ["Accuracy", "Next review", "Gap", "Last seen", "Ease"],
)
def test_new_words_sort_after_studied_ones(words, column):
    index = labels.WORD_COLUMNS.index(column)
    late = studied(words, 2, days=365, interval=365, ease=2.5)
    assert labels.word_sort_keys(late)[index] < (
        labels.word_sort_keys(row(words, 1))[index]
    )


def test_next_review_sorts_by_date(words):
    column = labels.WORD_COLUMNS.index("Next review")
    rows = [
        row(words, 1),
        studied(words, 2, days=1),
        studied(words, 3, days=-3),
        studied(words, 4, days=0),
    ]
    rows.sort(key=lambda item: labels.word_sort_keys(item)[column])
    assert [labels.word_cells(item, TODAY)[column] for item in rows] == [
        "3 days overdue", "today", "tomorrow", "-",
    ]


@pytest.mark.parametrize("descending", [False, True])
def test_new_words_stay_last_in_either_order(words, descending):
    column = labels.WORD_COLUMNS.index("Accuracy")

    def compare(first: WordRow, second: WordRow) -> int:
        return labels.compare_word_keys(
            labels.word_sort_keys(first)[column],
            labels.word_sort_keys(second)[column],
            descending,
        )

    rows = [
        row(words, 1),
        studied(words, 2),
        studied(words, 3, seen=4, correct=1, wrong=3),
    ]
    # A table turns the result around for a descending sort.
    rows.sort(key=cmp_to_key(compare), reverse=descending)
    expected = ["25% (1/3)", "80% (4/1)", "-"]
    if descending:
        expected[:2] = reversed(expected[:2])
    assert [labels.accuracy_text(item) for item in rows] == expected


def test_status_sorts_from_new_to_mastered(words):
    column = labels.WORD_COLUMNS.index("Status")
    rows = [
        studied(words, 1, days=30, interval=30),
        studied(words, 2, seen=10, correct=3, wrong=7),
        studied(words, 3, days=0),
        studied(words, 4),
        row(words, 5),
    ]
    rows.sort(key=lambda item: labels.word_sort_keys(item)[column])
    assert [labels.STATUS_NAMES[item.status] for item in rows] == [
        "New", "Learning", "Due", "Difficult", "Mastered",
    ]


def test_kana_sorts_katakana_with_hiragana(words):
    column = labels.WORD_COLUMNS.index("Kana")
    rows = [row(words, 2), row(words, 438), row(words, 1)]
    rows.sort(key=lambda item: labels.word_sort_keys(item)[column])
    assert [item.word.kana for item in rows] == ["いく", "テレビ", "みる"]


def test_filter_choices():
    assert next(iter(labels.SHOW_CHOICES)) is Show.STUDIED
    assert set(labels.SHOW_CHOICES) == set(Show)
    assert labels.GROUP_CHOICES == {
        None: "All",
        1: "Beginner",
        2: "Elementary",
        3: "Intermediate",
        4: "Advanced",
        5: "Expert",
    }


def test_word_count_line():
    assert labels.words_count_text(42, 999) == "42 of 999 words"


def test_empty_word_list_says_how_to_see_more():
    widen = "Pick All to see the whole list."
    assert labels.words_empty_text("", Show.STUDIED, None) == (
        "No studied words yet", widen,
    )
    assert labels.words_empty_text("　", Show.DUE, None) == (
        "Nothing due today", widen,
    )
    assert labels.words_empty_text("zzz", Show.ALL, None) == (
        "No matching words", "Search by kanji, kana, English or rank.",
    )
    assert labels.words_empty_text("zzz", Show.ALL, 3)[1] == widen


def test_timer_levels_in_order():
    assert list(labels.TIMER_LEVELS) == list(TimerLevel)
    assert list(labels.TIMER_LEVELS.values()) == [
        "Easy, 15 s", "Medium, 10 s", "Hard, 5 s",
    ]


def answer(words, **fields):
    word = words.get(1)
    values = {
        "word": word, "answer": "いく", "correct": True, "matched": word,
        "first_attempt": True, "graded": True, "borrowed": False,
        "finished": False,
    }
    return AnswerResult(**{**values, **fields})


def test_late_answer_texts(words):
    late = answer(words, answer="", correct=False, matched=None, late=True)
    assert labels.answer_state(late) == "late"
    assert labels.verdict(late) == labels.LATE_VERDICT == "Too slow"
    assert labels.answer_text(late) == labels.LATE_ANSWER
    shown, _ = labels.feedback_words(words, late)
    assert shown == words.get(1)


def test_answer_states_without_the_timer(words):
    right = answer(words)
    wrong = answer(words, answer="いいえ", correct=False, matched=None)
    assert [labels.answer_state(item) for item in (right, wrong)] == [
        "correct", "wrong",
    ]
    assert [labels.verdict(item) for item in (right, wrong)] == [
        "Correct", "Wrong",
    ]
    assert labels.answer_text(wrong) == "いいえ"


@pytest.mark.parametrize(
    ("text", "caption"),
    [
        ("仕事", "Kanji"),
        ("歩く", "Kanji"),
        ("バス停", "Kanji"),
        ("それ", "Hiragana"),
        ("あるく", "Hiragana"),
        ("テレビ", "Katakana"),
        ("コーヒー", "Katakana"),
        ("ﾊﾞｽ", "Katakana"),
        ("サボる", "Kana"),
    ],
)
def test_japanese_caption_follows_the_script(text, caption):
    assert labels.japanese_caption(text) == caption


def test_late_on_results_and_history():
    record = SessionRecord(
        finished=datetime(2026, 10, 6, 20, 15), mode=Mode.SRS, words=8,
        answers=10, mistakes=2, late=3,
    )
    summary = SessionSummary(
        mode=Mode.SRS, total=8, words=8, answers=10, mistakes=2,
        first_try=5, completed=True, record=record, late=3, timed=True,
    )
    values = labels.result_values(summary)
    assert set(values) == {key for key, _ in labels.RESULT_ROWS}
    assert (values["late"], values["percent"]) == ("3", "50%")
    cells = labels.history_cells(record)
    assert len(cells) == len(labels.HISTORY_COLUMNS)
    assert dict(zip(labels.HISTORY_COLUMNS, cells))["Late"] == "3"
    assert cells[-1] == "50%"


def test_results_show_late_only_for_a_timed_session():
    untimed = SessionSummary(
        mode=Mode.SRS, total=4, words=4, answers=5, mistakes=1,
        first_try=3, completed=True, record=None,
    )
    values = labels.result_values(untimed)
    assert "late" not in values
    assert set(values) < {key for key, _ in labels.RESULT_ROWS}
    timed = labels.result_values(replace(untimed, timed=True))
    assert timed["late"] == "0"
    assert {key: timed[key] for key in values} == values


def test_accuracy_shows_late_only_when_there_is_some(words):
    assert labels.accuracy_text(studied(words, 1)) == "80% (4/1)"
    late = studied(words, 1, seen=7, correct=4, wrong=1, late=2)
    assert labels.accuracy_text(late) == "57% (4/1/2)"


def test_mistakes_text_adds_late():
    assert labels.mistakes_text(1) == "1 mistake"
    assert labels.mistakes_text(3, 0) == "3 mistakes"
    assert labels.mistakes_text(0, 1) == "0 mistakes, 1 late"


def test_overview_values_cover_every_tile():
    overview = Overview(
        studied=30, due=4, new_today=6, mastered=2, difficult=5,
        accuracy=81, categories=(), late=7,
    )
    values = labels.overview_values(overview)
    assert set(labels.PROGRESS_STATS) <= set(values)
    assert set(labels.START_STATS) <= set(values)
    assert list(labels.PROGRESS_STATS)[-1] == "late"
    assert values["late"] == "7"


def given(words, word_id, state):
    """An answer to word `word_id` that went as `state` says."""
    word = words.get(word_id)
    fields = {
        "correct": {},
        "wrong": {"answer": "x", "correct": False, "matched": None},
        "late": {"answer": "", "correct": False, "matched": None, "late": True},
        "again": {"borrowed": True},
    }[state]
    return answer(words, word=word, matched=fields.pop("matched", word), **fields)


def test_session_counts_follow_the_session():
    session = SimpleNamespace(done=4, mistakes=2, late=1)
    counts = labels.session_counts(session)
    assert list(counts) == [key for key, _ in labels.SESSION_COUNTS]
    assert counts == {"right": 4, "missed": 2, "late": 1}


def test_slots_fill_in_the_order_words_are_done(words):
    results = [
        given(words, 1, "wrong"),
        given(words, 2, "correct"),
        given(words, 3, "late"),
        given(words, 1, "late"),
        given(words, 1, "correct"),
        given(words, 4, "again"),
        given(words, 3, "correct"),
    ]
    assert labels.session_slots(results, 5) == [
        "correct", "wrong", "late", None, None,
    ]
    assert labels.session_slots([], 3) == [None, None, None]


def test_a_word_typed_right_twice_takes_one_slot(words):
    results = [given(words, 1, "correct"), given(words, 1, "correct")]
    assert labels.session_slots(results, 2) == ["correct", None]


def test_a_session_up_to_the_limit_keeps_a_slot_per_word(words):
    results = [given(words, word_id, "correct") for word_id in (1, 2)]
    slots = labels.session_slots(results, labels.MAX_SLOTS)
    assert slots == ["correct", "correct"] + [None] * (labels.MAX_SLOTS - 2)


def test_a_long_session_shares_slots_between_words(words):
    # 100 words in 40 slots: runs of 2 and 3, the first two 1-2 and 3-5.
    results = [
        given(words, 1, "correct"),
        given(words, 2, "late"),
        given(words, 2, "correct"),
        given(words, 3, "wrong"),
        given(words, 3, "correct"),
        given(words, 4, "correct"),
    ]
    slots = labels.session_slots(results, 100)
    assert slots == ["late"] + [None] * (labels.MAX_SLOTS - 1)
    slots = labels.session_slots([*results, given(words, 5, "correct")], 100)
    assert slots[:3] == ["late", "wrong", None]


def test_the_whole_list_fits_the_strip(words):
    results = [given(words, word.id, "correct") for word in words]
    slots = labels.session_slots(results, len(words))
    assert slots == ["correct"] * labels.MAX_SLOTS
    assert labels.session_slots([], len(words)) == [None] * labels.MAX_SLOTS


def test_missed_words_count_misses_and_late_answers(words):
    results = [
        given(words, 2, "late"),
        given(words, 1, "wrong"),
        given(words, 2, "wrong"),
        given(words, 1, "wrong"),
        given(words, 3, "correct"),
        given(words, 1, "correct"),
    ]
    assert labels.missed_words(results) == [
        labels.MissedWord(words.get(2), misses=1, late=1),
        labels.MissedWord(words.get(1), misses=2, late=0),
    ]
    assert labels.missed_words(results[4:]) == []


def test_session_words_keep_the_worst_answer(words):
    results = [
        given(words, 1, "correct"),
        given(words, 2, "late"),
        given(words, 2, "wrong"),
        given(words, 3, "again"),
        given(words, 3, "correct"),
        given(words, 4, "wrong"),
        given(words, 4, "late"),
    ]
    assert [
        (word.id, state) for word, state in labels.session_words(results)
    ] == [(1, "correct"), (2, "wrong"), (3, "correct"), (4, "wrong")]


def test_a_word_that_came_back_shows_how_it_ended(words):
    # Typed right after it came back it is done, as in the slot strip; a
    # miss on the way still shows, and one never typed right stays "again".
    results = [
        given(words, 1, "again"),
        given(words, 1, "correct"),
        given(words, 2, "again"),
        given(words, 2, "wrong"),
        given(words, 2, "correct"),
        given(words, 3, "again"),
        given(words, 3, "late"),
        given(words, 4, "again"),
    ]
    assert [
        (word.id, state) for word, state in labels.session_words(results)
    ] == [(1, "correct"), (2, "wrong"), (3, "late"), (4, "again")]
    assert labels.session_slots(results, 4) == [
        "correct", "wrong", None, None,
    ]


@pytest.mark.parametrize(
    ("percent", "state"),
    [(None, None), (100, "correct"), (80, "correct"), (79, None),
     (60, None), (59, "late"), (0, "late")],
)
def test_score_state(percent, state):
    assert labels.score_state(percent) == state


def test_every_answer_state_has_a_chip(words):
    states = {
        labels.answer_state(given(words, 1, state))
        for state in ("correct", "wrong", "late", "again")
    }
    assert states == set(labels.VERDICT_CHIPS)


def test_count_texts():
    assert labels.missed_count_text(1, 0) == "1 miss"
    assert labels.missed_count_text(2, 1) == "2 misses, 1 late"
    assert labels.missed_count_text(0, 3) == "3 late"
    assert labels.mastered_text(12) == "12 mastered"


def overview(**fields):
    values = {
        "studied": 30, "due": 4, "new_today": 6, "mastered": 2,
        "difficult": 5, "accuracy": 81, "categories": (),
    }
    return Overview(**{**values, **fields})


def test_next_session_text_by_mode():
    text = labels.next_session_text
    assert text(Mode.SRS, overview(), 20, 10, None) == (
        "Next: up to 4 reviews + 6 new"
    )
    assert text(Mode.SRS, overview(due=1, new_today=0), 20, 10, None) == (
        "Next: up to 1 review"
    )
    assert text(Mode.SRS, overview(due=0, new_today=0), 20, 10, None) == (
        "Next: nothing due or new today"
    )
    assert text(Mode.SRS, overview(due=25), 20, 10, None) == (
        "Next: up to 20 reviews"
    )
    assert text(Mode.RANGE, overview(), 20, 10, 5) == "Next: up to 5 words"
    assert text(Mode.RANGE, overview(), 20, 10, None) == (
        "Next: pick a valid range"
    )
    assert text(Mode.DIFFICULT, overview(), 3, 10, None) == (
        "Next: up to 3 difficult"
    )
    assert text(Mode.DIFFICULT, overview(difficult=0), 3, 10, None) == (
        "Next: no difficult words yet"
    )
    assert text(Mode.SRS, None, 20, 10, None) == "Next: -"

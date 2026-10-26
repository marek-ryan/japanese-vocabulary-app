from datetime import date, datetime, timedelta
from functools import cmp_to_key

import pytest

from seito import labels
from seito.session import Show, Status, WordRow, word_status
from seito.srs import Progress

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

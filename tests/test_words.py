import csv

import pytest

from seito.paths import WORDS_CSV
from seito.words import Word, WordList, normalize, to_hiragana

KANA = set(range(0x3041, 0x3097)) | set(range(0x30A1, 0x30FB)) | {0x30FC}


def is_kana(text: str) -> bool:
    return bool(text) and all(ord(ch) in KANA for ch in text)


def test_list_has_every_rank_once(words):
    assert len(words) == 1000
    assert [word.id for word in words] == list(range(1, 1001))


def test_csv_layout():
    raw = WORDS_CSV.read_bytes()
    assert b"\r" not in raw
    assert raw.startswith(b"id,japanese,kana,english\n")


def test_no_empty_or_padded_fields():
    with open(WORDS_CSV, encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        for value in row.values():
            assert value
            assert value == value.strip()


def test_kana_column_holds_only_kana(words):
    bad = [(word.id, word.kana) for word in words if not is_kana(word.kana)]
    assert bad == []


@pytest.mark.parametrize(
    ("word_id", "japanese", "kana"),
    [
        (147, "一緒に", "いっしょに"),
        (267, "二", "に"),
        (312, "九", "きゅう"),
        (316, "三つ", "みっつ"),
        (321, "七", "なな"),
        (356, "七つ", "ななつ"),
        (370, "五つ", "いつつ"),
        (777, "七", "しち"),
    ],
)
def test_fixed_readings(words, word_id, japanese, kana):
    word = words.get(word_id)
    assert (word.japanese, word.kana) == (japanese, kana)


def test_duplicate_entries_are_kept(words):
    nani = [word.id for word in words if word.japanese == "何"]
    assert nani == [358, 506]
    assert words.get(322).english == "days, th of the month"


def test_categories_follow_rank(words):
    assert words.categories == (1, 2, 3, 4, 5)
    assert [words.get(i).category for i in (1, 200, 201, 800, 1000)] == [
        1, 1, 2, 4, 5,
    ]
    assert all(len(words.in_categories([c])) == 200 for c in range(1, 6))


def test_range_is_inclusive(words):
    assert [word.id for word in words.in_range(1, 10)] == list(range(1, 11))
    assert [word.id for word in words.in_range(5, 5)] == [5]


def test_display_skips_reading_for_kana_words(words):
    assert words.get(8).display == "仕事 [しごと]"
    assert words.get(6).display == "それ"


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("いく ", "いく"),
        ("いく　", "いく"),
        ("\tいく\n", "いく"),
        ("ｲｸ", "いく"),
        ("ドウゾ", "どうぞ"),
        ("コーヒー", "こーひー"),
        ("ヴ", "ゔ"),
        ("１０", "10"),
        ("   ", ""),
    ],
)
def test_normalize(typed, expected):
    assert normalize(typed) == expected


def test_to_hiragana_leaves_other_text_alone():
    assert to_hiragana("仕事 abc ー") == "仕事 abc ー"


def test_match_accepts_kanji_kana_and_katakana(words):
    go = words.get(1)
    assert words.match(go, "行く") == go
    assert words.match(go, "いく") == go
    assert words.match(go, "イク") == go
    assert words.match(go, " いく　") == go


def test_match_rejects_wrong_and_blank(words):
    go = words.get(1)
    assert words.match(go, "みる") is None
    assert words.match(go, "") is None
    assert words.match(go, "  ") is None


def test_katakana_words_accept_either_script(words):
    door = words.get(167)
    assert door.kana == "ドア"
    assert words.match(door, "ドア") == door
    assert words.match(door, "どあ") == door


def test_shared_prompt_accepts_either_word(words):
    woman = words.get(395)
    wife = words.get(396)
    assert woman.english == wife.english == "woman"
    assert words.match(woman, "おんな") == woman
    assert words.match(woman, "妻") == wife
    assert words.match(wife, "女") == woman


def test_asked_word_wins_when_spellings_collide():
    first = Word(1, "何", "なに", "what")
    second = Word(2, "何", "なに", "what")
    pair = WordList([first, second])
    assert pair.match(second, "なに") == second
    assert pair.match(first, "なに") == first


def test_ids_must_be_unique():
    with pytest.raises(ValueError):
        WordList([Word(1, "a", "あ", "a"), Word(1, "b", "い", "b")])

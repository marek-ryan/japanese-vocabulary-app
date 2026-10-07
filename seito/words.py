"""The word list and the answer check."""

from __future__ import annotations

import csv
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from seito.paths import WORDS_CSV

CATEGORY_SIZE = 200
CATEGORY_NAMES = {
    1: "Beginner",
    2: "Elementary",
    3: "Intermediate",
    4: "Advanced",
    5: "Expert",
}

# Katakana that have a hiragana twin sit exactly 0x60 above it.
_KATAKANA_FIRST = 0x30A1  # ァ
_KATAKANA_LAST = 0x30F6  # ヶ
_KANA_OFFSET = 0x60


@dataclass(frozen=True)
class Word:
    """One row of the word list. `id` is the frequency rank, 1 is top."""

    id: int
    japanese: str
    kana: str
    english: str

    @property
    def category(self) -> int:
        return (self.id - 1) // CATEGORY_SIZE + 1

    @property
    def display(self) -> str:
        """The answer as shown, e.g. "仕事 [しごと]", or "それ" for kana."""
        if self.japanese == self.kana:
            return self.japanese
        return f"{self.japanese} [{self.kana}]"


def to_hiragana(text: str) -> str:
    """Turn katakana into hiragana and leave everything else alone."""
    return "".join(
        chr(ord(ch) - _KANA_OFFSET)
        if _KATAKANA_FIRST <= ord(ch) <= _KATAKANA_LAST
        else ch
        for ch in text
    )


def normalize(text: str) -> str:
    """Canonical form for comparing answers.

    NFKC folds full-width letters, half-width katakana and the ideographic
    space, so a stray full-width space is stripped like any other.
    """
    return to_hiragana(unicodedata.normalize("NFKC", text).strip())


def load_words(path: Path = WORDS_CSV) -> list[Word]:
    """Read the word list in rank order."""
    with open(path, encoding="utf-8", newline="") as handle:
        return [
            Word(
                id=int(row["id"]),
                japanese=row["japanese"],
                kana=row["kana"],
                english=row["english"],
            )
            for row in csv.DictReader(handle)
        ]


class WordList:
    """The words in rank order, with lookups and the answer check."""

    def __init__(self, words: Iterable[Word]) -> None:
        self._words = sorted(words, key=lambda word: word.id)
        self._by_id = {word.id: word for word in self._words}
        if len(self._by_id) != len(self._words):
            raise ValueError("word ids must be unique")
        self._by_english: dict[str, list[Word]] = {}
        for word in self._words:
            self._by_english.setdefault(word.english, []).append(word)

    @classmethod
    def load(cls, path: Path = WORDS_CSV) -> WordList:
        return cls(load_words(path))

    def __len__(self) -> int:
        return len(self._words)

    def __iter__(self) -> Iterator[Word]:
        return iter(self._words)

    @property
    def first_id(self) -> int:
        return self._words[0].id

    @property
    def last_id(self) -> int:
        return self._words[-1].id

    @cached_property
    def categories(self) -> tuple[int, ...]:
        return tuple(sorted({word.category for word in self._words}))

    def get(self, word_id: int) -> Word | None:
        return self._by_id.get(word_id)

    def in_range(self, start: int, end: int) -> list[Word]:
        """Words ranked `start` to `end`, both ends included."""
        return [word for word in self._words if start <= word.id <= end]

    def in_categories(self, categories: Iterable[int]) -> list[Word]:
        wanted = set(categories)
        return [word for word in self._words if word.category in wanted]

    def same_prompt(self, word: Word) -> list[Word]:
        """Every word with this word's English prompt, itself included."""
        return list(self._by_english.get(word.english, [word]))

    def match(self, word: Word, answer: str) -> Word | None:
        """Return the word the answer spells, or None if it is wrong.

        A prompt like "woman" fits more than one word, so any word with the
        same English text counts. Katakana and hiragana are treated as equal.
        """
        typed = normalize(answer)
        if not typed:
            return None
        candidates = self.same_prompt(word)
        # Prefer the asked word so its own spelling wins a tie.
        candidates.sort(key=lambda other: other.id != word.id)
        for other in candidates:
            if typed in (normalize(other.japanese), normalize(other.kana)):
                return other
        return None

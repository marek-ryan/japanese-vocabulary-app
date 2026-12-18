"""Study sessions: what to ask, in which order, and what each answer does.

A session asks every word until it is typed correctly. A missed word goes
back into the queue a few words later. Only the first attempt at a word is
graded. A missed word stays due that day until it is typed right. Every
answer to it until then, in this session or a later one that day, is a
retry that grades nothing, and the right one makes it due the next day.
Drills grade only words that are new or due, so extra practice never
pushes a word's schedule ahead. A difficult-words drill still counts the
first answer to each of its other words towards that word's accuracy, so
practice there can take a word off the difficult list.

With the timer on, a word whose time runs out counts as late, not wrong,
and comes back a few words later like a missed one.

When two words share an English prompt, either one is right. Typing the
other word moves nothing, though, and the asked word comes back until its
own spelling is typed, so each word is learned by typing it.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from typing import Any

from seito.srs import Outcome, Progress, practice, relearn, review
from seito.store import Mode, SessionRecord, Store, StoreError
from seito.words import CATEGORY_NAMES, Word, WordList, normalize

DEFAULT_LENGTH = 20
MIN_LENGTH = 1
MAX_LENGTH = 100
NEW_PER_DAY = 10
# A word that has to come back is asked again after this many others,
# picked at random each time so its return can't be predicted.
MIN_REQUEUE_GAP = 2
MAX_REQUEUE_GAP = 7

# ASCII digits only, once normalize() has folded full-width ones: int()
# alone would also take "1_0" and Arabic-Indic digits.
_WHOLE_NUMBER = re.compile(r"-?[0-9]+")

Clock = Callable[[], datetime]
# Seconds that only ever go forward, such as time.monotonic.
Ticker = Callable[[], float]


class SessionError(Exception):
    """A session can't start. The message is written for the learner."""


class InvalidRange(SessionError):
    pass


class NothingToStudy(SessionError):
    pass


class HistoryNotSaved(StoreError):
    """The last answer ended the session, but the history row failed.

    The answer itself counted; `result` is its AnswerResult.
    """

    def __init__(self, message: str, result: AnswerResult) -> None:
        super().__init__(message)
        self.result = result


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------


class TimerLevel(str, Enum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


TIMER_SECONDS = {
    TimerLevel.EASY: 15, TimerLevel.MEDIUM: 10, TimerLevel.HARD: 5,
}
# Seconds left when the countdown starts warning.
TIMER_WARNING = 3


def _int_setting(
    data: Mapping[str, Any], key: str, default: int, low: int, high: int,
) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return min(max(value, low), high)


@dataclass(frozen=True)
class Settings:
    """The start-screen choices. They are saved with each started session."""

    mode: Mode = Mode.SRS
    length: int = DEFAULT_LENGTH
    categories: frozenset[int] = frozenset({1})
    range_start: int = 1
    range_end: int = 10
    new_per_day: int = NEW_PER_DAY
    timer: bool = False
    timer_level: TimerLevel = TimerLevel.MEDIUM

    @property
    def timer_seconds(self) -> int | None:
        """Time per word, or None with the timer off."""
        return TIMER_SECONDS[self.timer_level] if self.timer else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "length": self.length,
            "categories": sorted(self.categories),
            "range_start": self.range_start,
            "range_end": self.range_end,
            "new_per_day": self.new_per_day,
            "timer": self.timer,
            "timer_level": self.timer_level.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Settings:
        """Rebuild saved settings, falling back to defaults for bad values."""
        defaults = cls()
        try:
            mode = Mode(data.get("mode", defaults.mode.value))
        except ValueError:
            mode = defaults.mode
        try:
            timer_level = TimerLevel(
                data.get("timer_level", defaults.timer_level.value)
            )
        except ValueError:
            timer_level = defaults.timer_level
        timer = data.get("timer", defaults.timer)
        raw_categories = data.get("categories")
        if isinstance(raw_categories, list) and all(
            isinstance(item, int) and item in CATEGORY_NAMES
            for item in raw_categories
        ):
            categories = frozenset(raw_categories)
        else:
            categories = defaults.categories
        return cls(
            mode=mode,
            length=_int_setting(
                data, "length", defaults.length, MIN_LENGTH, MAX_LENGTH,
            ),
            categories=categories,
            range_start=_int_setting(
                data, "range_start", defaults.range_start, 1, 10**6,
            ),
            range_end=_int_setting(
                data, "range_end", defaults.range_end, 1, 10**6,
            ),
            new_per_day=_int_setting(
                data, "new_per_day", defaults.new_per_day, 0, 1000,
            ),
            timer=timer if isinstance(timer, bool) else defaults.timer,
            timer_level=timer_level,
        )


# ----------------------------------------------------------------------
# Start screen numbers
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class CategoryInfo:
    number: int
    name: str
    first: int
    last: int
    new: int

    @property
    def label(self) -> str:
        return f"{self.name} ({self.first}-{self.last})"


@dataclass(frozen=True)
class Overview:
    """Counts for the start screen and the progress dialog."""

    studied: int
    due: int
    new_today: int
    mastered: int
    difficult: int
    accuracy: int | None
    categories: tuple[CategoryInfo, ...]
    late: int = 0


def introduced_today(progress: Iterable[Progress], today: date) -> int:
    return sum(1 for item in progress if item.introduced_on(today))


def build_overview(
    words: WordList, store: Store, settings: Settings, today: date,
) -> Overview:
    progress = store.all_progress()
    known = [item for item in progress.values() if words.get(item.word_id)]
    studied = _studied_words(words, progress)
    seen = sum(item.seen for item in known)
    correct = sum(item.correct for item in known)
    categories = []
    for number in words.categories:
        members = words.in_categories([number])
        categories.append(
            CategoryInfo(
                number=number,
                name=CATEGORY_NAMES.get(number, f"Group {number}"),
                first=members[0].id,
                last=members[-1].id,
                new=sum(1 for word in members if _entry(word) not in studied),
            )
        )
    due = _known_words(words, (item for item in known if item.is_due(today)))
    # The two 何 are one word, so they are counted once.
    return Overview(
        studied=len(studied),
        due=len(_unique(due)),
        new_today=max(
            0, settings.new_per_day - introduced_today(known, today),
        ),
        mastered=sum(1 for item in known if item.is_mastered),
        difficult=sum(1 for item in known if item.is_difficult),
        accuracy=100 * correct // seen if seen else None,
        categories=tuple(categories),
        late=sum(item.late for item in known),
    )


# ----------------------------------------------------------------------
# Word list
# ----------------------------------------------------------------------


class Status(str, Enum):
    """Where a word stands. The word list sorts them in this order."""

    NEW = "new"
    LEARNING = "learning"
    DUE = "due"
    DIFFICULT = "difficult"
    MASTERED = "mastered"


class Show(str, Enum):
    """Which words the word list shows, by the rules of the Progress tiles.

    A word can fit more than one, such as a difficult word that is due.
    """

    STUDIED = "studied"
    DUE = "due"
    DIFFICULT = "difficult"
    MASTERED = "mastered"
    NEW = "new"
    ALL = "all"


@dataclass(frozen=True)
class WordRow:
    """One word of the word list. `progress` is None for a word never met."""

    word: Word
    progress: Progress | None
    status: Status

    @property
    def percent(self) -> int | None:
        """Answers right, rounded down like the Accuracy tile."""
        if self.progress is None or not self.progress.seen:
            return None
        return 100 * self.progress.correct // self.progress.seen


def word_status(progress: Progress | None, today: date) -> Status:
    """The first that fits: new, due, difficult, mastered, else learning."""
    # is_due is True without a due date, so a word never answered has to be
    # caught first or it would read as due.
    if progress is None or (progress.seen == 0 and progress.due is None):
        return Status.NEW
    if progress.is_due(today):
        return Status.DUE
    if progress.is_difficult:
        return Status.DIFFICULT
    if progress.is_mastered:
        return Status.MASTERED
    return Status.LEARNING


def build_word_rows(
    words: WordList, store: Store, today: date,
) -> list[WordRow]:
    """Every entry in rank order, studied or not.

    The two 何 make one row, under the id that holds the progress.
    """
    progress = store.all_progress()
    studied = _studied_words(words, progress)
    entries = _unique(studied.get(_entry(word), word) for word in words)
    rows = []
    for word in sorted(entries, key=lambda word: word.id):
        item = progress.get(word.id)
        rows.append(WordRow(word, item, word_status(item, today)))
    return rows


def word_row_matches(
    row: WordRow, query: str, show: Show, group: int | None, today: date,
) -> bool:
    """Whether the word list shows `row`. A `group` of None is every group.

    The query is looked for in the kanji, the kana and the English, with
    katakana and full-width text read as in answers. A whole number
    matches the rank only.
    """
    if group is not None and row.word.category != group:
        return False
    return _shown(row, show, today) and _matches_query(row.word, query)


def difficult_rows(rows: Iterable[WordRow]) -> list[WordRow]:
    """The words a difficult-words session draws from, hardest first.

    A difficult word that is also due counts, though its status reads due.
    """
    hard = [
        (row.progress, row) for row in rows
        if row.progress is not None and row.progress.is_difficult
    ]
    hard.sort(key=lambda pair: _hardest_first(pair[0]))
    return [row for _, row in hard]


def _shown(row: WordRow, show: Show, today: date) -> bool:
    if show is Show.ALL:
        return True
    progress = row.progress
    if progress is None or row.status is Status.NEW:
        return show is Show.NEW
    if show is Show.DUE:
        return progress.is_due(today)
    if show is Show.DIFFICULT:
        return progress.is_difficult
    if show is Show.MASTERED:
        return progress.is_mastered
    return show is Show.STUDIED


def _matches_query(word: Word, query: str) -> bool:
    text = normalize(query)
    if not text:
        return True
    if _WHOLE_NUMBER.fullmatch(text):
        return word.id == int(text)
    return (
        text in normalize(word.japanese)
        or text in normalize(word.kana)
        or text.casefold() in word.english.casefold()
    )


# ----------------------------------------------------------------------
# Range input
# ----------------------------------------------------------------------


def check_range(start: int, end: int, words: WordList) -> None:
    """Raise InvalidRange unless `start`..`end` is a usable 1-based range."""
    if start < words.first_id:
        raise InvalidRange(f"From must be at least {words.first_id}.")
    if end > words.last_id:
        raise InvalidRange(f"To can be at most {words.last_id}.")
    if start > end:
        raise InvalidRange("From can't be larger than To.")


def _whole_number(text: str) -> int:
    text = normalize(text)
    if not _WHOLE_NUMBER.fullmatch(text):
        raise InvalidRange("From and To must be whole numbers.")
    return int(text)


def parse_range(
    start_text: str, end_text: str, words: WordList,
) -> tuple[int, int]:
    """Read the From and To fields. Both ends are included."""
    start, end = _whole_number(start_text), _whole_number(end_text)
    check_range(start, end, words)
    return start, end


# ----------------------------------------------------------------------
# Answer timer
# ----------------------------------------------------------------------


class Countdown:
    """Time left to answer the word on screen. Paused time doesn't count.

    Pausing works whether or not the countdown has started, and start()
    gives the full time again while keeping a pause in place.
    """

    def __init__(
        self, seconds: float, ticker: Ticker = time.monotonic,
    ) -> None:
        self.seconds = seconds
        self._ticker = ticker
        self._started = False
        # Time counted up to the last pause, start or resume.
        self._used = 0.0
        self._since: float | None = None
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def running(self) -> bool:
        """Started and not paused."""
        return self._started and not self._paused

    def start(self) -> None:
        """Count the full time from now."""
        self._started = True
        self._used = 0.0
        self._since = None if self._paused else self._ticker()

    def stop(self) -> None:
        self._started = False
        self._used = 0.0
        self._since = None

    def pause(self) -> None:
        if self._paused:
            return
        self._paused = True
        if self._since is not None:
            self._used += self._ticker() - self._since
            self._since = None

    def resume(self) -> None:
        if not self._paused:
            return
        self._paused = False
        if self._started:
            self._since = self._ticker()

    def remaining(self) -> float:
        used = self._used
        if self._since is not None:
            used += self._ticker() - self._since
        return max(0.0, self.seconds - used)

    def fraction(self) -> float:
        """The share of the time left, from 1.0 down to 0.0."""
        return self.remaining() / self.seconds

    def expired(self) -> bool:
        return self._started and self.remaining() == 0

    def warning(self) -> bool:
        """True in the last TIMER_WARNING seconds."""
        return self._started and self.remaining() <= TIMER_WARNING


# ----------------------------------------------------------------------
# Running a session
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class AnswerResult:
    """What one submitted answer did.

    `matched` is the word the answer spelled. `borrowed` means it is
    another word with the same English prompt: the answer is right but
    changed nothing, and `word` comes back. Its answer must not be shown
    then, as the next try counts as the first. `late` means time ran out
    before anything was sent, so `answer` is empty. `graded` is False for a
    retry of a word missed earlier today, and when another window graded the
    word first.
    """

    word: Word
    answer: str
    correct: bool
    matched: Word | None
    first_attempt: bool
    graded: bool
    borrowed: bool
    finished: bool
    late: bool = False


@dataclass(frozen=True)
class SessionSummary:
    mode: Mode
    total: int
    words: int
    answers: int
    mistakes: int
    first_try: int
    completed: bool
    record: SessionRecord | None
    late: int = 0
    timed: bool = False

    @property
    def correct_answers(self) -> int:
        return self.answers - self.mistakes - self.late

    @property
    def percent(self) -> int | None:
        if not self.answers:
            return None
        return 100 * self.correct_answers // self.answers


class Session:
    """One study session. Build it with start_session().

    `gradable` words are graded on their first attempt while still new or
    due, unless they are relearning: missed earlier today and not typed
    right since. Then every answer is a retry.
    `practiced` words only have that attempt counted towards their accuracy.
    """

    def __init__(
        self,
        words: WordList,
        store: Store,
        settings: Settings,
        queue: list[Word],
        gradable: frozenset[int],
        *,
        new_count: int,
        review_count: int,
        practiced: frozenset[int] = frozenset(),
        clock: Clock = datetime.now,
        rng: random.Random | None = None,
    ) -> None:
        self.words = words
        self.store = store
        self.settings = settings
        self.gradable = gradable
        self.practiced = practiced
        self.new_count = new_count
        self.review_count = review_count
        self.total = len(queue)
        self.started = clock()
        self._clock = clock
        self._rng = rng or random.Random()
        self._queue = list(queue)
        self._asked: set[int] = set()
        self._attempted: set[int] = set()
        self._answers = 0
        self._mistakes = 0
        self._late = 0
        self._done = 0
        self._first_try = 0
        self._summary: SessionSummary | None = None

    @property
    def mode(self) -> Mode:
        return self.settings.mode

    @property
    def current(self) -> Word | None:
        """The word to ask now, or None once the session is over."""
        if self._summary is not None or not self._queue:
            return None
        return self._queue[0]

    @property
    def done(self) -> int:
        """Words typed correctly so far."""
        return self._done

    @property
    def answers(self) -> int:
        return self._answers

    @property
    def mistakes(self) -> int:
        return self._mistakes

    @property
    def late(self) -> int:
        """Answers whose time ran out."""
        return self._late

    @property
    def is_finished(self) -> bool:
        return self._summary is not None

    @property
    def summary(self) -> SessionSummary | None:
        return self._summary

    def submit(self, text: str) -> AnswerResult | None:
        """Check an answer for the current word.

        Returns None and changes nothing when the input is blank or the
        session is already over, so a stray Enter is harmless. If progress
        can't be saved, the StoreError leaves the session as it was and the
        same word is asked again. If only the history row can't be saved
        after the last word, HistoryNotSaved carries the answer's result.
        """
        word = self.current
        if word is None or not normalize(text):
            return None
        matched = self.words.match(word, text)
        correct = matched is not None
        first_attempt = word.id not in self._attempted
        # おんな typed for 妻 shows that 女 is known, not 妻. It is right, but
        # 妻 comes back and is graded on its own spelling: otherwise it could
        # be mastered without ever being typed.
        borrowed = matched is not None and matched.id != word.id
        graded = False
        if (
            not borrowed
            and (first_attempt or correct)
            and word.id in self.gradable | self.practiced
        ):
            graded = self._record(
                word, Outcome.RIGHT if correct else Outcome.WRONG,
                first_attempt,
            )

        self._queue.pop(0)
        self._asked.add(word.id)
        self._answers += 1
        if borrowed:
            self._requeue(word)
        elif matched is not None:
            self._attempted.add(word.id)
            self._done += 1
            if first_attempt:
                self._first_try += 1
        else:
            self._attempted.add(word.id)
            self._mistakes += 1
            self._requeue(word)

        result = AnswerResult(
            word=word,
            answer=text.strip(),
            correct=correct,
            matched=matched,
            first_attempt=first_attempt,
            graded=graded,
            borrowed=borrowed,
            finished=not self._queue,
        )
        if result.finished:
            try:
                self._finish(completed=True)
            except StoreError as error:
                raise HistoryNotSaved(str(error), result) from error
        return result

    def time_out(self) -> AnswerResult | None:
        """Count the current word late, as its time ran out, and ask it again.

        Returns None once the session is over. If progress can't be saved,
        the StoreError leaves the session as it was.
        """
        word = self.current
        if word is None:
            return None
        first_attempt = word.id not in self._attempted
        graded = False
        if first_attempt and word.id in self.gradable | self.practiced:
            graded = self._record(word, Outcome.LATE, first_attempt=True)

        self._queue.pop(0)
        self._asked.add(word.id)
        self._answers += 1
        self._late += 1
        self._attempted.add(word.id)
        # A last word goes straight back in, so the session never ends here.
        self._requeue(word)
        return AnswerResult(
            word=word,
            answer="",
            correct=False,
            matched=None,
            first_attempt=first_attempt,
            graded=graded,
            borrowed=False,
            finished=False,
            late=True,
        )

    def _record(
        self, word: Word, outcome: Outcome, first_attempt: bool,
    ) -> bool:
        """Save an answer to a word and return whether it was graded.

        A first attempt is graded only while the word is still new or due,
        as another window may have graded it since this session started. A
        word missed today and not typed right since is relearning: any
        answer to it is a retry, and a right one makes it due the day after
        the miss.
        """
        # One transaction, so another window on the same folder can't grade
        # or settle this word in between.
        with self.store.transaction():
            current = self.store.get_progress(word.id) or Progress(word.id)
            if first_attempt and word.id in self.gradable:
                now = self._clock()
                today = now.date()
                if not current.relearning_on(today):
                    if not current.is_due(today):
                        return False
                    self.store.save_progress(review(current, outcome, now))
                    return True
            elif first_attempt and not current.relearning:
                self.store.save_progress(practice(current, outcome))
                return False
            # Retries don't read the clock: the demo's clock draws from its
            # random numbers, so an extra read would change the demo history.
            if outcome is Outcome.RIGHT and current.relearning:
                self.store.save_progress(relearn(current))
            return False

    def stop(self) -> SessionSummary:
        """End the session early. Safe to call more than once."""
        if self._summary is not None:
            return self._summary
        return self._finish(completed=False)

    def _requeue(self, word: Word) -> None:
        """Put the word back a few places on, or last if fewer are left."""
        gap = self._rng.randint(MIN_REQUEUE_GAP, MAX_REQUEUE_GAP)
        self._queue.insert(min(gap, len(self._queue)), word)

    def _finish(self, completed: bool) -> SessionSummary:
        """End the session and add it to the history.

        The session is over even when the history row can't be saved, so
        it is never answered on or saved twice. The StoreError still
        reaches the caller, and the summary then has no record.
        """
        self._summary = SessionSummary(
            mode=self.mode,
            total=self.total,
            words=len(self._asked),
            answers=self._answers,
            mistakes=self._mistakes,
            first_try=self._first_try,
            completed=completed,
            record=None,
            late=self._late,
            timed=self.settings.timer,
        )
        if self._answers:
            in_range = self.mode is Mode.RANGE
            record = self.store.add_session(
                SessionRecord(
                    started=self.started,
                    finished=self._clock(),
                    mode=self.mode,
                    range_start=(
                        self.settings.range_start if in_range else None
                    ),
                    range_end=self.settings.range_end if in_range else None,
                    words=len(self._asked),
                    answers=self._answers,
                    mistakes=self._mistakes,
                    late=self._late,
                )
            )
            self._summary = replace(self._summary, record=record)
        return self._summary


def _entry(word: Word) -> tuple[str, str]:
    """What makes two rows the same word, like the two 何 in the list."""
    return word.japanese, word.english


def _unique(words: Iterable[Word]) -> list[Word]:
    """Drop repeats of the same entry, such as the second 何 in the list."""
    seen: set[tuple[str, str]] = set()
    unique = []
    for word in words:
        if _entry(word) not in seen:
            seen.add(_entry(word))
            unique.append(word)
    return unique


def _one_per_prompt(words: Iterable[Word]) -> list[Word]:
    """Keep the first word for each English prompt."""
    seen: set[str] = set()
    kept = []
    for word in words:
        if word.english not in seen:
            seen.add(word.english)
            kept.append(word)
    return kept


def _known_words(words: WordList, items: Iterable[Progress]) -> list[Word]:
    """Map progress rows to words, skipping ids the word list lacks."""
    found = (words.get(item.word_id) for item in items)
    return [word for word in found if word is not None]


def _studied_words(
    words: WordList, progress: Mapping[int, Progress],
) -> dict[tuple[str, str], Word]:
    """The word that holds the progress of each studied entry.

    Either 何 can be the studied one, whichever a session met first.
    """
    studied: dict[tuple[str, str], Word] = {}
    for word in _known_words(words, progress.values()):
        studied.setdefault(_entry(word), word)
    return studied


def _plan_srs(
    words: WordList,
    progress: dict[int, Progress],
    settings: Settings,
    today: date,
    rng: random.Random,
) -> tuple[list[Word], int, int]:
    """Due reviews first, then new words in frequency order.

    When there are more reviews than room, words missed earlier today go
    in first, then the most overdue.

    Words that share an English prompt, such as 女 and 妻 ("woman"), never
    share a session, so one prompt doesn't stand for two answers at once.
    The later one waits for the next session.
    """
    due = sorted(
        (item for item in progress.values() if item.is_due(today)),
        key=lambda item: (
            not item.relearning_on(today), item.due or today, item.word_id,
        ),
    )
    reviews = _one_per_prompt(_known_words(words, due))[:settings.length]
    rng.shuffle(reviews)

    budget = max(
        0,
        settings.new_per_day - introduced_today(progress.values(), today),
    )
    room = min(budget, settings.length - len(reviews))
    studied = _studied_words(words, progress)
    prompts = {word.english for word in reviews}
    fresh: list[Word] = []
    for word in words.in_categories(settings.categories):
        if len(fresh) >= room:
            break
        if (
            word.id in progress
            or _entry(word) in studied
            or word.english in prompts
        ):
            continue
        fresh.append(word)
        prompts.add(word.english)

    if not reviews and not fresh:
        if not settings.categories:
            raise NothingToStudy(
                "No reviews are due today. Pick at least one group to learn "
                "new words from."
            )
        if budget == 0:
            raise NothingToStudy(
                f"No reviews are due, and today's {settings.new_per_day} new "
                "words have been started, drills included. Come back "
                "tomorrow, or practice a word range."
            )
        raise NothingToStudy(
            "No reviews are due and every word in the chosen groups has "
            "been started. Pick another group or practice a word range."
        )
    return reviews + fresh, len(fresh), len(reviews)


def _hardest_first(item: Progress) -> tuple[float, int, int]:
    """Lowest accuracy first, then the most answered."""
    return item.accuracy or 0.0, -item.seen, item.word_id


def _plan_difficult(
    words: WordList,
    progress: dict[int, Progress],
    settings: Settings,
    rng: random.Random,
) -> list[Word]:
    hard = sorted(
        (item for item in progress.values() if item.is_difficult),
        key=_hardest_first,
    )
    chosen = _unique(_known_words(words, hard))[:settings.length]
    if not chosen:
        raise NothingToStudy(
            "No difficult words yet. Words you get right less than 70% "
            "of the time show up here."
        )
    rng.shuffle(chosen)
    return chosen


def start_session(
    words: WordList,
    store: Store,
    settings: Settings,
    *,
    clock: Clock = datetime.now,
    rng: random.Random | None = None,
) -> Session:
    """Build a session from the start-screen settings.

    Raises:
        InvalidRange: the range fields are out of bounds.
        NothingToStudy: the chosen mode has no words right now.
    """
    if not MIN_LENGTH <= settings.length <= MAX_LENGTH:
        raise SessionError(
            f"Session length must be between {MIN_LENGTH} and {MAX_LENGTH}."
        )
    rng = rng or random.Random()
    today = clock().date()
    progress = store.all_progress()
    practiced: frozenset[int] = frozenset()

    if settings.mode is Mode.SRS:
        queue, new_count, review_count = _plan_srs(
            words, progress, settings, today, rng,
        )
        gradable = frozenset(word.id for word in queue)
    else:
        if settings.mode is Mode.RANGE:
            check_range(settings.range_start, settings.range_end, words)
            # A drill over the second 何 asks the one already studied, so
            # the word keeps one schedule.
            studied = _studied_words(words, progress)
            queue = _unique(
                studied.get(_entry(word), word)
                for word in words.in_range(
                    settings.range_start, settings.range_end,
                )
            )
            rng.shuffle(queue)
        else:
            queue = _plan_difficult(words, progress, settings, rng)
        new_ids = {word.id for word in queue if word.id not in progress}
        due_ids = {
            word.id for word in queue
            if word.id in progress and progress[word.id].is_due(today)
        }
        gradable = frozenset(new_ids | due_ids)
        new_count = len(new_ids)
        review_count = len(due_ids)
        if settings.mode is Mode.DIFFICULT:
            practiced = frozenset(word.id for word in queue) - gradable

    return Session(
        words,
        store,
        settings,
        queue,
        gradable,
        new_count=new_count,
        review_count=review_count,
        practiced=practiced,
        clock=clock,
        rng=rng,
    )

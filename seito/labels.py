"""Text the two interfaces share, so GTK and Qt say the same things."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from seito.session import (
    TIMER_SECONDS,
    AnswerResult,
    CategoryInfo,
    Overview,
    Session,
    SessionSummary,
    Show,
    Status,
    TimerLevel,
    WordRow,
)
from seito.srs import DIFFICULT_ACCURACY
from seito.store import Mode, SessionRecord
from seito.words import CATEGORY_NAMES, Word, WordList, normalize

# Longer than any word in the list, short enough to show in full.
MAX_ANSWER_LENGTH = 40

MODE_CHOICES = {
    # The history and the chart call it SRS, so the name is given here once.
    Mode.SRS: "Spaced repetition (SRS)",
    Mode.RANGE: "Word range",
    Mode.DIFFICULT: "Difficult words",
}
MODE_TITLES = {
    Mode.SRS: "Spaced repetition",
    Mode.RANGE: "Word range",
    Mode.DIFFICULT: "Difficult words",
}

START_STATS = {
    "due": "Due today",
    "new": "New today",
    "studied": "Studied",
    "accuracy": "Accuracy",
}
PROGRESS_STATS = {
    "studied": "Studied",
    "mastered": "Mastered",
    "due": "Due today",
    "difficult": "Difficult",
    "accuracy": "Accuracy",
    "late": "Late",
}
RESULT_ROWS = (
    ("words", "Words asked"),
    ("first_try", "Right the first time"),
    ("answers", "Answers"),
    ("mistakes", "Mistakes"),
    ("late", "Late"),
    ("percent", "Accuracy"),
)
HISTORY_COLUMNS = ("Finished", "Mode", "Words", "Mistakes", "Late", "Success")
WORD_COLUMNS = (
    "#", "Word", "Kana", "English", "Status", "Accuracy", "Next review",
    "Gap", "Seen", "Last seen", "Ease",
)
# Which of WORD_COLUMNS hold numbers.
WORD_NUMERIC = (
    True, False, False, False, False, True, False, True, True, False, True,
)
# The two Japanese captions depend on the spelling and reading.
FEEDBACK_ROWS = (
    ("prompt", "English"),
    ("expected", ""),
    ("kana", ""),
    ("answer", "Your answer"),
    ("also", "Also right"),
)

LENGTH = "Words per session"
RANGE_TITLE = "Ranks"
RANGE_FROM = "From"
RANGE_TO = "to"
NEW_WORDS_FROM = "New words from"
TIMER_TITLE = "Timer"
TIMER_HINT = "Answer before time runs out"
TIMER_LEVEL_TITLE = "Time per word"
# In TimerLevel order, which is the order the choice lists them in.
TIMER_LEVELS = {
    level: f"{name}, {TIMER_SECONDS[level]} s"
    for level, name in (
        (TimerLevel.EASY, "Easy"),
        (TimerLevel.MEDIUM, "Medium"),
        (TimerLevel.HARD, "Hard"),
    )
}
LATE_VERDICT = "Too slow"
LATE_ANSWER = "Nothing sent in time"
PROMPT_HINT = "Type it in Japanese, then press Enter"
NO_SESSIONS = "No sessions yet"
NO_SESSIONS_HINT = "Finish or stop a session to see it here."
TODAY_FORMAT = "%A %-d %B"
MODE_HEADING = "Mode"
PREVIOUS_WORD = "Previous word"
SIDE_PLACEHOLDER = "Your last answer is checked here while you type the next."
THIS_SESSION = "This session"
SESSION_COUNTS = (("right", "right"), ("missed", "missed"), ("late", "late"))
MISSED_TITLE = "Missed this session"
NOTHING_MISSED = "Nothing missed."
PERCENT_CAPTION = "of your answers right"
CHART_TITLE = "Success per session"
RECENT_TITLE = "Recent sessions"
SESSION_WORDS_TITLE = "Words this session"
# The short verdict on the feedback chip, for each answer_state.
VERDICT_CHIPS = {
    "correct": "Right", "again": "Comes back",
    "wrong": "Wrong", "late": "Too slow",
}
NO_DIFFICULT_WORDS = "No difficult words yet."

CANT_START = "Can't start"
STORE_PROBLEM = "Problem with the data folder"
UNEXPECTED = "Something went wrong"
UNEXPECTED_HINT = "If anything looks wrong now, restart Seito."

WORDS_TITLE = "Words"
WORDS_TOOLTIP = "Every word with its progress and schedule"
WORDS_SEARCH_HINT = "Search kanji, kana, English or rank"
SHOW_TITLE = "Show"
GROUP_TITLE = "Group"
# The first of each is what the Words window opens on.
SHOW_CHOICES = {
    Show.STUDIED: "Studied",
    Show.DUE: "Due",
    Show.DIFFICULT: "Difficult",
    Show.MASTERED: "Mastered",
    Show.NEW: "New",
    Show.ALL: "All",
}
GROUP_CHOICES: dict[int | None, str] = {None: "All", **CATEGORY_NAMES}
STATUS_NAMES = {
    Status.NEW: "New",
    Status.LEARNING: "Learning",
    Status.DUE: "Due",
    Status.DIFFICULT: "Difficult",
    Status.MASTERED: "Mastered",
}
_NOTHING_SHOWN = {
    Show.STUDIED: "No studied words yet",
    Show.DUE: "Nothing due today",
    Show.DIFFICULT: "No difficult words",
    Show.MASTERED: "No mastered words yet",
    Show.NEW: "No new words left",
    Show.ALL: "No words",
}
# Above every number, so a word without a value sorts last.
_NO_VALUE = math.inf
# The results score is colored as right from here, as late below LOW_SCORE.
GOOD_SCORE = 80
LOW_SCORE = 60
# How bad an answer_state is, for a word answered more than once. A word
# that came back after "again" and was then typed right is done, so its
# later "correct" wins.
_STATE_RANK = {"again": -1, "correct": 0, "late": 1, "wrong": 2}
# The most bubbles the session card shows. A longer session gives each
# one several words.
MAX_SLOTS = 40


@dataclass(frozen=True)
class MissedWord:
    """A word answered wrong or late this session, and how often."""

    word: Word
    misses: int
    late: int


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def percent_text(value: int | None) -> str:
    return "-" if value is None else f"{value}%"


def overview_values(overview: Overview) -> dict[str, str]:
    """The numbers for the START_STATS and PROGRESS_STATS tiles."""
    return {
        "due": str(overview.due),
        "new": str(overview.new_today),
        "studied": str(overview.studied),
        "mastered": str(overview.mastered),
        "difficult": str(overview.difficult),
        "accuracy": percent_text(overview.accuracy),
        "late": str(overview.late),
    }


def result_values(summary: SessionSummary) -> dict[str, str]:
    """The numbers for the RESULT_ROWS to show.

    Late shows only after a timed session, and then even at 0.
    """
    words = str(summary.words)
    if not summary.completed:
        words = f"{summary.words} of {summary.total}"
    values = {
        "words": words,
        "first_try": str(summary.first_try),
        "answers": str(summary.answers),
        "mistakes": str(summary.mistakes),
        "late": str(summary.late),
        "percent": percent_text(summary.percent),
    }
    if not summary.timed:
        del values["late"]
    return values


def history_cells(record: SessionRecord) -> tuple[str, ...]:
    """One history row, a cell for each of HISTORY_COLUMNS."""
    return (
        record.finished.strftime("%Y-%m-%d %H:%M"),
        record.mode_label,
        str(record.words),
        str(record.mistakes),
        str(record.late),
        percent_text(record.percent),
    )


def word_cells(row: WordRow, today: date) -> tuple[str, ...]:
    """One word-list row, a cell for each of WORD_COLUMNS.

    A new word has no schedule or accuracy, so those cells show a dash.
    """
    word, progress = row.word, row.progress
    cells = (
        str(word.id), word.japanese, word.kana, word.english,
        STATUS_NAMES[row.status],
    )
    if progress is None or row.status is Status.NEW:
        return (*cells, "-", "-", "-", "0", "-", "-")
    last = progress.last_reviewed
    return (
        *cells,
        accuracy_text(row),
        next_review_text(progress.due, today),
        plural(progress.interval, "day"),
        str(progress.seen),
        "-" if last is None else last.strftime("%Y-%m-%d"),
        f"{progress.ease:.1f}",
    )


def accuracy_text(row: WordRow) -> str:
    """The share right, then right and wrong answers: "80% (4/1)".

    Late answers, when there are any, come third: "57% (4/1/2)".
    """
    progress, percent = row.progress, row.percent
    if progress is None or percent is None:
        return "-"
    counts = f"{progress.correct}/{progress.wrong}"
    if progress.late:
        counts += f"/{progress.late}"
    return f"{percent}% ({counts})"


def next_review_text(due: date | None, today: date) -> str:
    """When a studied word comes back, e.g. "tomorrow" or "2 days overdue".

    A word with no due date is due now.
    """
    if due is None:
        return "overdue"
    days = (due - today).days
    if days < 0:
        return f"{plural(-days, 'day')} overdue"
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f"in {days} days"


def word_sort_keys(row: WordRow) -> tuple[float | str, ...]:
    """What a row sorts by, a key for each of WORD_COLUMNS.

    Numbers sort as numbers. A new word has no schedule or accuracy, and
    its blank keys there sort after every value.
    """
    word, progress = row.word, row.progress
    values = (
        word.id, word.japanese, normalize(word.kana), word.english.casefold(),
        tuple(Status).index(row.status),
    )
    if progress is None or row.status is Status.NEW:
        blank = _NO_VALUE
        return (*values, blank, blank, blank, 0, blank, blank)
    last = progress.last_reviewed
    return (
        *values,
        _NO_VALUE if row.percent is None else row.percent,
        # No due date means due now, ahead of every dated review.
        0 if progress.due is None else progress.due.toordinal(),
        progress.interval,
        progress.seen,
        _NO_VALUE if last is None else last.toordinal(),
        progress.ease,
    )


def compare_word_keys(
    one: float | str, other: float | str, descending: bool,
) -> int:
    """-1, 0 or 1 for two keys of a column, for a table's sort.

    The table turns the result around for a descending sort, so a blank
    is turned around here first and stays last either way.
    """
    if (one == _NO_VALUE) == (other == _NO_VALUE):
        return (one > other) - (one < other)
    last = 1 if one == _NO_VALUE else -1
    return -last if descending else last


def words_count_text(shown: int, total: int) -> str:
    """The line under the Words filters, e.g. "42 of 999 words"."""
    return f"{shown} of {plural(total, 'word')}"


def words_empty_text(
    query: str, show: Show, group: int | None,
) -> tuple[str, str]:
    """Title and hint for a word list with nothing to show."""
    title = "No matching words" if normalize(query) else _NOTHING_SHOWN[show]
    if show is Show.ALL and group is None:
        return title, "Search by kanji, kana, English or rank."
    return title, "Pick All to see the whole list."


def mistakes_text(count: int, late: int = 0) -> str:
    """The count on the study page, e.g. "3 mistakes, 2 late"."""
    text = plural(count, "mistake")
    return f"{text}, {late} late" if late else text


def new_count(info: CategoryInfo) -> str:
    """How many words of a group have not been started yet."""
    return f"{info.new} new"


def range_hint(words: WordList) -> str:
    return (
        f"{words.first_id} is the most common word, "
        f"{words.last_id} the least common."
    )


def unexpected_text(error: BaseException) -> str:
    """The body of the message for an error that is a bug."""
    return f"{type(error).__name__}: {error}\n\n{UNEXPECTED_HINT}"


def mode_hint(mode: Mode, overview: Overview | None, new_per_day: int) -> str:
    """The line under the mode choice that says what the mode does."""
    if mode is Mode.SRS:
        left = (
            "" if overview is None else f" ({overview.new_today} left today)"
        )
        return (
            "Reviews due today come first, then new words from the groups "
            f"below, most common first, up to {new_per_day} a day{left}."
        )
    if mode is Mode.RANGE:
        return (
            "Practice words by frequency rank, both ends included. Only new "
            "or due words move in your schedule."
        )
    count = "" if overview is None else f" ({overview.difficult} right now)"
    return (
        "Words you get right less than "
        f"{round(DIFFICULT_ACCURACY * 100)}% of the time{count}. "
        "The first answer to each counts towards its accuracy."
    )


def session_title(session: Session) -> str:
    """What the study screen says it is running."""
    if session.mode is Mode.SRS:
        parts = []
        if session.review_count:
            parts.append(plural(session.review_count, "review"))
        if session.new_count:
            parts.append(f"{session.new_count} new")
        title = MODE_TITLES[Mode.SRS]
        return f"{title}: {', '.join(parts)}" if parts else title
    if session.mode is Mode.RANGE:
        settings = session.settings
        return (
            f"{MODE_TITLES[Mode.RANGE]} "
            f"{settings.range_start}-{settings.range_end}"
        )
    return MODE_TITLES[session.mode]


def results_text(summary: SessionSummary) -> tuple[str, str]:
    """The results screen's title and the sentence under it."""
    if summary.completed:
        title = "Session complete"
        text = (
            f"{plural(summary.words, 'word')}, "
            f"{percent_text(summary.percent)} of your answers right."
        )
    else:
        # Words asked, as in the history. The study page counts the words
        # typed right, which can be fewer.
        title = "Session stopped"
        text = (
            f"Stopped after asking {summary.words} of "
            f"{plural(summary.total, 'word')}."
        )
    if summary.answers and summary.record is None:
        text += " It could not be added to your history."
    elif not summary.completed:
        text += " Your answers so far are saved."
    return title, text


def answer_state(result: AnswerResult) -> str:
    """How an answer went: "correct", "wrong", "late" or "again".

    "again" is a right answer that spelled another word with the same
    prompt, so the asked word comes back. "late" is time running out.
    """
    if result.late:
        return "late"
    if result.borrowed:
        return "again"
    return "correct" if result.correct else "wrong"


def verdict(result: AnswerResult) -> str:
    """The heading over the feedback for an answer."""
    if result.late:
        return LATE_VERDICT
    if result.borrowed and result.matched is not None:
        return (
            f"Right, that is {result.matched.japanese}. Another word fits "
            "too and comes back."
        )
    return "Correct" if result.correct else "Wrong"


def answer_text(result: AnswerResult) -> str:
    """What the "Your answer" row shows."""
    return LATE_ANSWER if result.late else result.answer


def japanese_caption(text: str) -> str:
    """The script of a spelling or reading on the previous word card."""
    scripts = {
        unicodedata.name(ch, "").partition(" ")[0]
        for ch in unicodedata.normalize("NFKC", text)
    }
    if "CJK" in scripts:
        return "Kanji"
    if "KATAKANA" in scripts:
        return "Kana" if "HIRAGANA" in scripts else "Katakana"
    return "Hiragana"


def feedback_words(
    words: WordList, result: AnswerResult,
) -> tuple[Word | None, list[str]]:
    """The answer to show for `result`, and the others that also fit.

    An answer that spelled another word with the same prompt shows
    nothing: the asked word comes back, and the next try counts as the
    first.
    """
    if result.borrowed:
        return None, []
    shown = result.word
    others: list[str] = []
    for word in words.same_prompt(result.word):
        if word.display != shown.display and word.display not in others:
            others.append(word.display)
    return shown, others


def next_session_text(
    mode: Mode,
    overview: Overview | None,
    length: int,
    new_left: int,
    range_size: int | None,
) -> str:
    """What Start would ask, e.g. "Next: up to 10 reviews + 10 new"."""
    if overview is None:
        return "Next: -"
    if mode is Mode.RANGE:
        if not range_size:
            return "Next: pick a valid range"
        return f"Next: up to {plural(range_size, 'word')}"
    if mode is Mode.DIFFICULT:
        count = min(overview.difficult, length)
        if not count:
            return "Next: no difficult words yet"
        return f"Next: up to {count} difficult"
    reviews = min(overview.due, length)
    new = min(overview.new_today, length - reviews, new_left)
    if not reviews and not new:
        return "Next: nothing due or new today"
    parts = []
    if reviews:
        parts.append(plural(reviews, "review"))
    if new:
        parts.append(f"{new} new")
    return "Next: up to " + " + ".join(parts)


def missed_count_text(misses: int, late: int) -> str:
    """How a missed word went, e.g. "2 misses, 1 late"."""
    parts = []
    if misses:
        parts.append(f"{misses} miss" if misses == 1 else f"{misses} misses")
    if late:
        parts.append(f"{late} late")
    return ", ".join(parts)


def mastered_text(count: int) -> str:
    return f"{count} mastered"


def session_counts(session: Session) -> dict[str, int]:
    """The study page's tally, keyed as SESSION_COUNTS."""
    return {
        "right": session.done,
        "missed": session.mistakes,
        "late": session.late,
    }


def session_slots(
    results: Sequence[AnswerResult], total: int,
) -> list[str | None]:
    """One slot per word of the session, in the order they were typed right.

    A done word's slot holds its worst answer_state on the way: "wrong",
    "late", or "correct" when it never missed. Words not done yet are None.
    Above MAX_SLOTS words, each of MAX_SLOTS slots stands for a run of them
    and fills once all of its words are done, with the worst among them.
    """
    worst: dict[int, str] = {}
    done: list[int] = []
    for result in results:
        state = answer_state(result)
        word_id = result.word.id
        if state in ("wrong", "late"):
            if _STATE_RANK[state] > _STATE_RANK[worst.get(word_id, "correct")]:
                worst[word_id] = state
        elif state == "correct" and word_id not in done:
            done.append(word_id)
    slots: list[str | None] = [
        worst.get(word_id, "correct") for word_id in done[:total]
    ]
    slots += [None] * (total - len(slots))
    if total <= MAX_SLOTS:
        return slots
    shared: list[str | None] = []
    for index in range(MAX_SLOTS):
        start = index * total // MAX_SLOTS
        end = (index + 1) * total // MAX_SLOTS
        states = [state for state in slots[start:end] if state is not None]
        if len(states) < end - start:
            shared.append(None)
        else:
            shared.append(max(states, key=_STATE_RANK.__getitem__))
    return shared


def missed_words(results: Sequence[AnswerResult]) -> list[MissedWord]:
    """The words answered wrong or late, in the order first missed."""
    counts: dict[int, list[int]] = {}
    words: dict[int, Word] = {}
    for result in results:
        state = answer_state(result)
        if state not in ("wrong", "late"):
            continue
        tally = counts.setdefault(result.word.id, [0, 0])
        tally[0 if state == "wrong" else 1] += 1
        words[result.word.id] = result.word
    return [
        MissedWord(words[word_id], misses, late)
        for word_id, (misses, late) in counts.items()
    ]


def session_words(
    results: Sequence[AnswerResult],
) -> list[tuple[Word, str]]:
    """Each word asked, in the order first answered, with its worst
    answer_state: "wrong" over "late" over "correct" over "again".

    A word that came back and was then typed right shows as "correct", as
    in session_slots."""
    worst: dict[int, tuple[Word, str]] = {}
    for result in results:
        state = answer_state(result)
        seen = worst.get(result.word.id)
        if seen is None or _STATE_RANK[state] > _STATE_RANK[seen[1]]:
            worst[result.word.id] = (result.word, state)
    return list(worst.values())


def score_state(percent: int | None) -> str | None:
    """The answer_state the results score is colored as, if any."""
    if percent is None:
        return None
    if percent >= GOOD_SCORE:
        return "correct"
    if percent < LOW_SCORE:
        return "late"
    return None

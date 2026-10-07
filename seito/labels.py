"""Text the two interfaces share, so GTK and Qt say the same things."""

from __future__ import annotations

from seito.session import (
    AnswerResult,
    CategoryInfo,
    Overview,
    Session,
    SessionSummary,
)
from seito.srs import DIFFICULT_ACCURACY
from seito.store import Mode, SessionRecord
from seito.words import Word, WordList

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
}
RESULT_ROWS = (
    ("words", "Words asked"),
    ("first_try", "Right the first time"),
    ("answers", "Answers"),
    ("mistakes", "Mistakes"),
    ("percent", "Accuracy"),
)
HISTORY_COLUMNS = ("Finished", "Mode", "Words", "Mistakes", "Success")
FEEDBACK_ROWS = (
    ("prompt", "Previous word"),
    ("expected", "Correct answer"),
    ("also", "Also right"),
    ("answer", "Your answer"),
)

LENGTH = "Words per session"
RANGE_TITLE = "Ranks"
RANGE_FROM = "From"
RANGE_TO = "to"
NEW_WORDS_FROM = "New words from"
PROMPT_HINT = "Type it in Japanese, then press Enter"
NO_ANSWERS_YET = "No answers yet"
NO_SESSIONS = "No sessions yet"
NO_SESSIONS_HINT = "Finish or stop a session to see it here."

CANT_START = "Can't start"
STORE_PROBLEM = "Problem with the data folder"
UNEXPECTED = "Something went wrong"
UNEXPECTED_HINT = "If anything looks wrong now, restart Seito."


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
    }


def result_values(summary: SessionSummary) -> dict[str, str]:
    """The numbers for RESULT_ROWS."""
    words = str(summary.words)
    if not summary.completed:
        words = f"{summary.words} of {summary.total}"
    return {
        "words": words,
        "first_try": str(summary.first_try),
        "answers": str(summary.answers),
        "mistakes": str(summary.mistakes),
        "percent": percent_text(summary.percent),
    }


def history_cells(record: SessionRecord) -> tuple[str, ...]:
    """One history row, a cell for each of HISTORY_COLUMNS."""
    return (
        record.finished.strftime("%Y-%m-%d %H:%M"),
        record.mode_label,
        str(record.words),
        str(record.mistakes),
        percent_text(record.percent),
    )


def mistakes_text(count: int) -> str:
    return plural(count, "mistake")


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
            "Practise words by frequency rank, both ends included. Only new "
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
    """How an answer went: "correct", "wrong" or "again".

    "again" is a right answer that spelled another word already known, so
    the asked word comes back.
    """
    if result.borrowed:
        return "again"
    return "correct" if result.correct else "wrong"


def verdict(result: AnswerResult) -> str:
    """The heading over the feedback for an answer."""
    if result.borrowed and result.matched is not None:
        return (
            f"Right, that is {result.matched.japanese}. Another word fits "
            "too and comes back."
        )
    return "Correct" if result.correct else "Wrong"


def feedback_words(
    words: WordList, result: AnswerResult,
) -> tuple[Word | None, list[str]]:
    """The answer to show for `result`, and the others that also fit.

    A right answer may spell another word with the same prompt, and that
    word is the one shown. When it was already known, nothing is shown:
    the asked word comes back, and the next try is graded.
    """
    if result.borrowed:
        return None, []
    shown = result.matched or result.word
    others: list[str] = []
    for word in words.same_prompt(result.word):
        if word.display != shown.display and word.display not in others:
            others.append(word.display)
    return shown, others

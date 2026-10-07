"""SQLite storage for progress, finished sessions and settings.

All times are local wall-clock time, stored as ISO text without an offset.
The database file and its folder are created on the first write, so
opening the app and closing it again leaves nothing behind.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, TypeVar

from seito.paths import DB_NAME
from seito.srs import Progress

SCHEMA_VERSION = 1

RowT = TypeVar("RowT")

# Run once, on a new or empty file, as one transaction: a file that has a
# schema_version always has every table.
SCHEMA = f"""
BEGIN;
CREATE TABLE progress (
    word_id       INTEGER PRIMARY KEY,
    interval      INTEGER NOT NULL DEFAULT 0,
    reps          INTEGER NOT NULL DEFAULT 0,
    ease          REAL    NOT NULL DEFAULT 2.5,
    due           TEXT,
    last_reviewed TEXT,
    seen          INTEGER NOT NULL DEFAULT 0,
    correct       INTEGER NOT NULL DEFAULT 0,
    wrong         INTEGER NOT NULL DEFAULT 0,
    introduced    TEXT
);
CREATE TABLE sessions (
    id          INTEGER PRIMARY KEY,
    started     TEXT,
    finished    TEXT    NOT NULL,
    mode        TEXT    NOT NULL CHECK (mode IN ('srs', 'range', 'difficult')),
    range_start INTEGER,
    range_end   INTEGER,
    words       INTEGER NOT NULL,
    answers     INTEGER NOT NULL,
    mistakes    INTEGER NOT NULL
);
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT INTO meta (key, value) VALUES ('schema_version', '{SCHEMA_VERSION}');
COMMIT;
"""


class StoreError(Exception):
    """The database can't be used, e.g. it is damaged or from a newer Seito."""


class Mode(str, Enum):
    SRS = "srs"
    RANGE = "range"
    DIFFICULT = "difficult"


@dataclass(frozen=True)
class SessionRecord:
    """One row of the session history.

    `answers` counts every submitted answer including retries of missed
    words, `mistakes` the wrong ones. Rows copied from the old app have no
    start time, and old range rows only know where the range ended.
    """

    finished: datetime
    mode: Mode
    words: int
    answers: int
    mistakes: int
    started: datetime | None = None
    range_start: int | None = None
    range_end: int | None = None
    id: int | None = None

    @property
    def correct_answers(self) -> int:
        return self.answers - self.mistakes

    @property
    def accuracy(self) -> float | None:
        """Share of answers that were right, as a percentage."""
        if not self.answers:
            return None
        return 100 * self.correct_answers / self.answers

    @property
    def percent(self) -> int | None:
        """Accuracy rounded down, so 100 means every answer was right."""
        if not self.answers:
            return None
        return 100 * self.correct_answers // self.answers

    @property
    def mode_label(self) -> str:
        if self.mode is Mode.SRS:
            return "SRS"
        if self.mode is Mode.DIFFICULT:
            return "Difficult"
        if self.range_start is None and self.range_end is None:
            return "Range"
        if self.range_start is None:
            return f"Range to {self.range_end}"
        return f"Range {self.range_start}-{self.range_end}"


def _date_text(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _time_text(value: datetime | None) -> str | None:
    return value.replace(microsecond=0).isoformat() if value else None


def _parse_date(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def _parse_time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _reason(error: OSError, path: Path) -> str:
    """The OS error for a message that already names `path`."""
    if not error.strerror:
        return str(error)
    if error.filename and Path(error.filename) != path:
        return f"{error.strerror} ({error.filename})"
    return error.strerror


class Store:
    """Progress and history in `<data_dir>/seito.db`."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / DB_NAME
        self._conn: sqlite3.Connection | None = None
        self._depth = 0

    @property
    def exists(self) -> bool:
        return self._conn is not None or self.path.exists()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _roll_back_interrupted_write(self) -> None:
        """Let SQLite undo a write that a crash or power cut left half done.

        Such a write leaves a journal beside the file. A read-only
        connection can't replay it and refuses the file, on every launch.
        One read on a normal connection puts back the last committed state.
        """
        journal = self.path.with_name(f"{self.path.name}-journal")
        if not journal.exists():
            return
        try:
            with closing(sqlite3.connect(self.path)) as conn:
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.Error as error:
            raise StoreError(f"Can't open {self.path}: {error}") from error

    def _schema_version(self) -> int | None:
        """Check an existing file read-only and return its schema version.

        Returns None for a new or empty file. Anything else that is not an
        intact Seito database this version can use is refused here, before
        Seito writes to it. The one write that may come first is SQLite
        rolling back an interrupted write of its own.
        """
        try:
            if self.path.stat().st_size == 0:
                return None
        except FileNotFoundError:
            return None
        except OSError as error:
            raise StoreError(
                f"Can't open {self.path}: {_reason(error, self.path)}"
            ) from error
        self._roll_back_interrupted_write()
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        problems: list[str] = []
        try:
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                names = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE name NOT LIKE 'sqlite_%'"
                    )
                }
                row = None
                if "meta" in names:
                    row = conn.execute(
                        "SELECT value FROM meta WHERE key = 'schema_version'"
                    ).fetchone()
                    # Damage in a table that a session never reads, such as
                    # the history, would otherwise only show up after every
                    # answer had been written into the damaged file.
                    problems = [
                        str(line) for (line,) in
                        conn.execute("PRAGMA quick_check")
                    ]
        except sqlite3.Error as error:
            raise StoreError(f"Can't open {self.path}: {error}") from error
        if row is None:
            if names:
                raise StoreError(f"{self.path} is not a Seito database.")
            return None
        if problems != ["ok"]:
            detail = problems[0].replace("*** in database main ***", "")
            raise StoreError(
                f"{self.path} is damaged and was left as it is: "
                f"{' '.join(detail.split())}"
            )
        try:
            version = int(row[0])
        except (TypeError, ValueError):
            raise StoreError(
                f"{self.path} is damaged: its schema version is {row[0]!r}."
            ) from None
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"{self.path} was written by a newer version of Seito."
            )
        return version

    @staticmethod
    def _add_missing_columns(conn: sqlite3.Connection) -> None:
        """Bring a version 1 file up to the current tables.

        The first version 1 files have no progress.introduced. It stays
        empty for their rows, so those words don't count against today's
        new words.
        """
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(progress)")
        }
        if "introduced" not in columns:
            conn.execute("ALTER TABLE progress ADD COLUMN introduced TEXT")

    def _open(self) -> sqlite3.Connection:
        version = self._schema_version()
        try:
            conn = sqlite3.connect(self.path, isolation_level=None)
        except sqlite3.Error as error:
            raise StoreError(f"Can't open {self.path}: {error}") from error
        try:
            if version is None:
                conn.executescript(SCHEMA)
            else:
                self._add_missing_columns(conn)
        except sqlite3.Error as error:
            conn.close()
            raise StoreError(f"Can't open {self.path}: {error}") from error
        return conn

    def _reader(self) -> sqlite3.Connection | None:
        if self._conn is None and self.path.exists():
            self._conn = self._open()
        return self._conn

    def _writer(self) -> sqlite3.Connection:
        if self._conn is None:
            try:
                self.data_dir.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise StoreError(
                    f"Can't create {self.data_dir}: "
                    f"{_reason(error, self.data_dir)}"
                ) from error
            self._conn = self._open()
        return self._conn

    def _read(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple]:
        conn = self._reader()
        if conn is None:
            return []
        try:
            return conn.execute(sql, params).fetchall()
        except sqlite3.Error as error:
            raise StoreError(f"Can't read {self.path}: {error}") from error

    def _write(self, sql: str, params: tuple[Any, ...] = ()) -> int | None:
        conn = self._writer()
        try:
            return conn.execute(sql, params).lastrowid
        except sqlite3.Error as error:
            raise StoreError(f"Can't save to {self.path}: {error}") from error

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes so they all land or none do."""
        outer = self._depth == 0
        if outer:
            self._write("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if outer:
                self._writer().execute("ROLLBACK")
            raise
        self._depth -= 1
        if outer:
            self._write("COMMIT")

    # ------------------------------------------------------------------
    # Progress
    # ------------------------------------------------------------------

    _PROGRESS_COLUMNS = (
        "word_id, interval, reps, ease, due, last_reviewed, "
        "seen, correct, wrong, introduced"
    )

    def _parsed(self, what: str, parse: Callable[[], RowT]) -> RowT:
        """Run `parse` on a row and report a bad value as a damaged file."""
        try:
            return parse()
        except (TypeError, ValueError) as error:
            raise StoreError(
                f"{self.path} is damaged: {what} can't be read ({error})."
            ) from error

    def _progress_from_row(self, row: tuple) -> Progress:
        return self._parsed(
            f"the progress of word {row[0]!r}",
            lambda: Progress(
                word_id=int(row[0]),
                interval=int(row[1]),
                reps=int(row[2]),
                ease=float(row[3]),
                due=_parse_date(row[4]),
                last_reviewed=_parse_time(row[5]),
                seen=int(row[6]),
                correct=int(row[7]),
                wrong=int(row[8]),
                introduced=_parse_date(row[9]),
            ),
        )

    def all_progress(self) -> dict[int, Progress]:
        rows = self._read(f"SELECT {self._PROGRESS_COLUMNS} FROM progress")
        progress = (self._progress_from_row(row) for row in rows)
        return {item.word_id: item for item in progress}

    def get_progress(self, word_id: int) -> Progress | None:
        rows = self._read(
            f"SELECT {self._PROGRESS_COLUMNS} FROM progress WHERE word_id = ?",
            (word_id,),
        )
        return self._progress_from_row(rows[0]) if rows else None

    def save_progress(self, progress: Progress) -> None:
        self._write(
            f"INSERT OR REPLACE INTO progress ({self._PROGRESS_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                progress.word_id,
                progress.interval,
                progress.reps,
                progress.ease,
                _date_text(progress.due),
                _time_text(progress.last_reviewed),
                progress.seen,
                progress.correct,
                progress.wrong,
                _date_text(progress.introduced),
            ),
        )

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def add_session(self, record: SessionRecord) -> SessionRecord:
        """Append a finished session and return it with its id."""
        row_id = self._write(
            "INSERT INTO sessions (started, finished, mode, range_start, "
            "range_end, words, answers, mistakes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _time_text(record.started),
                _time_text(record.finished),
                record.mode.value,
                record.range_start,
                record.range_end,
                record.words,
                record.answers,
                record.mistakes,
            ),
        )
        return replace(record, id=row_id)

    def _record_from_row(self, row: tuple) -> SessionRecord:
        def optional(value: Any) -> int | None:
            return None if value is None else int(value)

        return self._parsed(
            f"session {row[0]!r}",
            lambda: SessionRecord(
                id=int(row[0]),
                started=_parse_time(row[1]),
                finished=datetime.fromisoformat(row[2]),
                mode=Mode(row[3]),
                range_start=optional(row[4]),
                range_end=optional(row[5]),
                words=int(row[6]),
                answers=int(row[7]),
                mistakes=int(row[8]),
            ),
        )

    def sessions(self) -> list[SessionRecord]:
        """Every finished session, oldest first."""
        rows = self._read(
            "SELECT id, started, finished, mode, range_start, range_end, "
            "words, answers, mistakes FROM sessions ORDER BY finished, id"
        )
        return [self._record_from_row(row) for row in rows]

    # ------------------------------------------------------------------
    # Meta and settings
    # ------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        rows = self._read("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0][0] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self._write(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, value),
        )

    def load_settings(self) -> dict[str, Any]:
        """The last saved start-screen choices, or {} if there are none."""
        text = self.get_meta("settings")
        if not text:
            return {}
        try:
            settings = json.loads(text)
        except ValueError:
            return {}
        return settings if isinstance(settings, dict) else {}

    def save_settings(self, settings: dict[str, Any]) -> None:
        self.set_meta("settings", json.dumps(settings, sort_keys=True))

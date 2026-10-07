"""One-time copy of progress from the old app's words.db and user_data.csv.

The originals are only hashed and copied, never opened as data. A real
import copies them to `<data dir>/legacy/<timestamp>/`, checks each copy
against the original's sha256 and reads only the copies. A dry run does
the same in a temporary folder and writes nothing.

The old app's schedule is brought in line with this one on the way: the
ease it raised on every right answer is lowered to the starting ease, and
review gaps are capped like any other.
"""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from seito.paths import LEGACY_DIR_NAME
from seito.srs import DEFAULT_EASE, MAX_INTERVAL, Progress
from seito.store import Mode, SessionRecord, Store, read_only_uri
from seito.words import WordList

LEGACY_DB = "words.db"
LEGACY_HISTORY = "user_data.csv"
LEGACY_FILES = (LEGACY_DB, LEGACY_HISTORY)
# Left beside words.db when the old app stopped in the middle of a write.
LEGACY_DB_SIDECARS = (f"{LEGACY_DB}-journal", f"{LEGACY_DB}-wal")

# Date formats written or expected by the old versions of the app.
HISTORY_DATE_FORMATS = (
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d %H:%M",
    "%Y.%m.%d %H:%M",
    "%Y/%m/%d",
    "%Y-%m-%d",
    "%Y.%m.%d",
)
HISTORY_COLUMNS = (
    "Date",
    "Difficulty",
    "Success %",
    "Mistakes",
    "Total words",
)
HISTORY_MODES = {
    "mixed": Mode.SRS,
    "review": Mode.SRS,
    "difficult": Mode.DIFFICULT,
}


class LegacyImportError(Exception):
    """The import stopped before changing the database."""


class AlreadyImported(LegacyImportError):
    pass


@dataclass
class ImportReport:
    source: Path
    hashes: dict[str, str]
    dry_run: bool
    progress: list[Progress] = field(default_factory=list)
    sessions: list[SessionRecord] = field(default_factory=list)
    unmatched: list[tuple[str, str]] = field(default_factory=list)
    duplicates: list[tuple[str, str, int]] = field(default_factory=list)
    kept_existing: list[int] = field(default_factory=list)
    eased: int = 0
    capped: int = 0
    rolled_back: bool = False
    copy_dir: Path | None = None

    def lines(self, today: date) -> list[str]:
        """A plain-text summary for the terminal."""
        out = [f"Source: {self.source}"]
        for name, digest in self.hashes.items():
            out.append(f"  {name}: sha256 {digest}")
        if self.copy_dir is not None:
            out.append(f"Copies kept in: {self.copy_dir}")

        correct = sum(item.correct for item in self.progress)
        wrong = sum(item.wrong for item in self.progress)
        due = sum(1 for item in self.progress if item.is_due(today))
        out.append(
            f"Progress: {_words(len(self.progress))} "
            f"({correct} correct, {wrong} wrong answers), {due} due today"
        )
        for japanese, english in self.unmatched:
            out.append(
                f"  not in the word list, not imported: {japanese} ({english})"
            )
        for japanese, english, word_id in self.duplicates:
            out.append(
                f"  {japanese} ({english}) is listed more than once, "
                f"used #{word_id}"
            )
        if self.kept_existing:
            ids = ", ".join(f"#{word_id}" for word_id in self.kept_existing)
            out.append(f"  already studied here, kept as is: {ids}")
        if self.rolled_back:
            out.append(
                f"  the old app stopped in the middle of a write; {LEGACY_DB} "
                "was read as it was saved before that write"
            )
        if self.eased:
            out.append(
                f"  ease lowered to {DEFAULT_EASE} for {_words(self.eased)}, "
                "as the old app raised it on every right answer"
            )
        if self.capped:
            out.append(
                f"  review gap capped at {MAX_INTERVAL} days for "
                f"{_words(self.capped)}"
            )

        modes = Counter(record.mode.value for record in self.sessions)
        detail = ", ".join(f"{count} {mode}" for mode, count in modes.items())
        total = f"Sessions: {len(self.sessions)}"
        out.append(f"{total} ({detail})" if detail else total)
        for record in self.sessions:
            percent = "-" if record.percent is None else f"{record.percent}%"
            out.append(
                f"  {record.finished:%Y-%m-%d %H:%M}  {record.mode_label:<12}"
                f" {record.words:>3} words  {record.mistakes:>3} wrong"
                f"  {percent:>4}"
            )
        out.append(
            "Dry run: nothing was written."
            if self.dry_run
            else "Import finished."
        )
        return out


def _words(count: int) -> str:
    return f"{count} word" if count == 1 else f"{count} words"


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_verified(source: Path, target_dir: Path, expected: str) -> Path:
    target = target_dir / source.name
    shutil.copy2(source, target)
    if sha256_of(target) != expected:
        raise LegacyImportError(
            f"The copy of {source} does not match the original. "
            "Nothing was imported."
        )
    return target


def _parse_iso_date(text: str | None) -> date | None:
    return datetime.fromisoformat(text).date() if text else None


def _parse_iso_time(text: str | None) -> datetime | None:
    if not text:
        return None
    return datetime.fromisoformat(text).replace(microsecond=0)


def _settle(db_file: Path) -> None:
    """Let SQLite finish or undo a write the old app left half done.

    Needs the journal beside `db_file`. A read-only connection can't do
    this and would read the half-written pages.
    """
    try:
        with closing(sqlite3.connect(db_file)) as conn:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as error:
        raise LegacyImportError(
            f"{LEGACY_DB} is not a database from the old app: {error}"
        ) from error


def fit_schedule(
    progress: list[Progress], today: date,
) -> tuple[list[Progress], int, int]:
    """Bring old schedules within this app's rules.

    Returns the progress and how many words had their ease lowered and
    their review gap capped.
    """
    latest_due = today + timedelta(days=MAX_INTERVAL)
    fitted: list[Progress] = []
    eased = capped = 0
    for item in progress:
        ease = min(item.ease, DEFAULT_EASE)
        interval = min(item.interval, MAX_INTERVAL)
        due = item.due
        if due is not None and due > latest_due:
            due = latest_due
        eased += ease != item.ease
        capped += interval != item.interval or due != item.due
        fitted.append(replace(item, ease=ease, interval=interval, due=due))
    return fitted, eased, capped


def read_legacy_progress(
    db_copy: Path, words: WordList,
) -> tuple[list[Progress], list[tuple[str, str]], list[tuple[str, str, int]]]:
    """Read studied words from a copy of the old words.db.

    Rows are matched to the word list by (japanese, english), which survives
    the reading fixes. Returns the progress rows, the rows that matched no
    word and the rows that matched more than one.
    """
    ids_by_key: dict[tuple[str, str], list[int]] = {}
    for word in words:
        key = (word.japanese, word.english)
        ids_by_key.setdefault(key, []).append(word.id)

    try:
        uri = read_only_uri(db_copy.resolve())
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                "SELECT japanese, english, interval, repetitions, "
                "ease_factor, next_review_date, last_reviewed, times_seen, "
                "times_correct, times_wrong FROM words WHERE times_seen > 0 "
                "ORDER BY id"
            ).fetchall()
    except sqlite3.Error as error:
        raise LegacyImportError(
            f"{LEGACY_DB} is not a database from the old app: {error}"
        ) from error

    progress: list[Progress] = []
    unmatched: list[tuple[str, str]] = []
    duplicates: list[tuple[str, str, int]] = []
    bad: list[str] = []
    for row in rows:
        japanese, english = row[0], row[1]
        ids = ids_by_key.get((japanese, english))
        if not ids:
            unmatched.append((japanese, english))
            continue
        if len(ids) > 1:
            duplicates.append((japanese, english, ids[0]))
        try:
            progress.append(
                Progress(
                    word_id=ids[0],
                    interval=int(row[2] or 0),
                    reps=int(row[3] or 0),
                    ease=float(row[4] or DEFAULT_EASE),
                    due=_parse_iso_date(row[5]),
                    last_reviewed=_parse_iso_time(row[6]),
                    seen=int(row[7]),
                    correct=int(row[8] or 0),
                    wrong=int(row[9] or 0),
                )
            )
        except (TypeError, ValueError):
            bad.append(f"{japanese} ({english}): {tuple(row[2:])}")
    if bad:
        raise LegacyImportError(
            f"Unreadable rows in {LEGACY_DB}, nothing was imported:\n  "
            + "\n  ".join(bad)
        )
    return progress, unmatched, duplicates


def _parse_history_date(text: str) -> datetime:
    for fmt in HISTORY_DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
    raise ValueError(text)


def read_legacy_history(csv_copy: Path) -> list[SessionRecord]:
    """Read a copy of the old user_data.csv.

    A number in Difficulty was the end of a range drill. The old range
    count dropped a word only once it was typed right, so its answers are
    words plus mistakes. The old SRS sessions asked each word once.
    """
    with open(csv_copy, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        try:
            fieldnames = reader.fieldnames or []
            rows = list(reader)
        except UnicodeDecodeError as error:
            raise LegacyImportError(
                f"{LEGACY_HISTORY} is not UTF-8 text ({error.reason} at "
                f"byte {error.start}), nothing was imported."
            ) from error
        except csv.Error as error:
            raise LegacyImportError(
                f"{LEGACY_HISTORY} can't be read as CSV near line "
                f"{reader.line_num} ({error}), nothing was imported."
            ) from error
    missing = [name for name in HISTORY_COLUMNS if name not in fieldnames]
    if missing:
        raise LegacyImportError(
            f"{LEGACY_HISTORY} is missing columns: {', '.join(missing)}"
        )

    records: list[SessionRecord] = []
    bad: list[str] = []
    for line, row in enumerate(rows, start=2):
        try:
            finished = _parse_history_date(row["Date"] or "")
            words = int(row["Total words"])
            mistakes = int(row["Mistakes"])
        except (TypeError, ValueError):
            bad.append(f"line {line}: {dict(row)}")
            continue
        difficulty = (row["Difficulty"] or "").strip()
        if difficulty.isdigit():
            records.append(
                SessionRecord(
                    finished=finished,
                    mode=Mode.RANGE,
                    range_end=int(difficulty),
                    words=words,
                    answers=words + mistakes,
                    mistakes=mistakes,
                )
            )
        elif difficulty.lower() in HISTORY_MODES:
            records.append(
                SessionRecord(
                    finished=finished,
                    mode=HISTORY_MODES[difficulty.lower()],
                    words=words,
                    answers=words,
                    mistakes=mistakes,
                )
            )
        else:
            bad.append(f"line {line}: {dict(row)}")
    if bad:
        raise LegacyImportError(
            f"Unreadable rows in {LEGACY_HISTORY}, nothing was imported:\n  "
            + "\n  ".join(bad)
        )
    return records


def import_legacy(
    source_dir: Path,
    store: Store,
    words: WordList,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> ImportReport:
    """Copy the old app's progress into `store`.

    Rows that match no word are not imported. They are listed in the
    report, kept in meta under "unmatched" and stay in the legacy copy.

    Raises:
        AlreadyImported: this data folder has imported before.
        LegacyImportError: the files are missing, unreadable or the copies
            do not match the originals, or the data folder is inside the
            old app's folder. The database is left untouched; copies
            already made stay in the legacy folder.
    """
    now = (now or datetime.now()).replace(microsecond=0)
    previous = store.get_meta("imported_from")
    if previous:
        when = store.get_meta("imported_at") or "an earlier run"
        raise AlreadyImported(
            f"Progress was already imported from {previous} ({when}). "
            "Nothing was changed."
        )

    source = Path(source_dir).expanduser().resolve()
    if not source.is_dir():
        raise LegacyImportError(f"{source} is not a folder.")
    target = store.data_dir.expanduser().resolve()
    if target.is_relative_to(source):
        # The import writes seito.db and legacy/ into the data folder, and
        # the old app's folder must stay exactly as it was.
        raise LegacyImportError(
            f"The data folder {target} is inside {source}. Pick a data "
            "folder outside the old app's folder."
        )
    found = [
        source / name for name in LEGACY_FILES if (source / name).is_file()
    ]
    if not found:
        raise LegacyImportError(
            f"Neither {LEGACY_DB} nor {LEGACY_HISTORY} is in {source}."
        )
    if (source / LEGACY_DB).is_file():
        found += [
            source / name for name in LEGACY_DB_SIDECARS
            if (source / name).is_file()
        ]
    hashes = {path.name: sha256_of(path) for path in found}
    report = ImportReport(source=source, hashes=hashes, dry_run=dry_run)

    today = now.date()
    if dry_run:
        with tempfile.TemporaryDirectory(prefix="seito-import-") as scratch:
            _read_copies(found, Path(scratch), words, store, report, today)
        return report

    report.copy_dir = _make_copy_dir(store.data_dir, now)
    _read_copies(found, report.copy_dir, words, store, report, today)
    with store.transaction():
        for item in report.progress:
            store.save_progress(item)
        for record in report.sessions:
            store.add_session(record)
        store.set_meta("imported_from", str(source))
        store.set_meta("imported_at", now.isoformat())
        store.set_meta("source_sha256", json.dumps(hashes, sort_keys=True))
        store.set_meta("legacy_copy", str(report.copy_dir))
        if report.unmatched:
            store.set_meta(
                "unmatched",
                json.dumps(report.unmatched, ensure_ascii=False),
            )
    return report


def _read_copies(
    found: list[Path],
    target_dir: Path,
    words: WordList,
    store: Store,
    report: ImportReport,
    today: date,
) -> None:
    """Copy and verify each file, then fill the report from the copies."""
    copies = {
        path.name: _copy_verified(path, target_dir, report.hashes[path.name])
        for path in found
    }
    progress: list[Progress] = []
    if LEGACY_DB in copies:
        progress, report.unmatched, report.duplicates = _read_db_copy(
            copies, words, report,
        )
        progress, report.eased, report.capped = fit_schedule(progress, today)
    if LEGACY_HISTORY in copies:
        report.sessions = read_legacy_history(copies[LEGACY_HISTORY])

    existing = store.all_progress()
    report.kept_existing = [
        item.word_id for item in progress if item.word_id in existing
    ]
    report.progress = [
        item for item in progress if item.word_id not in existing
    ]


def _read_db_copy(
    copies: dict[str, Path], words: WordList, report: ImportReport,
) -> tuple[list[Progress], list[tuple[str, str]], list[tuple[str, str, int]]]:
    """Read the copy of words.db, rolled back first if it needs to be.

    The rollback runs on a second, temporary copy, so the kept copies stay
    byte for byte what the old app left.
    """
    sidecars = [copies[name] for name in LEGACY_DB_SIDECARS if name in copies]
    if not sidecars:
        return read_legacy_progress(copies[LEGACY_DB], words)
    with tempfile.TemporaryDirectory(prefix="seito-import-") as scratch:
        for path in (copies[LEGACY_DB], *sidecars):
            shutil.copyfile(path, Path(scratch) / path.name)
        settled = Path(scratch) / LEGACY_DB
        _settle(settled)
        report.rolled_back = True
        return read_legacy_progress(settled, words)


def _make_copy_dir(data_dir: Path, now: datetime) -> Path:
    parent = data_dir / LEGACY_DIR_NAME
    parent.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    for suffix in range(100):
        target = parent / (stamp if suffix == 0 else f"{stamp}-{suffix}")
        try:
            target.mkdir()
        except FileExistsError:
            continue
        return target
    raise LegacyImportError(f"Could not create a new folder in {parent}.")

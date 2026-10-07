import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from seito.app import main
from seito.legacy import (
    AlreadyImported,
    LegacyImportError,
    import_legacy,
    sha256_of,
)
from seito.srs import Progress
from seito.store import Mode, Store

NOW = datetime(2026, 10, 6, 20, 30, 0)

# The table exactly as the old srs_manager.py created it.
OLD_SCHEMA = """
CREATE TABLE words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    japanese TEXT NOT NULL,
    english TEXT NOT NULL,
    kana TEXT NOT NULL,
    difficulty INTEGER DEFAULT 1,
    interval INTEGER DEFAULT 0,
    repetitions INTEGER DEFAULT 0,
    ease_factor REAL DEFAULT 2.5,
    next_review_date TEXT,
    last_reviewed TEXT,
    times_seen INTEGER DEFAULT 0,
    times_correct INTEGER DEFAULT 0,
    times_wrong INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
)
"""

# Made-up rows in the old format: a range drill to 40, a perfect range
# drill to 10, and two mixed sessions.
OLD_HISTORY = """\
Date,Difficulty,Success %,Mistakes,Total words
2024/03/02 10:00,40,83,8,40
2024/03/05 08:30,10,100,0,10
2024/03/09 21:10,mixed,0,10,10
2024/03/16 18:45,mixed,25,9,12
"""

# (japanese, english, kana as the old list had it, seen, correct, due)
OLD_PROGRESS = [
    ("行く", "go", "いく", 1, 1, "2024-03-03T10:00:00"),
    ("二", "two", "にち", 1, 0, "2024-03-04T10:00:00.500000"),
    ("何", "what", "なに", 2, 1, "2024-03-04T11:30:00"),
    ("宇宙船", "spaceship", "うちゅうせん", 1, 0, "2024-03-04T12:00:00"),
]


def write_old_db(path, progress=OLD_PROGRESS):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(OLD_SCHEMA)
        for japanese, english, kana, seen, correct, due in progress:
            try:
                reviewed = (
                    datetime.fromisoformat(due) - timedelta(days=1)
                ).isoformat()
            except ValueError:
                reviewed = due
            conn.execute(
                "INSERT INTO words (japanese, english, kana, interval, "
                "repetitions, ease_factor, next_review_date, last_reviewed, "
                "times_seen, times_correct, times_wrong) "
                "VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    japanese, english, kana, correct,
                    2.6 if correct else 2.3,
                    due, reviewed,
                    seen, correct, seen - correct,
                ),
            )
        conn.execute(
            "INSERT INTO words (japanese, english, kana, next_review_date) "
            "VALUES ('見る', 'see, look at', 'みる', '2024-03-01T09:00:00')"
        )
        conn.commit()


@pytest.fixture
def old_dir(tmp_path):
    folder = tmp_path / "old app data"
    folder.mkdir()
    write_old_db(folder / "words.db")
    (folder / "user_data.csv").write_text(OLD_HISTORY, encoding="utf-8")
    return folder


def fingerprint(folder):
    return {
        path.name: (sha256_of(path), path.stat().st_mtime_ns)
        for path in sorted(folder.iterdir())
    }


def test_import_copies_progress_and_history(old_dir, store, words):
    before = fingerprint(old_dir)
    report = import_legacy(old_dir, store, words, now=NOW)
    assert fingerprint(old_dir) == before

    progress = store.all_progress()
    assert set(progress) == {1, 267, 358}
    assert progress[267].wrong == 1
    assert progress[1].due == date(2024, 3, 3)
    assert progress[1].last_reviewed == datetime(2024, 3, 2, 10, 0)
    assert progress[267].last_reviewed == datetime(2024, 3, 3, 10, 0)
    assert progress[358].seen == 2
    # The old app's 2.6 came from its +0.1 per right answer.
    assert progress[1].ease == 2.5
    assert progress[267].ease == 2.3
    assert progress[1].introduced is None
    assert all(item.is_due(NOW.date()) for item in progress.values())

    assert report.unmatched == [("宇宙船", "spaceship")]
    assert report.duplicates == [("何", "what", 358)]
    assert json.loads(store.get_meta("unmatched")) == [["宇宙船", "spaceship"]]

    sessions = store.sessions()
    assert [s.mode for s in sessions] == [
        Mode.RANGE, Mode.RANGE, Mode.SRS, Mode.SRS,
    ]
    first = sessions[0]
    assert (first.range_start, first.range_end) == (None, 40)
    assert (first.words, first.answers, first.mistakes) == (40, 48, 8)
    assert first.started is None
    assert first.finished == datetime(2024, 3, 2, 10, 0)
    assert [s.percent for s in sessions] == [83, 100, 0, 25]


def test_copies_are_kept_and_verified(old_dir, store, words, data_dir):
    report = import_legacy(old_dir, store, words, now=NOW)
    assert report.copy_dir == data_dir / "legacy" / "20261006-203000"
    for name in ("words.db", "user_data.csv"):
        assert sha256_of(report.copy_dir / name) == sha256_of(old_dir / name)
    assert store.get_meta("imported_from") == str(old_dir.resolve())
    assert store.get_meta("imported_at") == NOW.isoformat()
    hashes = json.loads(store.get_meta("source_sha256"))
    assert hashes == {
        "user_data.csv": sha256_of(old_dir / "user_data.csv"),
        "words.db": sha256_of(old_dir / "words.db"),
    }


def test_second_import_is_refused(old_dir, store, words):
    import_legacy(old_dir, store, words, now=NOW)
    progress = store.all_progress()
    sessions = store.sessions()
    with pytest.raises(AlreadyImported):
        import_legacy(old_dir, store, words, now=NOW)
    with pytest.raises(AlreadyImported):
        import_legacy(old_dir, store, words, dry_run=True, now=NOW)
    assert store.all_progress() == progress
    assert store.sessions() == sessions
    assert len(list((store.data_dir / "legacy").iterdir())) == 1


def test_dry_run_writes_nothing(old_dir, store, words, data_dir):
    before = fingerprint(old_dir)
    report = import_legacy(old_dir, store, words, dry_run=True, now=NOW)
    assert not data_dir.exists()
    assert fingerprint(old_dir) == before
    assert len(report.progress) == 3
    assert len(report.sessions) == 4
    assert report.copy_dir is None
    text = "\n".join(report.lines(NOW.date()))
    assert "Progress: 3 words (2 correct, 2 wrong answers), 3 due" in text
    assert "ease lowered to 2.5 for 2 words" in text
    assert "rolled back" not in text
    assert "Sessions: 4 (2 range, 2 srs)" in text
    assert "Dry run" in text


def test_words_studied_here_are_kept(old_dir, store, words):
    store.save_progress(Progress(word_id=1))
    report = import_legacy(old_dir, store, words, now=NOW)
    assert report.kept_existing == [1]
    assert store.get_progress(1).seen == 0


def test_bad_history_date_aborts(old_dir, store, words):
    (old_dir / "user_data.csv").write_text(
        OLD_HISTORY + "yesterday,10,100,0,9\n", encoding="utf-8",
    )
    with pytest.raises(LegacyImportError, match="line 6"):
        import_legacy(old_dir, store, words, now=NOW)
    assert store.all_progress() == {}
    assert store.sessions() == []
    assert store.get_meta("imported_from") is None


def test_bad_review_date_aborts(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    write_old_db(
        folder / "words.db",
        progress=[("行く", "go", "いく", 1, 1, "soon")],
    )
    with pytest.raises(LegacyImportError, match="Unreadable rows"):
        import_legacy(folder, store, words, now=NOW)
    assert store.all_progress() == {}


@pytest.mark.parametrize(
    "column", ["interval", "repetitions", "ease_factor", "times_seen"],
)
def test_bad_number_aborts(tmp_path, store, words, column):
    folder = tmp_path / "old"
    folder.mkdir()
    write_old_db(folder / "words.db")
    with closing(sqlite3.connect(folder / "words.db")) as conn:
        conn.execute(f"UPDATE words SET {column} = 'lots' WHERE id = 1")
        conn.commit()
    with pytest.raises(LegacyImportError, match="行く"):
        import_legacy(folder, store, words, dry_run=True, now=NOW)


@pytest.mark.parametrize("inside", [".", "sub", "sub/deeper"])
def test_data_folder_inside_the_source_is_refused(old_dir, words, inside):
    before = fingerprint(old_dir)
    target = old_dir / inside
    with closing(Store(target)) as store, pytest.raises(
        LegacyImportError, match="outside the old app's folder",
    ):
        import_legacy(old_dir, store, words, now=NOW)
    assert fingerprint(old_dir) == before


def test_history_only(tmp_path, store, words):
    folder = tmp_path / "published app"
    folder.mkdir()
    (folder / "user_data.csv").write_text(OLD_HISTORY, encoding="utf-8")
    report = import_legacy(folder, store, words, now=NOW)
    assert report.progress == []
    assert len(store.sessions()) == 4


def test_header_only_history(tmp_path, store, words):
    folder = tmp_path / "repo copy"
    folder.mkdir()
    (folder / "user_data.csv").write_text(
        OLD_HISTORY.splitlines()[0] + "\n", encoding="utf-8",
    )
    report = import_legacy(folder, store, words, dry_run=True, now=NOW)
    assert report.sessions == []


def test_other_date_formats_and_modes(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / "user_data.csv").write_text(
        "Date,Difficulty,Success %,Mistakes,Total words\n"
        "2024-11-02,20,80,5,19\n"
        "2025.01.03 08:15,difficult,50,5,10\n"
        "2024/06/30 10:00,review,90,1,10\n",
        encoding="utf-8",
    )
    report = import_legacy(folder, store, words, dry_run=True, now=NOW)
    assert [(r.finished, r.mode) for r in report.sessions] == [
        (datetime(2024, 11, 2), Mode.RANGE),
        (datetime(2025, 1, 3, 8, 15), Mode.DIFFICULT),
        (datetime(2024, 6, 30, 10, 0), Mode.SRS),
    ]


def test_unknown_mode_aborts(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / "user_data.csv").write_text(
        "Date,Difficulty,Success %,Mistakes,Total words\n"
        "2024/06/30 10:00,weird,90,1,10\n",
        encoding="utf-8",
    )
    with pytest.raises(LegacyImportError, match="line 2"):
        import_legacy(folder, store, words, now=NOW)


def test_missing_files(tmp_path, store, words):
    with pytest.raises(LegacyImportError, match="not a folder"):
        import_legacy(tmp_path / "nowhere", store, words)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(LegacyImportError, match="Neither"):
        import_legacy(empty, store, words)


def test_not_a_database(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / "words.db").write_bytes(b"\0" * 4096)
    with pytest.raises(LegacyImportError):
        import_legacy(folder, store, words, now=NOW)


def test_command_line_dry_run(old_dir, tmp_path, capsys):
    target = tmp_path / "cli-data"
    code = main(
        ["--import-from", str(old_dir), "--dry-run", "--data-dir", str(target)]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "Progress: 3 words" in out
    assert "Dry run: nothing was written." in out
    assert not target.exists()


def test_command_line_import_then_refusal(old_dir, tmp_path, capsys):
    target = tmp_path / "cli-data"
    args = ["--import-from", str(old_dir), "--data-dir", str(target)]
    assert main(args) == 0
    assert "Import finished." in capsys.readouterr().out
    assert main(args) == 1
    assert "already imported" in capsys.readouterr().err
    with closing(Store(target)) as store:
        assert len(store.sessions()) == 4


@pytest.mark.skipif(
    not os.environ.get("SEITO_LEGACY_SAMPLE"),
    reason="set SEITO_LEGACY_SAMPLE to a copy of the old data folder",
)
def test_sample_dry_run(store, words, data_dir):
    """Dry run on a copy of real old data; never point this at originals."""
    source = Path(os.environ["SEITO_LEGACY_SAMPLE"])
    before = fingerprint(source)
    report = import_legacy(source, store, words, dry_run=True)
    assert fingerprint(source) == before
    assert not data_dir.exists()
    assert report.unmatched == []
    for item in report.progress:
        assert item.correct + item.wrong == item.seen
    history = source / "user_data.csv"
    if history.exists():
        with open(history, encoding="utf-8-sig", newline="") as handle:
            assert len(report.sessions) == len(list(csv.DictReader(handle)))


def test_report_handles_an_empty_session(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / "user_data.csv").write_text(
        "Date,Difficulty,Success %,Mistakes,Total words\n"
        "2024/06/30 11:00,10,0,0,0\n",
        encoding="utf-8",
    )
    report = import_legacy(folder, store, words, dry_run=True, now=NOW)
    assert report.sessions[0].percent is None
    assert any(line.endswith("   -") for line in report.lines(NOW.date()))


def test_long_old_schedules_are_capped(tmp_path, store, words):
    folder = tmp_path / "old"
    folder.mkdir()
    write_old_db(folder / "words.db")
    with closing(sqlite3.connect(folder / "words.db")) as conn:
        conn.execute(
            "UPDATE words SET interval = 3429, ease_factor = 3.3, "
            "next_review_date = '2035-06-01T10:00:00' WHERE japanese = '行く'"
        )
        conn.commit()
    report = import_legacy(folder, store, words, now=NOW)
    going = store.get_progress(1)
    assert (going.interval, going.ease) == (365, 2.5)
    assert going.due == date(2027, 10, 6)
    assert (report.eased, report.capped) == (2, 1)
    assert any(
        "review gap capped at 365 days for 1 word" in line
        for line in report.lines(NOW.date())
    )


# What starts a journal that SQLite will roll back.
JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")
# Changes every count, then waits to be killed halfway through the write.
CRASHING_WRITER = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
conn.execute("UPDATE words SET times_correct = times_correct + 100")
conn.execute("UPDATE words SET times_seen = 0 WHERE japanese = '行く'")
print("written", flush=True)
time.sleep(60)
"""


def test_write_the_old_app_left_unfinished_is_rolled_back(
    old_dir, store, words,
):
    # Enough rows that the write spills past SQLite's page cache into the
    # file itself, as a long write in the old app would.
    with closing(sqlite3.connect(old_dir / "words.db")) as conn:
        conn.executemany(
            "INSERT INTO words (japanese, english, kana) VALUES (?, ?, ?)",
            [(f"語{n}", f"filler {n}", "ご") for n in range(3000)],
        )
        conn.commit()
    writer = subprocess.Popen(
        [sys.executable, "-c", CRASHING_WRITER, str(old_dir / "words.db")],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert writer.stdout.readline().strip() == "written"
    finally:
        writer.kill()
        writer.wait()
        writer.stdout.close()
    assert (old_dir / "words.db-journal").read_bytes()[:8] == JOURNAL_MAGIC
    before = fingerprint(old_dir)

    report = import_legacy(old_dir, store, words, now=NOW)
    assert fingerprint(old_dir) == before
    progress = store.all_progress()
    assert set(progress) == {1, 267, 358}
    assert progress[1].correct == 1
    assert report.rolled_back
    assert "words.db-journal" in report.hashes
    # The kept copies are what the old app left, journal included.
    for name in ("words.db", "words.db-journal"):
        assert sha256_of(report.copy_dir / name) == sha256_of(old_dir / name)


def test_history_that_is_not_utf8_aborts(old_dir, store, words):
    with open(old_dir / "user_data.csv", "ab") as handle:
        handle.write("2024/03/20 10:00,10,90,1,10 café\n".encode("cp1252"))
    with pytest.raises(LegacyImportError, match="not UTF-8"):
        import_legacy(old_dir, store, words, now=NOW)
    assert store.all_progress() == {}
    assert store.get_meta("imported_from") is None


def test_history_that_is_not_csv_aborts(old_dir, store, words):
    with open(old_dir / "user_data.csv", "a", encoding="utf-8") as handle:
        handle.write('2024/03/20 10:00,"10,90,1,10\n' + "x" * 200_000)
    with pytest.raises(LegacyImportError, match="can't be read as CSV"):
        import_legacy(old_dir, store, words, now=NOW)
    assert store.all_progress() == {}
    assert store.get_meta("imported_from") is None


def test_report_survives_a_console_without_kana(
    old_dir, tmp_path, monkeypatch,
):
    # A redirected stdout on Windows before Python 3.15.
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252", newline="")
    monkeypatch.setattr(sys, "stdout", console)
    target = tmp_path / "cli-data"
    code = main(["--import-from", str(old_dir), "--data-dir", str(target)])
    console.flush()
    assert code == 0
    out = raw.getvalue().decode("cp1252")
    assert "Import finished." in out
    assert "\\u5b87" in out  # 宇 of the unmatched 宇宙船

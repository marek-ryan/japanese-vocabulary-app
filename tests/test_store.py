import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from seito.paths import DB_NAME, platform_data_dir, resolve_data_dir
from seito.srs import Progress
from seito.store import Mode, SessionRecord, Store, StoreError

FINISHED = datetime(2026, 10, 6, 20, 15, 0)


def test_reads_never_create_anything(store, data_dir):
    assert store.all_progress() == {}
    assert store.get_progress(1) is None
    assert store.sessions() == []
    assert store.get_meta("imported_from") is None
    assert store.load_settings() == {}
    assert not store.exists
    assert not data_dir.exists()


def test_first_write_creates_folder_and_schema(store, data_dir):
    store.save_progress(Progress(word_id=1))
    assert (data_dir / DB_NAME).is_file()
    assert store.get_meta("schema_version") == "1"
    with closing(sqlite3.connect(data_dir / DB_NAME)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"progress", "sessions", "meta"} <= tables


def test_progress_round_trip_survives_restart(data_dir):
    saved = Progress(
        word_id=42,
        interval=6,
        reps=2,
        ease=2.3,
        due=date(2026, 10, 12),
        last_reviewed=datetime(2026, 10, 6, 21, 4, 5),
        seen=3,
        correct=2,
        wrong=1,
    )
    first = Store(data_dir)
    first.save_progress(saved)
    first.close()

    second = Store(data_dir)
    assert second.get_progress(42) == saved
    assert second.all_progress() == {42: saved}
    second.close()


def test_saving_again_replaces_the_row(store):
    store.save_progress(Progress(word_id=7, seen=1))
    store.save_progress(Progress(word_id=7, seen=2))
    assert store.get_progress(7).seen == 2
    assert len(store.all_progress()) == 1


def test_sessions_come_back_oldest_first(store):
    later = SessionRecord(
        finished=FINISHED,
        started=datetime(2026, 10, 6, 20, 0, 0),
        mode=Mode.SRS,
        words=20,
        answers=26,
        mistakes=6,
    )
    earlier = SessionRecord(
        finished=datetime(2026, 10, 5, 8, 0, 0),
        mode=Mode.RANGE,
        range_start=1,
        range_end=10,
        words=10,
        answers=12,
        mistakes=2,
    )
    saved = store.add_session(later)
    assert saved.id is not None
    store.add_session(earlier)
    rows = store.sessions()
    assert [row.mode for row in rows] == [Mode.RANGE, Mode.SRS]
    assert rows[1].started == later.started
    assert rows[1].finished == FINISHED
    assert rows[0].range_start == 1 and rows[0].range_end == 10


@pytest.mark.parametrize(
    ("answers", "mistakes", "percent"),
    [(48, 8, 83), (11, 1, 90), (10, 0, 100), (10, 10, 0), (100, 71, 29)],
)
def test_percent_rounds_down(answers, mistakes, percent):
    record = SessionRecord(
        finished=FINISHED,
        mode=Mode.RANGE,
        words=answers - mistakes,
        answers=answers,
        mistakes=mistakes,
    )
    assert record.percent == percent


def test_session_without_answers_has_no_percent():
    record = SessionRecord(
        finished=FINISHED, mode=Mode.SRS, words=0, answers=0, mistakes=0,
    )
    assert record.accuracy is None
    assert record.percent is None


def test_mode_labels():
    def label(**fields) -> str:
        return SessionRecord(
            finished=FINISHED, words=1, answers=1, mistakes=0, **fields,
        ).mode_label

    assert label(mode=Mode.SRS) == "SRS"
    assert label(mode=Mode.DIFFICULT) == "Difficult"
    assert label(mode=Mode.RANGE, range_start=1, range_end=10) == "Range 1-10"
    assert label(mode=Mode.RANGE, range_end=50) == "Range to 50"


def test_settings_round_trip(store):
    store.save_settings({"mode": "range", "length": 15})
    assert store.load_settings() == {"length": 15, "mode": "range"}


def test_broken_settings_fall_back_to_empty(store):
    store.set_meta("settings", "{not json")
    assert store.load_settings() == {}
    store.set_meta("settings", "[1, 2]")
    assert store.load_settings() == {}


def test_transaction_rolls_back_on_error(store):
    store.save_progress(Progress(word_id=1))
    with pytest.raises(RuntimeError), store.transaction():
        store.save_progress(Progress(word_id=2))
        with store.transaction():
            store.save_progress(Progress(word_id=3))
        raise RuntimeError("boom")
    assert set(store.all_progress()) == {1}


def test_transaction_commits(store):
    with store.transaction():
        store.save_progress(Progress(word_id=1))
        store.save_progress(Progress(word_id=2))
    assert set(store.all_progress()) == {1, 2}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_db(data_dir: Path, script: str) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / DB_NAME
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)
    return path


def test_newer_schema_is_refused_and_left_alone(data_dir):
    path = make_db(
        data_dir,
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '2');"
        "CREATE TABLE reviews (id INTEGER PRIMARY KEY);",
    )
    before = digest(path)
    store = Store(data_dir)
    with pytest.raises(StoreError, match="newer version"):
        store.all_progress()
    with pytest.raises(StoreError, match="newer version"):
        store.save_progress(Progress(word_id=1))
    store.close()
    assert digest(path) == before


def test_other_sqlite_file_is_refused_and_left_alone(data_dir):
    path = make_db(data_dir, "CREATE TABLE notes (body TEXT);")
    before = digest(path)
    store = Store(data_dir)
    with pytest.raises(StoreError, match="not a Seito database"):
        store.sessions()
    with pytest.raises(StoreError, match="not a Seito database"):
        store.save_settings({})
    store.close()
    assert digest(path) == before


def test_unreadable_schema_version_is_reported(data_dir):
    path = make_db(
        data_dir,
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', 'one');",
    )
    before = digest(path)
    with pytest.raises(StoreError, match="damaged"):
        Store(data_dir).load_settings()
    assert digest(path) == before


def test_reading_leaves_the_file_alone(data_dir):
    store = Store(data_dir)
    store.save_progress(Progress(word_id=3, seen=1))
    store.close()
    before = digest(data_dir / DB_NAME)
    again = Store(data_dir)
    assert again.get_progress(3).seen == 1
    assert again.sessions() == []
    again.close()
    assert digest(data_dir / DB_NAME) == before


def test_empty_file_gets_the_schema(data_dir):
    data_dir.mkdir()
    (data_dir / DB_NAME).write_bytes(b"")
    store = Store(data_dir)
    store.save_progress(Progress(word_id=1))
    assert store.get_meta("schema_version") == "1"
    store.close()


def test_damaged_file_is_reported(data_dir):
    data_dir.mkdir()
    (data_dir / DB_NAME).write_bytes(b"this is not a database" * 100)
    with pytest.raises(StoreError):
        Store(data_dir).sessions()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("due", "31/01/2026"),
        ("last_reviewed", "yesterday"),
        ("interval", "six"),
        ("introduced", "soon"),
    ],
)
def test_bad_progress_values_are_reported(store, column, value):
    store.save_progress(Progress(word_id=5))
    store._write(f"UPDATE progress SET {column} = ?", (value,))
    with pytest.raises(StoreError, match="progress of word 5"):
        store.all_progress()
    with pytest.raises(StoreError, match="damaged"):
        store.get_progress(5)


@pytest.mark.parametrize(
    ("column", "value"),
    [("finished", "last week"), ("words", "many"), ("started", "2026-13-01")],
)
def test_bad_session_values_are_reported(store, column, value):
    store.add_session(
        SessionRecord(
            finished=FINISHED, mode=Mode.SRS, words=1, answers=1, mistakes=0,
        )
    )
    store._write(f"UPDATE sessions SET {column} = ?", (value,))
    with pytest.raises(StoreError, match="damaged"):
        store.sessions()


def test_unusable_folder_is_reported(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    store = Store(blocker / "data")
    assert store.sessions() == []
    with pytest.raises(StoreError, match="Can't create") as caught:
        store.save_settings({})
    # The path once, and the reason without the errno noise.
    message = str(caught.value)
    assert message.count(str(blocker)) == 1
    assert "Errno" not in message


def seeded_db(data_dir: Path) -> Path:
    store = Store(data_dir)
    with store.transaction():
        for word_id in range(1, 41):
            store.save_progress(Progress(word_id=word_id, seen=1, correct=1))
        store.add_session(
            SessionRecord(
                finished=FINISHED, mode=Mode.SRS,
                words=40, answers=40, mistakes=0,
            )
        )
    store.close()
    return data_dir / DB_NAME


# Changes everything, then waits to be killed halfway through the write.
CRASHING_WRITER = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size = 1")
conn.execute("BEGIN IMMEDIATE")
conn.execute("UPDATE progress SET correct = correct + 100")
conn.execute("DELETE FROM sessions")
print("written", flush=True)
time.sleep(60)
"""


def test_write_cut_off_by_a_crash_is_rolled_back(data_dir):
    path = seeded_db(data_dir)
    writer = subprocess.Popen(
        [sys.executable, "-c", CRASHING_WRITER, str(path)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert writer.stdout.readline().strip() == "written"
    finally:
        writer.kill()
        writer.wait()
        writer.stdout.close()
    journal = path.with_name(f"{DB_NAME}-journal")
    # The magic number makes it a journal SQLite has to roll back.
    assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")

    store = Store(data_dir)
    progress = store.all_progress()
    assert len(progress) == 40
    assert {item.correct for item in progress.values()} == {1}
    assert len(store.sessions()) == 1
    store.save_settings({"mode": "srs"})
    store.close()
    assert not journal.exists()


def test_damaged_history_is_refused_before_any_write(data_dir):
    path = seeded_db(data_dir)
    with closing(sqlite3.connect(path)) as conn:
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        (root,) = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'sessions'"
        ).fetchone()
    data = bytearray(path.read_bytes())
    # Scribble over the cell pointers of the history table's page. A
    # session never reads that table until it saves its row at the end.
    start = (root - 1) * page_size + 8
    data[start:start + 32] = b"\xff" * 32
    path.write_bytes(bytes(data))
    before = digest(path)

    store = Store(data_dir)
    with pytest.raises(StoreError, match="damaged|malformed"):
        store.load_settings()
    with pytest.raises(StoreError, match="damaged|malformed"):
        store.save_progress(Progress(word_id=1, seen=2))
    store.close()
    assert digest(path) == before


def test_file_without_the_introduced_column_is_upgraded(data_dir):
    make_db(
        data_dir,
        "CREATE TABLE progress (word_id INTEGER PRIMARY KEY, "
        "interval INTEGER NOT NULL DEFAULT 0, reps INTEGER NOT NULL "
        "DEFAULT 0, ease REAL NOT NULL DEFAULT 2.5, due TEXT, "
        "last_reviewed TEXT, seen INTEGER NOT NULL DEFAULT 0, correct "
        "INTEGER NOT NULL DEFAULT 0, wrong INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY, started TEXT, "
        "finished TEXT NOT NULL, mode TEXT NOT NULL, range_start INTEGER, "
        "range_end INTEGER, words INTEGER NOT NULL, answers INTEGER NOT "
        "NULL, mistakes INTEGER NOT NULL);"
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        "INSERT INTO meta VALUES ('schema_version', '1');"
        "INSERT INTO progress VALUES "
        "(4, 1, 1, 2.5, '2026-10-07', '2026-10-06T09:00:00', 1, 1, 0);",
    )
    store = Store(data_dir)
    old = store.get_progress(4)
    assert (old.seen, old.due, old.introduced) == (1, date(2026, 10, 7), None)
    store.save_progress(
        Progress(word_id=5, seen=1, introduced=date(2026, 10, 6)),
    )
    assert store.get_progress(5).introduced == date(2026, 10, 6)
    store.close()


def test_data_dir_override_order(tmp_path, monkeypatch):
    monkeypatch.setenv("SEITO_DATA_DIR", str(tmp_path / "from-env"))
    assert resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"
    assert resolve_data_dir() == tmp_path / "from-env"
    monkeypatch.delenv("SEITO_DATA_DIR")
    assert resolve_data_dir() == platform_data_dir()


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_data_dir_is_refused(blank):
    with pytest.raises(ValueError, match="empty"):
        resolve_data_dir(blank)


def test_platform_data_dir(tmp_path, monkeypatch):
    # Path.home() reads HOME on POSIX and USERPROFILE on Windows.
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert platform_data_dir() == tmp_path / "xdg" / "seito"
    monkeypatch.setenv("XDG_DATA_HOME", "relative/ignored")
    assert platform_data_dir() == home / ".local" / "share" / "seito"
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert platform_data_dir() == tmp_path / "local" / "seito"

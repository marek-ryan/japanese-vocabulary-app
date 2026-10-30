import hashlib
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from seito.paths import DB_NAME, platform_data_dir, resolve_data_dir
from seito.srs import Progress
from seito.store import (
    BACKUP_NAME,
    SCHEMA_VERSION,
    Mode,
    SessionRecord,
    Store,
    StoreError,
    read_only_uri,
)

FINISHED = datetime(2026, 10, 6, 20, 15, 0)


def test_reads_never_create_anything(store, data_dir):
    assert store.all_progress() == {}
    assert store.get_progress(1) is None
    assert store.sessions() == []
    assert store.get_meta("imported_from") is None
    assert store.load_settings() == {}
    assert not data_dir.exists()


def test_first_write_creates_folder_and_schema(store, data_dir):
    store.save_progress(Progress(word_id=1))
    assert (data_dir / DB_NAME).is_file()
    assert store.get_meta("schema_version") == str(SCHEMA_VERSION)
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


def test_full_disk_is_reported_and_nothing_lands(store):
    store.save_progress(Progress(word_id=1))
    conn = store._writer()
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute(f"PRAGMA max_page_count = {pages + 1}")
    record = SessionRecord(
        finished=FINISHED, mode=Mode.SRS, words=1, answers=1, mistakes=0,
    )
    # SQLite rolls back by itself here, and a second ROLLBACK would fail.
    with pytest.raises(StoreError, match="full"), store.transaction():
        for _ in range(3000):
            store.add_session(record)
    assert store.sessions() == []
    store.close()
    store.save_progress(Progress(word_id=2))
    assert set(store.all_progress()) == {1, 2}


def test_failed_commit_leaves_no_transaction_open(store, data_dir):
    store.save_progress(Progress(word_id=1))
    store._writer().execute("PRAGMA busy_timeout = 100")
    path = data_dir / DB_NAME
    with closing(sqlite3.connect(path, isolation_level=None)) as reader:
        # A read in progress elsewhere keeps the COMMIT from going through.
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM progress").fetchone()
        with pytest.raises(StoreError, match="locked"), store.transaction():
            store.save_progress(Progress(word_id=2))
        reader.execute("COMMIT")
    store.save_progress(Progress(word_id=3))
    store.close()
    with Store(data_dir) as again:
        assert set(again.all_progress()) == {1, 3}


def test_two_windows_creating_one_file(data_dir, monkeypatch):
    first, second = Store(data_dir), Store(data_dir)
    # The second looked before the first had made the file.
    monkeypatch.setattr(second, "_schema_version", lambda: None)
    first.save_progress(Progress(word_id=1))
    second.save_progress(Progress(word_id=2))
    first.close()
    second.close()
    with Store(data_dir) as store:
        assert set(store.all_progress()) == {1, 2}
        assert store.get_meta("schema_version") == str(SCHEMA_VERSION)


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        (
            PurePosixPath("/home/a b/50%#1/seito.db"),
            "file:///home/a%20b/50%25%231/seito.db?mode=ro",
        ),
        (
            PureWindowsPath(r"C:\Users\a b\seito.db"),
            "file:///C:/Users/a%20b/seito.db?mode=ro",
        ),
        (
            PureWindowsPath(r"\\nas\home\seito\seito.db"),
            "file:////nas/home/seito/seito.db?mode=ro",
        ),
    ],
)
def test_read_only_uri(path, uri):
    assert read_only_uri(path) == uri


def test_folder_name_with_uri_characters(tmp_path):
    folder = tmp_path / "a b#1%"
    with Store(folder) as store:
        store.save_progress(Progress(word_id=1, seen=1))
    # Opening an existing file checks it through a read-only URI.
    with Store(folder) as store:
        assert store.get_progress(1).seen == 1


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
        "INSERT INTO meta VALUES ('schema_version', '3');"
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
    assert store.get_meta("schema_version") == str(SCHEMA_VERSION)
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
    # The folder once, and the reason without the errno noise. Windows also
    # names the file in the way, which is useful, so only the folder is counted.
    message = str(caught.value)
    assert message.count(str(blocker / "data")) == 1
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


def test_data_dir_override_order(tmp_path, monkeypatch):
    monkeypatch.setenv("SEITO_DATA_DIR", str(tmp_path / "from-env"))
    assert resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"
    assert resolve_data_dir() == tmp_path / "from-env"
    monkeypatch.delenv("SEITO_DATA_DIR")
    assert resolve_data_dir() == platform_data_dir()


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_data_dir_is_refused(blank, monkeypatch):
    with pytest.raises(ValueError, match="empty"):
        resolve_data_dir(blank)
    # Set but blank is a mistake too, not a request for the default.
    monkeypatch.setenv("SEITO_DATA_DIR", blank)
    with pytest.raises(ValueError, match="SEITO_DATA_DIR"):
        resolve_data_dir()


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


# The schema of Seito 2.0 to 2.x before late answers, as it shipped.
V1_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS progress (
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
CREATE TABLE IF NOT EXISTS sessions (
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
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO meta (key, value)
    VALUES ('schema_version', '1');
COMMIT;
"""
V1_ROWS = """
INSERT INTO progress VALUES
    (7, 6, 2, 2.3, '2026-10-09', '2026-10-03T20:01:02', 3, 2, 1, '2026-09-26');
INSERT INTO sessions VALUES
    (1, '2026-10-03T20:00:00', '2026-10-03T20:10:00', 'srs', NULL, NULL,
     20, 24, 4);
INSERT INTO meta VALUES ('settings', '{"mode": "range"}');
"""


def make_v1_db(data_dir: Path, extra: str = "") -> Path:
    return make_db(data_dir, V1_SCHEMA + V1_ROWS + extra)


def columns(path: Path, table: str) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def stored_version(path: Path) -> str:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()[0]


def test_new_file_is_schema_2_with_late_columns(store, data_dir):
    store.save_progress(Progress(word_id=1))
    path = data_dir / DB_NAME
    assert stored_version(path) == "2"
    assert columns(path, "progress")[-1] == "late"
    assert columns(path, "sessions")[-1] == "late"
    # Nothing to back up on a new file.
    assert not (data_dir / BACKUP_NAME).exists()


def test_late_round_trips(data_dir):
    saved = Progress(word_id=5, seen=6, correct=2, wrong=1, late=3)
    record = SessionRecord(
        finished=FINISHED, mode=Mode.SRS, words=8, answers=12, mistakes=2,
        late=2,
    )
    with Store(data_dir) as first:
        first.save_progress(saved)
        record = first.add_session(record)
    with Store(data_dir) as again:
        assert again.get_progress(5) == saved
        assert again.sessions() == [record]


def test_v1_file_is_upgraded_in_place(data_dir):
    path = make_v1_db(data_dir)
    v1_bytes = path.read_bytes()
    with Store(data_dir) as store:
        progress = store.get_progress(7)
        sessions = store.sessions()
        assert store.load_settings() == {"mode": "range"}
    assert progress == Progress(
        word_id=7, interval=6, reps=2, ease=2.3, due=date(2026, 10, 9),
        last_reviewed=datetime(2026, 10, 3, 20, 1, 2), seen=3, correct=2,
        wrong=1, introduced=date(2026, 9, 26), late=0,
    )
    assert [(r.id, r.answers, r.mistakes, r.late) for r in sessions] == [
        (1, 24, 4, 0),
    ]
    assert stored_version(path) == "2"
    assert "late" in columns(path, "progress")
    assert "late" in columns(path, "sessions")
    assert (data_dir / BACKUP_NAME).read_bytes() == v1_bytes
    assert not (data_dir / f"{BACKUP_NAME}.tmp").exists()


def test_upgrade_adds_only_missing_columns(data_dir):
    # As if an upgrade had been cut short after its first column.
    path = make_v1_db(
        data_dir,
        "ALTER TABLE progress ADD COLUMN late INTEGER NOT NULL DEFAULT 0;"
        "UPDATE progress SET late = 1;",
    )
    with Store(data_dir) as store:
        assert store.get_progress(7).late == 1
        assert store.sessions()[0].late == 0
    assert columns(path, "progress").count("late") == 1
    assert stored_version(path) == "2"


def test_second_opener_skips_a_finished_upgrade(data_dir, monkeypatch):
    path = make_v1_db(data_dir)
    first, second = Store(data_dir), Store(data_dir)
    # The second checked the file before the first upgraded it.
    monkeypatch.setattr(second, "_schema_version", lambda: 1)
    assert first.get_progress(7).late == 0
    first.close()
    (data_dir / BACKUP_NAME).unlink()
    before = digest(path)
    assert second.get_progress(7).late == 0
    second.close()
    assert digest(path) == before
    assert not (data_dir / BACKUP_NAME).exists()


def test_upgrade_refuses_a_newer_version_found_inside_the_transaction(
    data_dir, monkeypatch,
):
    path = make_v1_db(
        data_dir,
        "UPDATE meta SET value = '3' WHERE key = 'schema_version';",
    )
    before = digest(path)
    store = Store(data_dir)
    # A newer Seito upgraded the file after this one checked it.
    monkeypatch.setattr(store, "_schema_version", lambda: 1)
    with pytest.raises(StoreError, match="newer version"):
        store.all_progress()
    store.close()
    assert digest(path) == before
    assert not (data_dir / BACKUP_NAME).exists()


def test_failed_upgrade_leaves_the_v1_file(data_dir, monkeypatch):
    path = make_v1_db(data_dir)
    before = digest(path)

    def full_disk(source, target):
        Path(target).write_bytes(b"half a copy")
        raise OSError(28, "No space left on device", str(target))

    monkeypatch.setattr("seito.store.shutil.copyfile", full_disk)
    store = Store(data_dir)
    with pytest.raises(StoreError, match="Can't upgrade .*No space left"):
        store.all_progress()
    store.close()
    assert digest(path) == before
    assert stored_version(path) == "1"
    assert list(data_dir.iterdir()) == [path]

    monkeypatch.undo()
    with Store(data_dir) as store:
        assert store.get_progress(7).late == 0
    assert stored_version(path) == "2"


def test_upgrade_that_waits_too_long_leaves_the_other_windows_copy(
    data_dir, monkeypatch,
):
    path = make_v1_db(data_dir)
    partial = data_dir / f"{BACKUP_NAME}.tmp"
    connect = sqlite3.connect
    monkeypatch.setattr(
        "seito.store.sqlite3.connect",
        lambda *args, **kwargs: connect(*args, **kwargs, timeout=0),
    )
    with closing(connect(path, isolation_level=None)) as other:
        # Another window holds the write lock and is copying its backup.
        other.execute("BEGIN IMMEDIATE")
        partial.write_bytes(b"half a copy")
        store = Store(data_dir)
        with pytest.raises(StoreError, match="Can't upgrade .*locked"):
            store.all_progress()
        store.close()
        assert partial.read_bytes() == b"half a copy"
    assert stored_version(path) == "1"


def test_upgrade_replaces_an_old_backup(data_dir):
    path = make_v1_db(data_dir)
    v1_bytes = path.read_bytes()
    (data_dir / BACKUP_NAME).write_bytes(b"an older backup")
    with Store(data_dir) as store:
        store.sessions()
    assert (data_dir / BACKUP_NAME).read_bytes() == v1_bytes


def test_correct_answers_leave_out_late():
    record = SessionRecord(
        finished=FINISHED, mode=Mode.SRS, words=8, answers=10, mistakes=2,
        late=3,
    )
    assert record.correct_answers == 5
    assert record.accuracy == 50
    assert record.percent == 50

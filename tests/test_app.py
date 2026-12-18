import os
import random
import signal
import socket
import subprocess
import sys
import types
import wave
from array import array
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import to_hex
from matplotlib.figure import Figure
from matplotlib.text import Text

from seito import APP_ID, app
from seito.app import (
    AppContext,
    UiUnavailable,
    app_id_for,
    choose_ui,
    main,
    seed_demo,
)
from seito.chart import build_progress_figure
from seito.paths import DB_NAME, SOUNDS_DIR, platform_data_dir
from seito.session import (
    InvalidRange,
    Settings,
    Show,
    TimerLevel,
    word_row_matches,
)
from seito.sounds import LATE_FILE, Sounds
from seito.store import Mode, SessionRecord, Store, StoreError

REPO = Path(__file__).resolve().parents[1]


def run_python(code: str, cwd: Path | str = REPO, **env: str):
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(REPO), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture
def fake_ui(monkeypatch):
    """Replace both UI modules with one whose run() calls a test hook."""
    calls = []
    module = types.ModuleType("fake_ui")

    def run(ctx):
        calls.append(ctx)
        return module.hook(ctx) if hasattr(module, "hook") else 0

    module.run = run
    monkeypatch.setitem(sys.modules, "seito.ui_gtk", module)
    monkeypatch.setitem(sys.modules, "seito.ui_qt", module)
    monkeypatch.setattr(app, "qt_available", lambda: True)
    monkeypatch.setattr(app, "gtk_available", lambda: True)
    monkeypatch.setattr(app, "display_available", lambda ui_name: True)
    module.calls = calls
    return module


# ----------------------------------------------------------------------
# Picking a toolkit
# ----------------------------------------------------------------------


def test_linux_prefers_gtk(monkeypatch):
    monkeypatch.setattr(app, "gtk_available", lambda: True)
    monkeypatch.setattr(app, "qt_available", lambda: True)
    assert choose_ui(None, "linux") == "gtk"
    assert choose_ui("qt", "linux") == "qt"


def test_linux_falls_back_to_qt(monkeypatch):
    monkeypatch.setattr(app, "gtk_available", lambda: False)
    monkeypatch.setattr(app, "qt_available", lambda: True)
    assert choose_ui(None, "linux") == "qt"
    with pytest.raises(UiUnavailable, match="--ui qt"):
        choose_ui("gtk", "linux")


def test_windows_uses_qt(monkeypatch):
    monkeypatch.setattr(app, "gtk_available", lambda: True)
    monkeypatch.setattr(app, "qt_available", lambda: True)
    assert choose_ui(None, "win32") == "qt"
    monkeypatch.setattr(app, "qt_available", lambda: False)
    with pytest.raises(UiUnavailable, match="PySide6"):
        choose_ui(None, "win32")


def test_nothing_available(monkeypatch):
    monkeypatch.setattr(app, "gtk_available", lambda: False)
    monkeypatch.setattr(app, "qt_available", lambda: False)
    with pytest.raises(UiUnavailable, match="Neither"):
        choose_ui(None, "linux")


@pytest.mark.parametrize("error", [ImportError, ValueError])
def test_gtk_check_catches_missing_typelibs(monkeypatch, error):
    fake_gi = types.ModuleType("gi")

    def require_version(namespace, version):
        raise error(f"Namespace {namespace} not available")

    fake_gi.require_version = require_version
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    assert app.gtk_available() is False


@pytest.mark.parametrize(
    ("gtk", "adw", "usable"),
    [
        ((4, 14), (1, 5), True),
        # Ubuntu 22.04: no Adw.Dialog yet.
        ((4, 6), (1, 1), False),
        ((4, 12), (1, 4), False),
    ],
)
def test_gtk_check_needs_new_enough_versions(monkeypatch, gtk, adw, usable):
    def library(version):
        major, minor = version
        return types.SimpleNamespace(
            get_major_version=lambda: major, get_minor_version=lambda: minor,
        )

    fake_gi = types.ModuleType("gi")
    fake_gi.require_version = lambda namespace, version: None
    repository = types.ModuleType("gi.repository")
    repository.Gtk = library(gtk)
    repository.Adw = library(adw)
    fake_gi.repository = repository
    monkeypatch.setitem(sys.modules, "gi", fake_gi)
    monkeypatch.setitem(sys.modules, "gi.repository", repository)
    assert app.gtk_available() is usable


def test_missing_pyside_is_reported(monkeypatch):
    monkeypatch.setitem(sys.modules, "PySide6", None)
    assert app.qt_available() is False


def test_qt_needs_a_display_on_linux(monkeypatch):
    for name in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    assert not app.display_available("qt", "linux")
    assert app.display_available("qt", "win32")
    for platform in ("offscreen", "minimal", "xcb;offscreen"):
        monkeypatch.setenv("QT_QPA_PLATFORM", platform)
        assert app.display_available("qt", "linux")


@pytest.mark.skipif(sys.platform != "linux", reason="X11 and Wayland")
@pytest.mark.parametrize(
    "environment",
    [
        {"QT_QPA_PLATFORM": "wayland;xcb"},
        {"QT_QPA_PLATFORM": "xcb"},
        # A terminal reattached after the desktop session has ended.
        {"DISPLAY": ":987"},
        {"QT_QPA_PLATFORM": "xcb", "DISPLAY": ":987"},
        {"WAYLAND_DISPLAY": "wayland-987"},
    ],
)
def test_qt_display_that_cant_be_reached(monkeypatch, environment):
    for name in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    assert not app.display_available("qt", "linux")


@pytest.mark.skipif(sys.platform != "linux", reason="Unix sockets")
def test_qt_finds_a_wayland_compositor(monkeypatch, tmp_path):
    for name in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    runtime = tmp_path / "run"
    runtime.mkdir()
    path = runtime / "wayland-1"
    # sun_path holds 107 bytes.
    if len(os.fsencode(path)) > 107:
        pytest.skip("the temporary folder is too deep for a socket")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as compositor:
        compositor.bind(str(path))
        compositor.listen()
        assert app.display_available("qt", "linux")
        monkeypatch.setenv("QT_QPA_PLATFORM", "wayland;xcb")
        assert app.display_available("qt", "linux")
        # Asked for X only, which isn't there.
        monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
        assert not app.display_available("qt", "linux")


@pytest.mark.skipif(sys.platform != "linux", reason="X11 and Wayland")
def test_gtk_without_a_display_is_noticed():
    result = run_python(
        "from seito import app\n"
        "print(app.gtk_available() and app.display_available('gtk'))",
        DISPLAY="", WAYLAND_DISPLAY="",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
    assert not result.stderr


def test_no_display_is_reported_before_anything_starts(
    fake_ui, monkeypatch, capsys, tmp_path,
):
    monkeypatch.setattr(app, "display_available", lambda ui_name: False)
    target = tmp_path / "progress"
    assert main(["--ui", "qt", "--data-dir", str(target)]) == 1
    assert capsys.readouterr().err.strip() == app.NO_DISPLAY
    assert not fake_ui.calls
    assert not target.exists()


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--dry-run"],
        ["--demo", "--data-dir", "x"],
        ["--demo", "--import-from", "x"],
        ["--ui", "tk"],
        ["--data-dir", ""],
        ["--data-dir", " "],
        ["--import-from", ""],
    ],
)
def test_bad_flag_combinations(argv, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(argv)
    assert exit_info.value.code == 2


@pytest.mark.parametrize("blank", ["", " "])
def test_blank_data_dir_variable_is_refused(
    fake_ui, monkeypatch, capsys, blank,
):
    monkeypatch.setenv("SEITO_DATA_DIR", blank)
    with pytest.raises(SystemExit) as exit_info:
        main(["--ui", "qt"])
    assert exit_info.value.code == 2
    assert "SEITO_DATA_DIR is set but empty" in capsys.readouterr().err
    assert not fake_ui.calls
    assert not platform_data_dir().exists()


def test_requested_toolkit_missing(monkeypatch, capsys):
    monkeypatch.setattr(app, "qt_available", lambda: False)
    assert main(["--ui", "qt"]) == 1
    assert "PySide6" in capsys.readouterr().err


def test_ui_gets_a_working_context(fake_ui, tmp_path):
    target = tmp_path / "progress"

    def hook(ctx: AppContext) -> int:
        assert ctx.store.data_dir == target
        assert not ctx.demo
        assert ctx.title == "Seito"
        assert ctx.app_id == app_id_for(target)
        assert ctx.argv and "--data-dir" not in ctx.argv
        assert ctx.settings == Settings()
        assert ctx.overview().due == 0
        session = ctx.start_session(
            Settings(mode=Mode.RANGE, range_start=1, range_end=5),
        )
        result = ctx.submit_answer(session, session.current.kana)
        assert result.correct
        assert ctx.submit_answer(session, " ") is None
        assert isinstance(ctx.build_chart(dark=True), Figure)
        return 3

    fake_ui.hook = hook
    assert main(["--ui", "qt", "--data-dir", str(target)]) == 3

    with Store(target) as store:
        rows = store.sessions()
        assert len(rows) == 1
        assert rows[0].answers == 1
        assert Settings.from_dict(store.load_settings()).range_end == 5


def test_a_bad_range_can_keep_the_saved_one(ctx):
    with pytest.raises(InvalidRange):
        ctx.form_settings(Mode.RANGE, 20, [1], "abc", "10")
    settings = ctx.form_settings(Mode.RANGE, 7, [2], "abc", "10", strict=False)
    assert settings == Settings(
        mode=Mode.RANGE, length=7, categories=frozenset({2}),
    )
    settings = ctx.form_settings(Mode.RANGE, 7, [2], "3", "9", strict=False)
    assert (settings.range_start, settings.range_end) == (3, 9)


def test_form_settings_keeps_or_sets_the_timer(ctx):
    ctx.settings = Settings(timer=True, timer_level=TimerLevel.HARD)
    kept = ctx.form_settings(Mode.SRS, 20, [1], "", "")
    assert (kept.timer, kept.timer_level) == (True, TimerLevel.HARD)
    changed = ctx.form_settings(
        Mode.DIFFICULT, 20, [1], "", "",
        timer=False, timer_level=TimerLevel.EASY,
    )
    assert (changed.timer, changed.timer_level) == (False, TimerLevel.EASY)


TIMED_RANGE = Settings(mode=Mode.RANGE, range_start=1, range_end=3, timer=True)


def test_countdown_only_with_the_timer_on(ctx, ticker):
    untimed = ctx.start_session(replace(TIMED_RANGE, timer=False))
    assert ctx.countdown(untimed) is None
    countdown = ctx.countdown(ctx.start_session(TIMED_RANGE))
    assert countdown.seconds == 10
    countdown.start()
    ticker.advance(4)
    assert countdown.remaining() == 6
    hard = replace(TIMED_RANGE, timer_level=TimerLevel.HARD)
    assert ctx.countdown(ctx.start_session(hard)).seconds == 5


def test_time_out_plays_the_late_sound(ctx, monkeypatch):
    played = []
    for name in ("play_correct", "play_incorrect", "play_late"):
        monkeypatch.setattr(
            ctx.sounds, name, lambda name=name: played.append(name),
        )
    session = ctx.start_session(TIMED_RANGE)
    result = ctx.time_out(session)
    assert result.late and session.late == 1
    assert played == ["play_late"]
    session.stop()
    assert ctx.time_out(session) is None
    assert played == ["play_late"]


def test_settings_are_remembered_only_when_changed(ctx, data_dir):
    ctx.remember_settings(Settings())
    assert not data_dir.exists()
    changed = Settings(length=7, categories=frozenset({1, 2}))
    ctx.remember_settings(changed)
    assert ctx.settings == changed
    assert Settings.from_dict(ctx.store.load_settings()) == changed


def test_next_day_delay_lands_just_past_midnight(ctx, clock):
    assert ctx.next_day_delay() == 15 * 3600 + 1
    clock.now = datetime(2026, 10, 6, 23, 59, 59, 500000)
    assert ctx.next_day_delay() == 2


def test_counts_are_stale_on_a_new_day(ctx, clock):
    today = clock().date()
    assert not ctx.is_new_day(today)
    assert ctx.is_new_day(None)
    clock.advance(days=1)
    assert ctx.is_new_day(today)


def test_word_rows_agree_with_the_progress_tiles(demo_ctx):
    rows = demo_ctx.word_rows()
    overview = demo_ctx.overview()
    today = demo_ctx.today()

    def count(show: Show) -> int:
        return sum(
            word_row_matches(row, "", show, None, today) for row in rows
        )

    assert len(rows) == len(demo_ctx.words) - 1
    assert count(Show.STUDIED) == overview.studied
    assert count(Show.DUE) == overview.due > 0
    assert count(Show.DIFFICULT) == overview.difficult
    assert count(Show.MASTERED) == overview.mastered
    assert count(Show.NEW) == len(rows) - overview.studied
    assert count(Show.ALL) == len(rows)


def test_word_rows_pass_a_damaged_data_folder_on(ctx, data_dir):
    data_dir.mkdir()
    (data_dir / DB_NAME).write_bytes(b"not a database" * 300)
    with pytest.raises(StoreError):
        ctx.word_rows()


def test_each_data_folder_gets_its_own_app_id(tmp_path):
    first = app_id_for(tmp_path / "first")
    assert first == app_id_for(tmp_path / "first" / ".." / "first")
    assert first != app_id_for(tmp_path / "second")
    assert first.startswith(f"{APP_ID}.")
    assert app_id_for(platform_data_dir()) == APP_ID
    assert app_id_for(tmp_path, demo=True) == f"{APP_ID}.Demo"
    for app_id in (first, app_id_for(tmp_path / "second")):
        last = app_id.rsplit(".", 1)[1]
        assert last[0].isalpha() and last.replace("_", "").isalnum()


def test_unreadable_data_folder_still_opens_the_window(
    fake_ui, tmp_path, capsys,
):
    target = tmp_path / "damaged"
    target.mkdir()
    (target / DB_NAME).write_bytes(b"not a database" * 300)

    def hook(ctx: AppContext) -> int:
        assert ctx.settings == Settings()
        with pytest.raises(StoreError):
            ctx.overview()
        return 0

    fake_ui.hook = hook
    assert main(["--ui", "qt", "--data-dir", str(target)]) == 0
    assert len(fake_ui.calls) == 1
    assert str(target) in capsys.readouterr().err


def test_ctrl_c_ends_with_130(fake_ui, tmp_path):
    def hook(ctx: AppContext) -> int:
        session = ctx.start_session(Settings(length=3))
        ctx.submit_answer(session, session.current.kana)
        raise KeyboardInterrupt

    fake_ui.hook = hook
    target = tmp_path / "progress"
    assert main(["--ui", "qt", "--data-dir", str(target)]) == 130
    with Store(target) as store:
        assert [r.answers for r in store.sessions()] == [1]


def test_close_releases_everything_when_saving_fails(ctx, monkeypatch, caplog):
    session = ctx.start_session(Settings(length=3))
    ctx.submit_answer(session, session.current.kana)

    def broken(record):
        raise StoreError("disk full")

    monkeypatch.setattr(ctx.store, "add_session", broken)
    released = []
    monkeypatch.setattr(ctx.sounds, "close", lambda: released.append(True))
    ctx.close()
    assert released == [True]
    assert ctx.store._conn is None
    assert ctx.active_session is None
    assert "disk full" in caplog.text


def test_opening_and_closing_writes_nothing(fake_ui, tmp_path):
    target = tmp_path / "untouched"
    assert main(["--ui", "gtk", "--data-dir", str(target)]) == 0
    assert len(fake_ui.calls) == 1
    assert not target.exists()


def test_default_data_dir_comes_from_environment(fake_ui, isolated_env):
    assert main(["--ui", "qt"]) == 0
    assert fake_ui.calls[0].store.data_dir == isolated_env / "seito-data"


def test_demo_uses_a_temporary_folder(fake_ui, isolated_env):
    seen = {}

    def hook(ctx: AppContext) -> int:
        seen["dir"] = ctx.store.data_dir
        assert ctx.demo
        assert ctx.title == "Seito (demo)"
        assert ctx.app_id.endswith(".Demo")
        assert ctx.store.data_dir.is_relative_to(isolated_env / "tmp")
        assert len(ctx.history()) > 10
        overview = ctx.overview()
        assert overview.studied > 20
        assert overview.due > 0
        return 0

    fake_ui.hook = hook
    assert main(["--demo", "--ui", "qt"]) == 0
    assert not seen["dir"].exists()
    assert not (isolated_env / "seito-data").exists()


def test_demo_history_looks_real(store, words):
    seed_demo(store, words, today=date(2026, 10, 6))
    sessions = store.sessions()
    modes = {record.mode for record in sessions}
    assert modes == {Mode.SRS, Mode.RANGE, Mode.DIFFICULT}
    assert all(r.finished.date() < date(2026, 10, 6) for r in sessions)
    percents = [record.percent for record in sessions]
    assert min(percents) < 100 and max(percents) >= 50
    assert any(record.answers != record.words for record in sessions)
    progress = store.all_progress()
    assert len(progress) >= 50
    assert any(item.interval >= 6 for item in progress.values())


def test_demo_has_late_answers(store, words):
    today = date(2026, 10, 6)
    seed_demo(store, words, today=today)
    sessions = store.sessions()
    timed = sessions[-2:]
    assert [record.mode for record in timed] == [Mode.DIFFICULT, Mode.RANGE]
    assert all(record.late > 0 for record in timed)
    assert all(record.late == 0 for record in sessions[:-2])
    assert timed[-1].finished.date() == today - timedelta(days=1)
    assert any(item.late for item in store.all_progress().values())


def test_demo_main_history_is_unchanged(words, tmp_path):
    today = date(2026, 10, 6)
    with Store(tmp_path / "main") as alone:
        with alone.transaction():
            app._seed_history(alone, words, today, 28, random.Random(2026))
        expected = alone.sessions()
    with Store(tmp_path / "full") as full:
        seed_demo(full, words, today=today)
        sessions = full.sessions()
    assert len(sessions) == len(expected) + 2
    assert sessions[:len(expected)] == expected


def test_demo_leaves_no_missed_word_unsettled(store, words):
    # Every demo miss is typed right that day, so each due date is the one
    # the old rule gave and the demo history stays as it was.
    seed_demo(store, words, today=date(2026, 10, 6))
    assert not any(item.relearning for item in store.all_progress().values())


def test_closing_mid_session_saves_it(fake_ui, tmp_path):
    target = tmp_path / "progress"

    def hook(ctx: AppContext) -> int:
        session = ctx.start_session(Settings(length=5))
        ctx.submit_answer(session, "x")
        return 0

    fake_ui.hook = hook
    main(["--ui", "qt", "--data-dir", str(target)])
    with Store(target) as store:
        assert [(r.answers, r.mistakes) for r in store.sessions()] == [(1, 1)]


def test_main_py_runs_from_another_folder():
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(REPO / "main.py"), "--version"],
        cwd="/",
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("seito 2.")
    assert "Traceback" not in result.stderr


def test_package_runs_with_dash_m():
    result = subprocess.run(
        [sys.executable, "-m", "seito", "--help"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0
    assert "--import-from" in result.stdout


def test_core_never_imports_pyplot_or_a_toolkit():
    result = run_python(
        "import sys, seito.app\n"
        "loaded = [m for m in ('matplotlib.pyplot', 'gi', 'PySide6', "
        "'pygame') if m in sys.modules]\n"
        "print(loaded)"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


# ----------------------------------------------------------------------
# Chart
# ----------------------------------------------------------------------


def record(day: int, answers: int, mistakes: int, mode=Mode.SRS):
    return SessionRecord(
        finished=datetime(2026, 9, day, 20, 0),
        mode=mode,
        words=answers - mistakes,
        answers=answers,
        mistakes=mistakes,
    )


def render(figure: Figure) -> None:
    FigureCanvasAgg(figure).draw()


def test_chart_with_no_sessions():
    figure = build_progress_figure([])
    render(figure)
    texts = [text.get_text() for text in figure.axes[0].texts]
    assert texts == ["No sessions yet"]


def test_chart_with_one_session_keeps_a_short_axis():
    figure = build_progress_figure([record(10, 10, 0)])
    render(figure)
    axes = figure.axes[0]
    low, high = axes.get_xlim()
    assert 1 < high - low < 10
    assert axes.get_ylim() == (-5, 105)


def test_chart_with_many_sessions_and_a_zero():
    records = [record(day, 20, day % 7 * 3) for day in range(1, 29)]
    records.append(record(29, 20, 20, Mode.RANGE))
    records.append(record(30, 0, 0))
    figure = build_progress_figure(records)
    render(figure)
    axes = figure.axes[0]
    assert axes.get_ylim() == (-5, 105)
    assert len(figure.legends) == 1
    lowest = min(min(line.get_ydata()) for line in axes.get_lines())
    assert lowest == 0


def tick_labels(figure: Figure) -> list[str]:
    render(figure)
    axis = figure.axes[0].xaxis
    return [label.get_text() for label in axis.get_ticklabels()]


def test_chart_dates_name_their_month():
    records = [
        record(day, 20, 2) for day in range(9, 31, 3)
    ] + [
        SessionRecord(
            finished=datetime(2026, 10, day, 21, 0), mode=Mode.SRS,
            words=20, answers=22, mistakes=2,
        )
        for day in (2, 5)
    ]
    labels = [label for label in tick_labels(build_progress_figure(records))
              if label]
    assert labels
    assert all(label[:3] in ("Sep", "Oct") for label in labels)


def test_late_session_sits_on_its_own_day():
    late = SessionRecord(
        finished=datetime(2026, 10, 6, 23, 44), mode=Mode.SRS,
        words=10, answers=10, mistakes=0,
    )
    figure = build_progress_figure([late])
    render(figure)
    line = figure.axes[0].get_lines()[0]
    assert line.get_xdata()[0] == datetime(2026, 10, 6)
    assert "Oct 06" in tick_labels(figure)


def session_on(day: date, answers: int = 10, mistakes: int = 1):
    return SessionRecord(
        finished=datetime.combine(day, time(20, 0)), mode=Mode.SRS,
        words=answers - mistakes, answers=answers, mistakes=mistakes,
    )


def test_chart_leaves_out_sessions_long_before_the_latest():
    # Imported sessions from a year ago would squeeze the new ones into
    # the right edge.
    old = [session_on(date(2025, 9, 15)), session_on(date(2026, 1, 29))]
    recent = [session_on(date(2026, 10, day)) for day in range(7, 21)]
    figure = build_progress_figure(old + recent)
    render(figure)
    axes = figure.axes[0]
    days = {value.date() for value in axes.get_lines()[0].get_xdata()}
    assert days == {record.finished.date() for record in recent}
    low, high = axes.get_xlim()
    assert high - low < 20
    assert axes.xaxis.get_offset_text().get_text() == "2026"


def test_chart_names_both_years_across_new_year():
    records = [
        session_on(date(2025, 12, 1) + timedelta(days=day))
        for day in range(0, 50, 5)
    ]
    figure = build_progress_figure(records)
    render(figure)
    assert figure.axes[0].xaxis.get_offset_text().get_text() == "2025-2026"


def test_narrow_chart_has_fewer_ticks():
    records = [record(day, 20, 2) for day in range(1, 29)]
    wide = build_progress_figure(records)
    narrow = build_progress_figure(records)
    narrow.set_size_inches(3.4, 2.6)
    assert 2 <= len(tick_labels(narrow)) < len(tick_labels(wide))


def test_chart_follows_the_theme():
    light = build_progress_figure([record(1, 10, 1)])
    dark = build_progress_figure([record(1, 10, 1)], dark=True)
    assert to_hex(light.get_facecolor()) != to_hex(dark.get_facecolor())
    custom = build_progress_figure([], background="#242424")
    assert to_hex(custom.get_facecolor()) == "#242424"
    render(dark)


def test_chart_leaves_its_title_to_the_card():
    figure = build_progress_figure([record(1, 10, 1)])
    render(figure)
    axes = figure.axes[0]
    assert [axes.get_title(loc) for loc in ("left", "center", "right")] == [
        "", "", "",
    ]
    assert "Success per session" not in {
        text.get_text() for text in figure.findobj(Text)
    }


def test_chart_uses_the_interface_font_when_matplotlib_has_it(caplog):
    records = [record(1, 10, 1), record(2, 10, 0, mode=Mode.RANGE)]
    figure = build_progress_figure(records, font="DejaVu Serif")
    render(figure)
    axes = figure.axes[0]
    texts = [
        *axes.get_xticklabels(), *axes.get_yticklabels(),
        *figure.legends[0].get_texts(),
    ]
    assert {text.get_fontfamily()[0] for text in texts} == {"DejaVu Serif"}

    # A font matplotlib can't find leaves its default, and logs nothing.
    with caplog.at_level("WARNING", logger="matplotlib"):
        plain = build_progress_figure(records, font="No Such Font Family")
        render(plain)
    label = plain.axes[0].get_yticklabels()[0]
    assert label.get_fontfamily() != ["No Such Font Family"]
    assert not caplog.records


# ----------------------------------------------------------------------
# Sound
# ----------------------------------------------------------------------


def test_sound_files_are_in_the_package():
    names = {path.name for path in SOUNDS_DIR.iterdir()}
    assert {"correct.mp3", "incorrect.mp3", "late.wav"} <= names


def test_sounds_load_the_late_file(tmp_path):
    (tmp_path / LATE_FILE).write_bytes((SOUNDS_DIR / LATE_FILE).read_bytes())
    # The other two are missing, so only the late sound can make it usable.
    sounds = Sounds(directory=tmp_path)
    try:
        assert sounds.available
        sounds.play_late()
    finally:
        sounds.close()


def test_late_sound_is_quiet_16_bit_wav():
    with wave.open(str(SOUNDS_DIR / LATE_FILE)) as sound:
        assert sound.getnchannels() == 1
        assert sound.getframerate() == 11025
        assert sound.getsampwidth() == 2
        samples = array("h", sound.readframes(sound.getnframes()))
    if sys.byteorder == "big":
        samples.byteswap()
    # About -10 dBFS, quieted to match incorrect.mp3.
    assert max(abs(sample) for sample in samples) <= 0.35 * 32768


def test_sounds_play_on_the_dummy_driver():
    sounds = Sounds()
    try:
        assert sounds.available
        sounds.play_correct()
        sounds.play_incorrect()
        sounds.play_late()
    finally:
        sounds.close()


def test_missing_audio_device_is_not_fatal():
    result = run_python(
        "from seito.sounds import Sounds\n"
        "s = Sounds()\n"
        "s.play_correct(); s.play_incorrect(); s.play_late(); s.close()\n"
        "print(s.available)",
        SDL_AUDIODRIVER="nosuchdriver",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False"
    assert "Sound is off" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_audio_leaves_sigterm_alone():
    # SDL would otherwise catch SIGTERM and the process would keep going.
    result = run_python(
        "import os, signal, time\n"
        "from seito.sounds import Sounds\n"
        "sounds = Sounds()\n"
        "print(sounds.available, flush=True)\n"
        "os.kill(os.getpid(), signal.SIGTERM)\n"
        "time.sleep(5)\n"
        "print('still running')",
    )
    assert result.returncode == -signal.SIGTERM, result.stderr
    assert result.stdout.split() == ["True"]


def test_missing_sound_files_are_not_fatal(tmp_path):
    sounds = Sounds(directory=tmp_path)
    try:
        assert not sounds.available
        sounds.play_correct()
    finally:
        sounds.close()


def test_sound_can_be_switched_off():
    sounds = Sounds(enabled=False)
    sounds.play_correct()
    sounds.close()
    assert not sounds.available


def test_starting_again_saves_the_running_session(fake_ui, tmp_path):
    target = tmp_path / "progress"

    def hook(ctx: AppContext) -> int:
        first = ctx.start_session(Settings(length=5))
        ctx.submit_answer(first, first.current.kana)
        second = ctx.start_session(
            Settings(mode=Mode.RANGE, range_start=1, range_end=3),
        )
        assert first.is_finished and not first.summary.completed
        assert not second.is_finished
        return 0

    fake_ui.hook = hook
    main(["--ui", "qt", "--data-dir", str(target)])
    with Store(target) as store:
        assert [r.mode for r in store.sessions()] == [Mode.SRS]


def test_shared_fixtures(ctx, demo_ctx):
    assert demo_ctx is ctx
    assert ctx.demo
    assert ctx.history()
    assert ctx.overview().due > 0
    session = ctx.start_session(Settings())
    assert session.review_count > 0

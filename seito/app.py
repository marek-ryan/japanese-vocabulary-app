"""Command line entry point. Picks a UI and hands it an AppContext.

Each UI module (seito.ui_gtk, seito.ui_qt) exposes `run(ctx) -> int`,
where `ctx` is the AppContext below and the return value is the exit code.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import importlib
import logging
import math
import os
import random
import socket
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

from seito import APP_ID, APP_NAME, __version__
from seito.legacy import LegacyImportError, import_legacy
from seito.paths import platform_data_dir, resolve_data_dir
from seito.session import (
    AnswerResult,
    Clock,
    Countdown,
    InvalidRange,
    Overview,
    Session,
    SessionError,
    Settings,
    Ticker,
    TimerLevel,
    WordRow,
    build_overview,
    build_word_rows,
    parse_range,
    start_session,
)
from seito.sounds import Sounds
from seito.store import Mode, SessionRecord, Store, StoreError
from seito.words import Word, WordList

if TYPE_CHECKING:
    from matplotlib.figure import Figure

    from seito.theme import ChartColors

UI_CHOICES = ("gtk", "qt")
# Adw.Dialog and Adw.AlertDialog are new in libadwaita 1.5. Older systems,
# such as Debian 12 and Ubuntu 22.04, get the Qt version.
GTK_NEEDED = (4, 12)
ADW_NEEDED = (1, 5)
# What a shell reports for a process ended by Ctrl+C.
INTERRUPTED = 130
NO_DISPLAY = (
    "No display to open a window on. Start Seito from a desktop session."
)

log = logging.getLogger(__name__)


class UiUnavailable(Exception):
    """The requested toolkit, or any toolkit at all, can't be loaded."""


# ----------------------------------------------------------------------
# What a UI gets
# ----------------------------------------------------------------------


@dataclass
class AppContext:
    """Everything a UI needs, and the only way it touches the core."""

    words: WordList
    store: Store
    sounds: Sounds
    settings: Settings
    demo: bool = False
    clock: Clock = datetime.now
    ticker: Ticker = monotonic
    argv: list[str] = field(default_factory=lambda: [APP_NAME.lower()])
    app_id: str = APP_ID
    active_session: Session | None = None

    @property
    def title(self) -> str:
        return f"{APP_NAME} (demo)" if self.demo else APP_NAME

    def today(self) -> date:
        return self.clock().date()

    def next_day_delay(self) -> int:
        """Whole seconds a timer waits to be sure the next day has begun.

        Rounded up, plus a second, so the clock is surely in the new day.
        """
        now = self.clock()
        midnight = datetime.combine(now.date() + timedelta(days=1), time())
        return math.ceil((midnight - now).total_seconds()) + 1

    def is_new_day(self, since: date | None) -> bool:
        """True when counts read on `since` are out of date.

        A timer may not count the time the computer sleeps, so the UIs ask
        this as well when their window becomes active.
        """
        return since != self.today()

    def overview(self, settings: Settings | None = None) -> Overview:
        """Counts for the start screen, using the given or saved settings."""
        return build_overview(
            self.words, self.store, settings or self.settings, self.today(),
        )

    def word_rows(self) -> list[WordRow]:
        """Every word with its progress and status. Raises StoreError."""
        return build_word_rows(self.words, self.store, self.today())

    def form_settings(
        self,
        mode: Mode,
        length: int,
        categories: Iterable[int],
        start_text: str,
        end_text: str,
        *,
        strict: bool = True,
        timer: bool | None = None,
        timer_level: TimerLevel | None = None,
    ) -> Settings:
        """The start page's choices, on top of the saved settings.

        The From and To fields are only read for a range drill. Raises
        InvalidRange, or with `strict` off keeps the saved range instead.
        A timer choice left as None keeps the saved one.
        """
        settings = replace(
            self.settings,
            mode=mode,
            length=length,
            categories=frozenset(categories),
        )
        if timer is not None:
            settings = replace(settings, timer=timer)
        if timer_level is not None:
            settings = replace(settings, timer_level=timer_level)
        if mode is Mode.RANGE:
            try:
                start, end = parse_range(start_text, end_text, self.words)
            except InvalidRange:
                if strict:
                    raise
            else:
                settings = replace(settings, range_start=start, range_end=end)
        return settings

    def remember_settings(self, settings: Settings) -> None:
        """Save choices made without starting a session, as on closing.

        Nothing is written when nothing changed, so a launch that changes
        nothing doesn't make the data folder. Raises StoreError.
        """
        if settings != self.settings:
            self.store.save_settings(settings.to_dict())
            self.settings = settings

    def start_session(self, settings: Settings) -> Session:
        """Start a session and remember the settings for next time.

        A session still running is stopped and saved first. Raises
        SessionError (InvalidRange, NothingToStudy) with a message meant for
        an error dialog, or StoreError if the data folder can't be written.
        """
        session = start_session(
            self.words, self.store, settings, clock=self.clock,
        )
        self._stop_running()
        self.settings = settings
        self.store.save_settings(settings.to_dict())
        self.active_session = session
        return session

    def submit_answer(
        self, session: Session, text: str,
    ) -> AnswerResult | None:
        """Submit an answer and play the matching sound.

        Returns None for blank input. Raises StoreError if progress can't
        be saved, or HistoryNotSaved, carrying the result, if only the
        history row of a finished session can't.
        """
        result = session.submit(text)
        if result is not None:
            if result.correct:
                self.sounds.play_correct()
            else:
                self.sounds.play_incorrect()
        return result

    def time_out(self, session: Session) -> AnswerResult | None:
        """Count the word on screen late and play the late sound.

        Returns None once the session is over. Raises StoreError if
        progress can't be saved.
        """
        result = session.time_out()
        if result is not None:
            self.sounds.play_late()
        return result

    def countdown(self, session: Session) -> Countdown | None:
        """A countdown for each word of `session`, or None untimed."""
        seconds = session.settings.timer_seconds
        return None if seconds is None else Countdown(seconds, self.ticker)

    def history(self) -> list[SessionRecord]:
        """Finished sessions, oldest first."""
        return self.store.sessions()

    def build_chart(
        self,
        *,
        dark: bool = False,
        background: str | None = None,
        font: str | None = None,
        colors: ChartColors | None = None,
    ) -> Figure:
        """The progress chart, in the window's theme and font family."""
        # matplotlib takes a while to load, and only Progress needs it.
        from seito.chart import build_progress_figure

        return build_progress_figure(
            self.history(), dark=dark, background=background, font=font,
            colors=colors,
        )

    def _stop_running(self) -> None:
        session = self.active_session
        if session is not None and not session.is_finished:
            session.stop()

    def close(self) -> None:
        """Save a half-finished session, then release the store and audio.

        The store and the audio device are released even when the session
        can't be saved; that failure is logged, as there is no window left
        to show it in.
        """
        try:
            self._stop_running()
        except StoreError as error:
            log.warning("The running session was not saved: %s", error)
        finally:
            self.active_session = None
            try:
                self.store.close()
            finally:
                self.sounds.close()


# ----------------------------------------------------------------------
# Choosing a toolkit
# ----------------------------------------------------------------------


def gtk_available() -> bool:
    """True if GTK 4 and libadwaita load and are new enough."""
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk
    except (ImportError, ValueError):
        return False
    gtk = (Gtk.get_major_version(), Gtk.get_minor_version())
    adw = (Adw.get_major_version(), Adw.get_minor_version())
    return gtk >= GTK_NEEDED and adw >= ADW_NEEDED


def _version(numbers: tuple[int, int]) -> str:
    return ".".join(str(number) for number in numbers)


def qt_available() -> bool:
    try:
        from PySide6 import QtWidgets  # noqa: F401
    except ImportError:
        return False
    return True


def display_available(ui_name: str, platform: str = sys.platform) -> bool:
    """False when no window can be opened, as over SSH without X forwarding.

    Checked before the window is built: without a display GTK fails with a
    page of warnings and Qt aborts the whole process.
    """
    if platform in ("win32", "darwin"):
        return True
    if ui_name == "gtk":
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        # Once GTK has been set up, which PyGObject may already have done
        # on import, init_check() returns True with or without a display.
        Gtk.init_check()
        return Gdk.Display.get_default() is not None
    return _qt_display_available(os.environ)


def _qt_display_available(environ: Mapping[str, str]) -> bool:
    """Whether Qt can reach a display, not just whether one is named.

    A terminal reattached after the desktop session ended still has
    DISPLAY set, and Qt aborts on a display it can't open.
    """
    requested = [
        entry.split(":")[0].strip()
        for entry in environ.get("QT_QPA_PLATFORM", "").split(";")
        if entry.strip()
    ]
    # offscreen, minimal, vnc, eglfs and the like need no desktop.
    if any(
        name != "xcb" and not name.startswith("wayland") for name in requested
    ):
        return True
    wanted = requested or ["wayland", "xcb"]
    if any(name.startswith("wayland") for name in wanted) and (
        _wayland_reachable(environ)
    ):
        return True
    return "xcb" in wanted and _x11_reachable(environ)


def _wayland_reachable(environ: Mapping[str, str]) -> bool:
    name = environ.get("WAYLAND_DISPLAY")
    if not name:
        return False
    path = Path(name)
    if not path.is_absolute():
        runtime = environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            return False
        path = Path(runtime) / name
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(2)
            probe.connect(str(path))
    except OSError:
        return False
    return True


def _x11_reachable(environ: Mapping[str, str]) -> bool:
    """Open and close a connection to the X server in DISPLAY.

    Qt's xcb plugin links libX11, so it is there whenever Qt could use X.
    """
    name = environ.get("DISPLAY")
    if not name:
        return False
    try:
        xlib = ctypes.CDLL("libX11.so.6")
    except OSError:
        return False
    xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    xlib.XOpenDisplay.restype = ctypes.c_void_p
    xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    connection = xlib.XOpenDisplay(name.encode())
    if not connection:
        return False
    xlib.XCloseDisplay(connection)
    return True


def choose_ui(requested: str | None, platform: str = sys.platform) -> str:
    """Return "gtk" or "qt".

    Linux prefers GTK 4 with libadwaita and falls back to Qt. Everything
    else uses Qt.
    """
    if requested == "gtk":
        if not gtk_available():
            raise UiUnavailable(
                f"Needs GTK {_version(GTK_NEEDED)} and libadwaita "
                f"{_version(ADW_NEEDED)} or newer. Install them, or run "
                "with --ui qt."
            )
        return "gtk"
    if requested == "qt":
        if not qt_available():
            raise UiUnavailable(
                "PySide6 is not installed. Install it with "
                "pip install PySide6-Essentials"
            )
        return "qt"
    if platform.startswith("linux") and gtk_available():
        return "gtk"
    if qt_available():
        return "qt"
    if platform.startswith("linux"):
        raise UiUnavailable(
            f"Neither GTK {_version(GTK_NEEDED)} with libadwaita "
            f"{_version(ADW_NEEDED)} nor PySide6 is available. See the "
            "README for the packages to install."
        )
    raise UiUnavailable(
        "PySide6 is not installed. Install it with "
        "pip install PySide6-Essentials"
    )


# ----------------------------------------------------------------------
# Demo data
# ----------------------------------------------------------------------


class _DemoClock:
    """A clock that ticks a few seconds per call, for simulated sessions."""

    def __init__(self, start: datetime, rng: random.Random) -> None:
        self.now = start
        self._rng = rng

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=self._rng.randint(3, 12))
        return self.now


def _demo_answer(
    session: Session, word: Word, retry: bool, rng: random.Random,
) -> None:
    """Answer the way a learner a few weeks in might."""
    progress = session.store.get_progress(word.id)
    if retry:
        chance = 0.85
    elif progress is None:
        chance = 0.45 if word.category == 1 else 0.3
    else:
        chance = min(0.97, 0.7 + 0.08 * progress.reps)
    if rng.random() < chance:
        session.submit(word.kana if rng.random() < 0.7 else word.japanese)
        return
    neighbors = session.words.in_categories([word.category])
    for _ in range(5):
        guess = rng.choice(neighbors).kana
        if session.words.match(word, guess) is None:
            session.submit(guess)
            return
    session.submit("?")


def seed_demo(
    store: Store,
    words: WordList,
    *,
    today: date,
    days: int = 28,
    seed: int = 2026,
) -> None:
    """Fill an empty store with a few weeks of believable study history.

    The last evening ends with two timed drills, so late answers show too.
    """
    # One commit for the lot: one per answer takes seconds on a real disk.
    with store.transaction():
        _seed_history(store, words, today, days, random.Random(seed))
        _seed_timed(store, words, random.Random(seed + 1))


def _seed_history(
    store: Store,
    words: WordList,
    today: date,
    days: int,
    rng: random.Random,
) -> None:
    daily = Settings(categories=frozenset({1}), length=20)
    drills = {
        days - 3: Settings(mode=Mode.RANGE, range_start=1, range_end=10),
        days - 10: Settings(mode=Mode.RANGE, range_start=11, range_end=30),
        16: Settings(mode=Mode.DIFFICULT, length=10),
        5: Settings(mode=Mode.RANGE, range_start=31, range_end=50),
    }
    stopped_early_on = 9
    for back in range(days, 0, -1):
        if back not in drills and rng.random() < 0.25:
            continue
        start = datetime.combine(today - timedelta(days=back), time(19))
        clock = _DemoClock(
            start + timedelta(minutes=rng.randint(0, 150)), rng,
        )
        plans = [daily, drills[back]] if back in drills else [daily]
        for plan in plans:
            try:
                session = start_session(
                    words, store, plan, clock=clock, rng=rng,
                )
            except SessionError:
                continue
            asked: set[int] = set()
            while (word := session.current) is not None:
                if back == stopped_early_on and session.answers >= 6:
                    session.stop()
                    break
                _demo_answer(session, word, word.id in asked, rng)
                asked.add(word.id)
            clock.now += timedelta(minutes=rng.randint(5, 40))


def _seed_timed(store: Store, words: WordList, rng: random.Random) -> None:
    """Two timed drills after the last session, with some answers too slow.

    They have their own random numbers, so the history before them is the
    same with or without them.
    """
    history = store.sessions()
    if not history:
        return
    clock = _DemoClock(
        history[-1].finished + timedelta(minutes=rng.randint(20, 40)), rng,
    )
    drills = (
        (
            Settings(
                mode=Mode.DIFFICULT, length=10,
                timer=True, timer_level=TimerLevel.HARD,
            ),
            0.25,
        ),
        (
            Settings(mode=Mode.RANGE, range_start=1, range_end=20, timer=True),
            0.12,
        ),
    )
    for plan, too_slow in drills:
        try:
            session = start_session(words, store, plan, clock=clock, rng=rng)
        except SessionError:
            continue
        asked: set[int] = set()
        while (word := session.current) is not None:
            if rng.random() < too_slow:
                session.time_out()
            else:
                _demo_answer(session, word, word.id in asked, rng)
            asked.add(word.id)
        clock.now += timedelta(minutes=rng.randint(5, 40))


# ----------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------


def app_id_for(data_dir: Path, *, demo: bool = False) -> str:
    """The application id for a data folder.

    GTK passes a second launch with the same id to the window already open.
    Each data folder gets its own id, so a launch on another folder opens a
    window of its own instead of joining one that saves somewhere else.
    """
    if demo:
        return f"{APP_ID}.Demo"
    folder = Path(data_dir).resolve()
    if folder == platform_data_dir().resolve():
        return APP_ID
    digest = hashlib.sha256(str(folder).encode()).hexdigest()[:12]
    return f"{APP_ID}.Folder_{digest}"


def _folder(text: str) -> str:
    """argparse type for folder arguments: an empty value is an error."""
    if not text.strip():
        raise argparse.ArgumentTypeError("needs a folder, not an empty value")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="seito",
        description="Learn the 1,000 most common Japanese words.",
    )
    parser.add_argument(
        "--ui", choices=UI_CHOICES,
        help="toolkit to use (default: GTK on Linux when available, else Qt)",
    )
    parser.add_argument(
        "--data-dir", metavar="DIR", type=_folder,
        help="where progress is kept (default: the platform data folder)",
    )
    parser.add_argument(
        "--demo", action="store_true",
        help="run with generated progress in a temporary folder",
    )
    parser.add_argument(
        "--import-from", metavar="DIR", type=_folder,
        help="copy progress from the old app's data folder, then exit",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="with --import-from: report what would be imported",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}",
    )
    return parser


def _escape_unprintable_output() -> None:
    """Print what the console can't encode as escapes instead of failing.

    The report names Japanese words and is printed after the import has
    been saved. On Windows a redirected stdout is often cp1252, which has
    no kana, and a failed print there would hide a finished import.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


def run_import(
    source: str, data_dir: Path, words: WordList, *, dry_run: bool,
) -> int:
    _escape_unprintable_output()
    store = Store(data_dir)
    try:
        report = import_legacy(Path(source), store, words, dry_run=dry_run)
    except (LegacyImportError, StoreError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    finally:
        store.close()
    print(f"Data folder: {data_dir}")
    print("\n".join(report.lines(date.today())))
    return 0


def run_ui(
    ui_name: str,
    words: WordList,
    data_dir: Path,
    *,
    demo: bool = False,
    clock: Clock = datetime.now,
) -> int:
    """Open the store, build the context and hand it to the chosen UI.

    A data folder that can't be read still gets a window, which shows the
    problem in a dialog: started without a terminal, as with pythonw on
    Windows, a message on stderr would never be seen.
    """
    store = Store(data_dir)
    settings = Settings()
    try:
        if demo:
            seed_demo(store, words, today=clock().date())
        settings = Settings.from_dict(store.load_settings())
    except StoreError as error:
        print(error, file=sys.stderr)

    ctx = AppContext(
        words=words,
        store=store,
        sounds=Sounds(),
        settings=settings,
        demo=demo,
        clock=clock,
        argv=sys.argv[:1] or [APP_NAME.lower()],
        app_id=app_id_for(data_dir, demo=demo),
    )
    ui: Callable[[AppContext], int] = importlib.import_module(
        f"seito.ui_{ui_name}",
    ).run
    try:
        return ui(ctx)
    finally:
        ctx.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.dry_run and not args.import_from:
        parser.error("--dry-run only works together with --import-from")
    if args.demo and (args.data_dir or args.import_from):
        parser.error(
            "--demo can't be combined with --data-dir or --import-from"
        )

    def data_dir() -> Path:
        try:
            return resolve_data_dir(args.data_dir)
        except ValueError as error:
            parser.error(str(error))

    words = WordList.load()
    if args.import_from:
        return run_import(
            args.import_from, data_dir(), words, dry_run=args.dry_run,
        )

    try:
        ui_name = choose_ui(args.ui)
    except UiUnavailable as error:
        print(error, file=sys.stderr)
        return 1
    if not display_available(ui_name):
        print(NO_DISPLAY, file=sys.stderr)
        return 1

    # PyGObject quits the main loop on Ctrl+C and then raises
    # KeyboardInterrupt; by then run_ui has saved and closed everything.
    try:
        if not args.demo:
            return run_ui(ui_name, words, data_dir())
        with tempfile.TemporaryDirectory(
            prefix="seito-demo-", ignore_cleanup_errors=True,
        ) as demo_dir:
            return run_ui(ui_name, words, Path(demo_dir), demo=True)
    except KeyboardInterrupt:
        return INTERRUPTED

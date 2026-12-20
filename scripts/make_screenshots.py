"""Take the README screenshots from the demo.

Each run starts Seito the way `python main.py --demo` does, so the progress
is generated in a temporary folder and no real data is read. The clock is
fixed, so the images come out the same each time and carry no capture
time. It then walks one session through every screen: start, a prompt, a
right answer, a wrong one, the results, Progress, Words and an error
message.

    xvfb-run -a -s "-screen 0 1400x1000x24" python scripts/make_screenshots.py

SEITO_SHOT_THEME names a desktop theme under ~/.local/state/theme to match;
without it Seito keeps its own colors. SEITO_SHOT_FONT sets the GTK
interface font, such as "Bitstream Vera Sans 12".

By default it saves the images the README uses into images/. With --out it
saves every screen of every set (GTK and Qt, light and dark) into that
folder instead, for checking them all. Each set runs in its own process.
--size WxH opens the window at that size instead of the default. The
virtual screen has to be larger than that, such as -screen 0 2600x1700x24
for 2176x1224, or the toolkit shrinks the window to fit.

The windows take the keyboard focus while it works, so it only runs on a
virtual X display. It forces GTK and Qt onto X11 and refuses a display
that belongs to a Wayland desktop.
"""

from __future__ import annotations

import abc
import argparse
import ctypes
import ctypes.util
import importlib
import io
import itertools
import os
import random
import subprocess
import sys
import tempfile
import traceback
from collections.abc import Callable, Collection, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

REPO = Path(__file__).resolve().parents[1]
# Screenshot runs stay silent.
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
# The desktop theme applies only when a run names one, so a plain run keeps
# Seito's own colors whatever the desktop has.
desktop_theme = os.environ.get("SEITO_SHOT_THEME")
os.environ["THEME_CURRENT"] = (
    str(Path.home() / ".local/state/theme" / desktop_theme)
    if desktop_theme else "/nonexistent"
)
sys.path.insert(0, str(REPO))

from seito import app as seito_app  # noqa: E402
from seito.app import AppContext  # noqa: E402
from seito.store import Mode  # noqa: E402
from seito.words import Word, WordList  # noqa: E402

UIS = ("gtk", "qt")
THEMES = ("light", "dark")
README_IMAGES = (
    "gtk-dark-session.gif",
    "gtk-dark-words.png",
    "gtk-dark-progress.png",
    "qt-dark-wrong.png",
)
# With this seed the demo session opens on 歩く and 飛ぶ: kanji with
# their readings, and a believable mix-up (飛行機 for 飛ぶ).
SESSION_SEED = 1
# The demo's "now": its history ends the day before.
SHOT_TIME = datetime(2026, 10, 6, 19, 30)
SETTLE_MS = 450
TYPING_MS = 160
# Long enough to read the whole answer before it is submitted.
TYPED_MS = 600
# Qt on a bare X server has no dark theme to follow, so dark mode gets a
# palette close to what a dark desktop theme hands Qt.
DARK_PALETTE = {
    "Window": "#323232",
    "WindowText": "#ffffff",
    "Base": "#2d2d2d",
    "AlternateBase": "#383838",
    "Text": "#ffffff",
    "Button": "#3a3a3a",
    "ButtonText": "#ffffff",
    "Highlight": "#3584e4",
    "HighlightedText": "#ffffff",
    "PlaceholderText": "#9b9b9b",
}
# Without these, disabled text in the palette above would look enabled.
DARK_DISABLED = {
    "WindowText": "#8f8f8f",
    "Text": "#8f8f8f",
    "ButtonText": "#8f8f8f",
}


def wrong_answer(words: WordList, word: Word) -> str:
    """A mistake a learner might make for `word`.

    A shorter word hidden inside it (好き for 大好き) comes first, then a
    word that shares a kanji with it, then the next word in the list.
    """
    wrong = [
        other for other in words
        if other.id != word.id and words.match(word, other.kana) is None
    ]
    kanji = {ch for ch in word.japanese if ch not in word.kana}
    for fits in (
        lambda other: other.japanese in word.japanese,
        lambda other: bool(kanji & set(other.japanese)),
        lambda other: other.id > word.id,
    ):
        for other in wrong:
            if fits(other):
                return other.kana
    return wrong[0].kana


class Recorder:
    """Saves the screenshots and the animation of one set."""

    def __init__(
        self, out: Path, prefix: str, keep: Collection[str] | None,
    ) -> None:
        self.out = out
        self.prefix = prefix
        self.keep = keep
        self.frames: list[tuple[Image.Image, int]] = []

    def _path(self, name: str) -> Path | None:
        """Where to save `name`, or None if it isn't wanted."""
        filename = f"{self.prefix}-{name}"
        if self.keep is not None and filename not in self.keep:
            return None
        self.out.mkdir(parents=True, exist_ok=True)
        return self.out / filename

    def save(self, image: Image.Image, scene: str) -> None:
        path = self._path(f"{scene}.png")
        if path is not None:
            image.convert("RGB").save(path, optimize=True)
            print(f"{path}  {image.width}x{image.height}")

    def frame(self, image: Image.Image, duration_ms: int) -> None:
        self.frames.append((image.convert("RGB"), duration_ms))

    def write_gif(self) -> None:
        path = self._path("session.gif")
        if path is None or not self.frames:
            return
        # One palette for every frame. With a palette per frame the same
        # gray comes out a shade off from frame to frame and shows as boxes.
        width, height = self.frames[0][0].size
        sheet = Image.new("RGB", (width, height * len(self.frames)))
        for index, (image, _) in enumerate(self.frames):
            sheet.paste(image, (0, height * index))
        # Median cut gives the few red pixels of "Wrong" no red at all.
        palette = sheet.quantize(
            colors=256, method=Image.Quantize.MAXCOVERAGE,
        )
        images = [
            image.quantize(palette=palette, dither=Image.Dither.NONE)
            for image, _ in self.frames
        ]
        images[0].save(
            path,
            save_all=True,
            append_images=images[1:],
            duration=[duration for _, duration in self.frames],
            loop=0,
            optimize=True,
        )
        print(f"{path}  {path.stat().st_size // 1024} KB")


class Driver(abc.ABC):
    """The few actions the scenario needs, for one toolkit."""

    def __init__(self, ctx: AppContext, dark: bool) -> None:
        self.ctx = ctx
        self.dark = dark
        self.failed = False

    @abc.abstractmethod
    def prepare(self) -> None:
        """Set the theme. Runs before the app builds its window."""

    @abc.abstractmethod
    def later(self, delay_ms: int, callback: Callable[[], None]) -> None:
        """Call `callback` from the main loop after `delay_ms`."""

    @abc.abstractmethod
    def capture(self, dialog: bool = False) -> Image.Image:
        """The main window, or with `dialog` the dialog in front of it."""

    @abc.abstractmethod
    def opened_size(self) -> tuple[int, int]:
        """The main window's size as opened, any frame included."""

    @abc.abstractmethod
    def start(self) -> None: ...

    @abc.abstractmethod
    def type(self, text: str) -> None: ...

    @abc.abstractmethod
    def submit(self) -> None: ...

    @abc.abstractmethod
    def open_progress(self) -> None: ...

    @abc.abstractmethod
    def open_words(self) -> None: ...

    @abc.abstractmethod
    def close_dialog(self) -> None: ...

    @abc.abstractmethod
    def back_to_start(self) -> None: ...

    @abc.abstractmethod
    def choose_range(self, start: str, end: str) -> None: ...

    @abc.abstractmethod
    def quit(self) -> None: ...


def scenario(
    driver: Driver, record: Recorder, size: tuple[int, int] | None = None,
) -> Iterator[int]:
    """Walk one session through every screen. Yields pauses in ms."""
    ctx = driver.ctx

    def shoot(scene: str, hold_ms: int = 0, dialog: bool = False) -> None:
        """Save a screenshot, and with `hold_ms` add it to the animation."""
        image = driver.capture(dialog)
        record.save(image, scene)
        if hold_ms:
            record.frame(image, hold_ms)

    def type_out(text: str) -> Iterator[int]:
        for end in range(1, len(text) + 1):
            driver.type(text[:end])
            yield TYPING_MS
            hold = TYPED_MS if end == len(text) else TYPING_MS
            record.frame(driver.capture(), hold)

    yield SETTLE_MS
    if size is not None and (opened := driver.opened_size()) != size:
        raise RuntimeError(
            "the window opened at {}x{}, not {}x{}: the screen has to be "
            "larger than the window".format(*opened, *size),
        )
    shoot("start", 1800)
    driver.start()
    yield SETTLE_MS
    session = ctx.active_session
    if session is None or session.current is None:
        raise RuntimeError("the demo session did not start")
    shoot("study", 1000)

    yield from type_out(session.current.kana)
    driver.submit()
    yield SETTLE_MS
    shoot("correct", 1800)

    yield from type_out(wrong_answer(ctx.words, session.current))
    driver.submit()
    yield SETTLE_MS
    shoot("wrong", 2600)

    while (word := session.current) is not None:
        driver.type(word.kana)
        driver.submit()
        yield 30
    yield SETTLE_MS
    shoot("results", 2600)

    driver.open_progress()
    yield SETTLE_MS * 2
    shoot("progress", dialog=True)
    driver.close_dialog()
    yield SETTLE_MS
    driver.open_words()
    yield SETTLE_MS * 2
    shoot("words", dialog=True)
    driver.close_dialog()
    yield SETTLE_MS
    driver.back_to_start()
    yield SETTLE_MS

    driver.choose_range("50", "10")
    driver.start()
    yield SETTLE_MS
    shoot("error", dialog=True)
    driver.close_dialog()
    yield SETTLE_MS


def drive(
    driver: Driver, record: Recorder, size: tuple[int, int] | None = None,
) -> None:
    """Run the scenario on the toolkit's main loop, then close the app."""
    steps = scenario(driver, record, size)

    def step() -> None:
        try:
            delay = next(steps)
        except StopIteration:
            driver.quit()
            return
        except Exception:
            traceback.print_exc()
            driver.failed = True
            driver.quit()
            return
        driver.later(delay, step)

    driver.later(SETTLE_MS, step)


class GtkDriver(Driver):
    def __init__(self, ctx: AppContext, dark: bool) -> None:
        super().__init__(ctx, dark)
        from gi.repository import Adw, Gio, GLib, Graphene, Gtk

        self.Adw, self.Gio, self.GLib = Adw, Gio, GLib
        self.Graphene, self.Gtk = Graphene, Gtk

    def prepare(self) -> None:
        Adw = self.Adw
        Adw.init()
        # A blinking caret and half-run transitions would make each run's
        # frames differ.
        settings = self.Gtk.Settings.get_default()
        settings.props.gtk_cursor_blink = False
        settings.props.gtk_enable_animations = False
        if os.environ.get("SEITO_SHOT_FONT"):
            settings.props.gtk_font_name = os.environ["SEITO_SHOT_FONT"]
        Adw.StyleManager.get_default().set_color_scheme(
            Adw.ColorScheme.FORCE_DARK if self.dark
            else Adw.ColorScheme.FORCE_LIGHT
        )

    @property
    def window(self) -> Any:
        return self.Gio.Application.get_default().get_active_window()

    def later(self, delay_ms: int, callback: Callable[[], None]) -> None:
        def once() -> bool:
            callback()
            return False

        self.GLib.timeout_add(delay_ms, once)

    def capture(self, dialog: bool = False) -> Image.Image:
        # libadwaita draws its dialogs inside the window, so the window
        # holds them either way.
        window = self.window
        paintable = self.Gtk.WidgetPaintable(widget=window)
        width = paintable.get_intrinsic_width()
        height = paintable.get_intrinsic_height()
        snapshot = self.Gtk.Snapshot()
        paintable.snapshot(snapshot, width, height)
        texture = window.get_renderer().render_texture(
            snapshot.to_node(),
            self.Graphene.Rect().init(0, 0, width, height),
        )
        image = Image.open(io.BytesIO(texture.save_to_png_bytes().get_data()))
        # Without a compositor GTK frames the window with a resize border
        # outside its content box. Keep the content box only.
        _, frame = window.compute_bounds(window)
        left, top = round(-frame.get_x()), round(-frame.get_y())
        return image.crop((
            left, top, left + window.get_width(), top + window.get_height(),
        ))

    def opened_size(self) -> tuple[int, int]:
        surface = self.window.get_surface()
        return surface.get_width(), surface.get_height()

    def start(self) -> None:
        self.window.start_button.emit("clicked")

    def type(self, text: str) -> None:
        entry = self.window.answer_entry
        entry.set_text(text)
        entry.set_position(-1)

    def submit(self) -> None:
        self.window.answer_entry.emit("activate")

    def open_progress(self) -> None:
        self.window.progress_button.emit("clicked")

    def open_words(self) -> None:
        self.window.words_button.emit("clicked")

    def close_dialog(self) -> None:
        dialog = self.window.get_visible_dialog()
        if dialog is not None:
            dialog.close()

    def back_to_start(self) -> None:
        self.window.continue_button.emit("clicked")

    def choose_range(self, start: str, end: str) -> None:
        window = self.window
        window.mode_checks[Mode.RANGE].set_active(True)
        window.from_entry.set_text(start)
        window.to_entry.set_text(end)

    def quit(self) -> None:
        window = self.window
        if window is not None:
            window.close()


class QtDriver(Driver):
    def __init__(self, ctx: AppContext, dark: bool) -> None:
        super().__init__(ctx, dark)
        from PySide6.QtCore import QBuffer, QIODevice, Qt, QTimer
        from PySide6.QtGui import QColor, QCursor, QPalette
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication

        from seito import ui_qt

        self.QBuffer, self.QIODevice = QBuffer, QIODevice
        self.Qt, self.QTimer, self.QTest = Qt, QTimer, QTest
        self.QColor, self.QCursor, self.QPalette = QColor, QCursor, QPalette
        self.QApplication = QApplication
        self.ui_qt = ui_qt

    def prepare(self) -> None:
        # The app reuses a QApplication that already exists, so the palette
        # is in place before its window is built.
        app = self.QApplication.instance() or self.QApplication(self.ctx.argv)
        if self.dark:
            palette = self.QPalette()
            roles = self.QPalette.ColorRole
            for role, color in DARK_PALETTE.items():
                palette.setColor(getattr(roles, role), self.QColor(color))
            for role, color in DARK_DISABLED.items():
                palette.setColor(
                    self.QPalette.ColorGroup.Disabled, getattr(roles, role),
                    self.QColor(color),
                )
            app.setPalette(palette)

    @property
    def window(self) -> Any:
        for widget in self.QApplication.topLevelWidgets():
            if isinstance(widget, self.ui_qt.MainWindow):
                return widget
        return None

    def later(self, delay_ms: int, callback: Callable[[], None]) -> None:
        self.QTimer.singleShot(delay_ms, callback)

    def capture(self, dialog: bool = False) -> Image.Image:
        window = self.window
        # Park the pointer in a corner so nothing shows a hover state.
        screen = window.screen().geometry()
        self.QCursor.setPos(screen.right(), screen.bottom())
        widget = window
        if dialog:
            widget = (
                window.message or window.progress_dialog
                or window.words_dialog or window
            )
        buffer = self.QBuffer()
        buffer.open(self.QIODevice.OpenModeFlag.WriteOnly)
        widget.grab().save(buffer, "PNG")
        return Image.open(io.BytesIO(bytes(buffer.data())))

    def opened_size(self) -> tuple[int, int]:
        window = self.window
        return window.width(), window.height()

    def start(self) -> None:
        self.window.start_page.start_button.click()

    def type(self, text: str) -> None:
        self.window.study_page.answer_edit.setText(text)

    def submit(self) -> None:
        self.QTest.keyClick(
            self.window.study_page.answer_edit, self.Qt.Key.Key_Return,
        )

    def open_progress(self) -> None:
        self.window.progress_button.click()

    def open_words(self) -> None:
        self.window.words_button.click()

    def close_dialog(self) -> None:
        window = self.window
        dialog = window.message or window.progress_dialog or window.words_dialog
        if dialog is not None:
            dialog.reject()

    def back_to_start(self) -> None:
        self.window.results_page.continue_button.click()

    def choose_range(self, start: str, end: str) -> None:
        page = self.window.start_page
        page.mode_buttons[Mode.RANGE].setChecked(True)
        page.from_edit.setText(start)
        page.to_edit.setText(end)

    def quit(self) -> None:
        window = self.window
        if window is not None:
            window.close()


def seed_sessions(seed: int) -> None:
    """Make the session order repeatable, so a rerun shows the same words."""
    start_session = seito_app.start_session

    def start(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("rng", random.Random(seed))
        return start_session(*args, **kwargs)

    seito_app.start_session = start


def take(
    ui: str, theme: str, out: Path, keep: Collection[str] | None,
    size: tuple[int, int] | None = None,
) -> int:
    """Take one set in this process and return the exit code."""
    seed_sessions(SESSION_SEED)
    record = Recorder(out, f"{ui}-{theme}", keep)
    module = importlib.import_module(f"seito.ui_{ui}")
    if size is not None:
        set_window_size(ui, module, size)
    run_ui = module.run
    drivers: list[Driver] = []

    def run(ctx: AppContext) -> int:
        driver = (GtkDriver if ui == "gtk" else QtDriver)(ctx, theme == "dark")
        drivers.append(driver)
        driver.prepare()
        drive(driver, record, size)
        return run_ui(ctx)

    module.run = run
    with tempfile.TemporaryDirectory(prefix="seito-demo-") as folder:
        status = seito_app.run_ui(
            ui, WordList.load(), Path(folder),
            demo=True, clock=lambda: SHOT_TIME,
        )
    if status or not drivers or drivers[0].failed:
        return status or 1
    if not record.frames:
        print(f"{ui} {theme}: the window never came up", file=sys.stderr)
        return 1
    record.write_gif()
    return 0


def set_window_size(ui: str, module: Any, size: tuple[int, int]) -> None:
    """Open the toolkit's window at `size` instead of its default."""
    if ui == "gtk":
        module.DEFAULT_SIZE = size
    else:
        from PySide6.QtCore import QSize

        module.WINDOW_SIZE = QSize(*size)


def window_size(text: str) -> tuple[int, int]:
    """A WxH argument as (width, height)."""
    try:
        width, height = (int(part) for part in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not WxH: {text}") from None
    if width <= 0 or height <= 0:
        raise argparse.ArgumentTypeError(f"not a window size: {text}")
    return width, height


def on_wayland_desktop() -> bool:
    """True if DISPLAY is the X server of a Wayland session (Xwayland)."""
    library = ctypes.util.find_library("X11")
    if library is None:
        return False
    x11 = ctypes.CDLL(library)
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XQueryExtension.argtypes = [ctypes.c_void_p, ctypes.c_char_p] + [
        ctypes.POINTER(ctypes.c_int)
    ] * 3
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    display = x11.XOpenDisplay(None)
    if not display:
        return False
    codes = [ctypes.c_int() for _ in range(3)]
    found = x11.XQueryExtension(
        display, b"XWAYLAND", *(ctypes.byref(code) for code in codes),
    )
    x11.XCloseDisplay(display)
    return bool(found)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Take the README screenshots from the demo.",
    )
    parser.add_argument("--ui", choices=UIS, help="only this toolkit")
    parser.add_argument("--theme", choices=THEMES, help="only this theme")
    parser.add_argument(
        "--out", type=Path, metavar="DIR",
        help="save every screen into DIR instead of the README images",
    )
    parser.add_argument(
        "--size", type=window_size, metavar="WxH",
        help="open the window at this size instead of the default",
    )
    args = parser.parse_args()
    # Both toolkits would rather open a Wayland window when they can, and
    # that would land on the desktop instead of the virtual display.
    os.environ.pop("WAYLAND_DISPLAY", None)
    os.environ["GDK_BACKEND"] = "x11"
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    # Without the desktop's Qt settings (qt6ct and the like), whose palette
    # and fonts would otherwise decide the look.
    os.environ.pop("QT_QPA_PLATFORMTHEME", None)
    os.environ.pop("QT_STYLE_OVERRIDE", None)
    # Off the desktop's message bus: a demo window already open there would
    # be handed the run, and nothing would be saved.
    os.environ["DBUS_SESSION_BUS_ADDRESS"] = (
        "unix:path=/nonexistent/seito-screenshots"
    )
    if not os.environ.get("DISPLAY"):
        parser.error("needs an X display, for example from xvfb-run")
    if on_wayland_desktop():
        parser.error("DISPLAY is a desktop session; run it under xvfb-run")
    out = args.out.resolve() if args.out else REPO / "images"
    keep = None if args.out else README_IMAGES

    if args.ui and args.theme:
        return take(args.ui, args.theme, out, keep, args.size)

    sets = [
        (ui, theme)
        for ui, theme in itertools.product(UIS, THEMES)
        if args.ui in (None, ui) and args.theme in (None, theme)
        and (keep is None or any(
            name.startswith(f"{ui}-{theme}-") for name in keep
        ))
    ]
    status = 0
    for ui, theme in sets:
        command = [sys.executable, __file__, "--ui", ui, "--theme", theme]
        if args.out:
            command += ["--out", str(out)]
        if args.size:
            command += ["--size", "x".join(map(str, args.size))]
        status = subprocess.run(command, check=False).returncode or status
    return status


if __name__ == "__main__":
    raise SystemExit(main())

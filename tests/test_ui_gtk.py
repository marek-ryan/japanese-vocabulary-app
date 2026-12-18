"""The GTK front end, driven with real X input events.

Run under Xvfb:

    xvfb-run -a -s "-screen 0 1400x1000x24" env GDK_BACKEND=x11 \\
        pytest tests/test_ui_gtk.py

Clicks and key presses go through XTest, as from a real mouse and
keyboard, and the conftest fixture fails a test on any exception that
reaches sys.excepthook. Set SEITO_SHOTS to a folder to also save a
screenshot of every screen in the light and the dark theme.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
import types
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest

if os.environ.get("GDK_BACKEND") != "x11" or not os.environ.get("DISPLAY"):
    pytest.skip(
        "needs an X server such as Xvfb and GDK_BACKEND=x11",
        allow_module_level=True,
    )

_libx11 = ctypes.util.find_library("X11")
_libxtst = ctypes.util.find_library("Xtst")
if not _libx11 or not _libxtst:
    pytest.skip("needs libX11 and libXtst", allow_module_level=True)

# The tests make their own windows. Keep them off the desktop session's
# message bus, so a running Seito is never handed one of them, and use
# GTK's own input method so the input method test works the same anywhere.
os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent/seito-tests"
os.environ["GTK_A11Y"] = "none"
os.environ["GTK_IM_MODULE"] = "simple"

from seito.app import gtk_available  # noqa: E402

if not gtk_available():
    pytest.skip(
        "needs PyGObject with GTK 4.12 and libadwaita 1.5 or newer",
        allow_module_level=True,
    )

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GdkX11", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Pango", "1.0")
from gi.repository import (  # noqa: E402
    Adw,
    Gdk,
    GdkX11,
    Gio,
    GLib,
    Graphene,
    Gtk,
    Pango,
)

from seito import theme, ui_gtk  # noqa: E402
from seito.labels import (  # noqa: E402
    MAX_ANSWER_LENGTH,
    MAX_SLOTS,
    session_slots,
    word_sort_keys,
)
from seito.paths import DB_NAME  # noqa: E402
from seito.session import (  # noqa: E402
    MAX_LENGTH,
    Countdown,
    Settings,
    Show,
    Status,
    TimerLevel,
    difficult_rows,
    word_row_matches,
)
from seito.srs import Progress  # noqa: E402
from seito.store import Mode, Store, StoreError  # noqa: E402
from seito.words import Word  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
SHOTS = os.environ.get("SEITO_SHOTS")

pytestmark = [
    # GTK 4.18 deprecates its X11 backend, which these tests drive on
    # purpose, and PyGObject trips over asyncio deprecations on 3.14.
    pytest.mark.filterwarnings("ignore:.*get_xid is deprecated"),
    pytest.mark.filterwarnings("ignore::DeprecationWarning:gi.events"),
]


# ----------------------------------------------------------------------
# Real input through XTest
# ----------------------------------------------------------------------


class XInput:
    """Pointer and keyboard events sent the way a real device sends them."""

    def __init__(self) -> None:
        x11 = ctypes.CDLL(_libx11)
        xtst = ctypes.CDLL(_libxtst)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XDefaultRootWindow.restype = ctypes.c_ulong
        x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XQueryExtension.argtypes = [ctypes.c_void_p, ctypes.c_char_p] + [
            ctypes.POINTER(ctypes.c_int)
        ] * 3
        x11.XTranslateCoordinates.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong),
        ]
        x11.XSetInputFocus.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong,
        ]
        x11.XDisplayKeycodes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ]
        x11.XGetKeyboardMapping.restype = ctypes.POINTER(ctypes.c_ulong)
        x11.XGetKeyboardMapping.argtypes = [
            ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int,
            ctypes.POINTER(ctypes.c_int),
        ]
        x11.XChangeKeyboardMapping.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_int,
        ]
        xtst.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_ulong,
        ]
        xtst.XTestFakeButtonEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong,
        ]
        xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong,
        ]
        self.x11 = x11
        self.xtst = xtst
        self.display = x11.XOpenDisplay(None)
        if not self.display:
            raise RuntimeError("can't open the X display")
        self.root = x11.XDefaultRootWindow(self.display)
        self.spare = self._spare_keycode()

    def has_extension(self, name: str) -> bool:
        codes = [ctypes.c_int() for _ in range(3)]
        return bool(self.x11.XQueryExtension(
            self.display, name.encode(), *(ctypes.byref(c) for c in codes),
        ))

    def _spare_keycode(self) -> int:
        """A keycode with no symbols, for typing characters off the keymap."""
        low, high = ctypes.c_int(), ctypes.c_int()
        self.x11.XDisplayKeycodes(
            self.display, ctypes.byref(low), ctypes.byref(high),
        )
        per = ctypes.c_int()
        count = high.value - low.value + 1
        syms = self.x11.XGetKeyboardMapping(
            self.display, low.value, count, ctypes.byref(per),
        )
        for index in range(count - 1, -1, -1):
            row = syms[index * per.value:(index + 1) * per.value]
            if not any(row):
                return low.value + index
        return high.value

    def sync(self) -> None:
        self.x11.XSync(self.display, 0)

    def to_root(self, xid: int, x: float, y: float) -> tuple[int, int]:
        rx, ry, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        self.x11.XTranslateCoordinates(
            self.display, xid, self.root, int(x), int(y),
            ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child),
        )
        return rx.value, ry.value

    def focus(self, xid: int) -> None:
        self.x11.XSetInputFocus(self.display, xid, 1, 0)
        self.sync()

    def move(self, x: int, y: int) -> None:
        self.xtst.XTestFakeMotionEvent(self.display, -1, x, y, 0)
        self.sync()

    def click_at(self, x: int, y: int) -> None:
        # Arrive in two motions, as a real pointer does. After a popover
        # closes, GTK 4.14 sends a click that follows a single motion to
        # the closed popover.
        self.move(x - 1, y)
        pump(0.05)
        self.move(x, y)
        pump(0.05)
        self.click_here()

    def click_here(self) -> None:
        """Click where the pointer is, without moving it first."""
        self.xtst.XTestFakeButtonEvent(self.display, 1, 1, 0)
        self.sync()
        pump(0.05)
        self.xtst.XTestFakeButtonEvent(self.display, 1, 0, 0)
        self.sync()

    def wheel_at(self, x: int, y: int, notches: int) -> None:
        """Turn the wheel at a point, down for positive `notches`."""
        self.move(x, y)
        pump(0.05)
        button = 5 if notches > 0 else 4
        for _ in range(abs(notches)):
            self.xtst.XTestFakeButtonEvent(self.display, button, 1, 0)
            self.xtst.XTestFakeButtonEvent(self.display, button, 0, 0)
            self.sync()
            pump(0.05)

    def _keycode(self, keysym: int) -> int:
        code = self.x11.XKeysymToKeycode(self.display, keysym)
        if code:
            return code
        mapping = (ctypes.c_ulong * 1)(keysym)
        self.x11.XChangeKeyboardMapping(
            self.display, self.spare, 1, mapping, 1,
        )
        self.sync()
        # Let GTK read the new keymap before the key arrives.
        pump(0.1)
        return self.spare

    def key(self, name: str, *modifiers: str, settle: float = 0.15) -> None:
        """Press and release a key by its X keysym name, e.g. "Return"."""
        self.tap(self.x11.XStringToKeysym(name.encode()), modifiers)
        pump(settle)

    def tap(self, keysym: int, modifiers: tuple[str, ...] = ()) -> None:
        held = [
            self.x11.XKeysymToKeycode(
                self.display, self.x11.XStringToKeysym(name.encode()),
            )
            for name in modifiers
        ]
        code = self._keycode(keysym)
        for modifier in held:
            self.xtst.XTestFakeKeyEvent(self.display, modifier, 1, 0)
        self.xtst.XTestFakeKeyEvent(self.display, code, 1, 0)
        self.xtst.XTestFakeKeyEvent(self.display, code, 0, 0)
        for modifier in reversed(held):
            self.xtst.XTestFakeKeyEvent(self.display, modifier, 0, 0)
        self.sync()

    def type_text(self, text: str) -> None:
        """Type characters as key presses, without an input method."""
        for char in text:
            if char.isascii() and char.isalnum():
                keysym = self.x11.XStringToKeysym(char.encode())
            else:
                keysym = 0x01000000 | ord(char)
            self.tap(keysym)
            pump(0.05)

    def compose(self, text: str, finish: str = "Return") -> None:
        """Enter text through GTK's input method, one code point at a time.

        Ctrl+Shift+U starts a preedit that the input method commits on
        Space or Enter, much like a Japanese input method's conversion.
        """
        for char in text:
            self.key("u", "Control_L", "Shift_L", settle=0.05)
            for digit in f"{ord(char):x}":
                self.key(digit, settle=0.05)
            self.key(finish, settle=0.1)


def pump(seconds: float = 0.0) -> None:
    """Run the GLib main loop for a while."""
    context = GLib.MainContext.default()
    end = time.monotonic() + seconds
    while True:
        while context.pending():
            context.iteration(False)
        if time.monotonic() >= end:
            return
        time.sleep(0.01)


def wait_until(
    condition: Callable[[], object], timeout: float = 3.0, what: str = "",
) -> None:
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            pytest.fail(f"timed out waiting for {what or condition}")
        pump(0.02)


def children(widget: Gtk.Widget) -> list[Gtk.Widget]:
    found = []
    child = widget.get_first_child()
    while child is not None:
        found.append(child)
        child = child.get_next_sibling()
    return found


def walk(widget: Gtk.Widget) -> Iterator[Gtk.Widget]:
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def find(root: Gtk.Widget, kind: type, test=lambda widget: True) -> list:
    return [w for w in walk(root) if isinstance(w, kind) and test(w)]


def bounds_in(widget: Gtk.Widget, target: Gtk.Widget) -> Graphene.Rect:
    """Where a widget is drawn, in `target`'s coordinates."""
    found, bounds = widget.compute_bounds(target)
    assert found, f"{widget} is not drawn in {target}"
    return bounds


def same_height(first: int, second: int) -> bool:
    """Equal, but for the pixel or two that text in another font than
    Adwaita Sans adds to a card."""
    return abs(first - second) <= 2


def enclosing(widget: Gtk.Widget, css_class: str) -> Gtk.Widget:
    """The nearest widget with a style class, `widget` or one around it."""
    holder = widget
    while not holder.has_css_class(css_class):
        holder = holder.get_parent()
        assert holder is not None, f"nothing with {css_class!r} around"
    return holder


def hex_color(rgba: Gdk.RGBA) -> str:
    return "#" + "".join(
        f"{round(channel * 255):02x}"
        for channel in (rgba.red, rgba.green, rgba.blue)
    )


def pixel(widget: Gtk.Widget, x: int, y: int) -> str:
    """The color a widget paints at a point, as #rrggbb."""
    width, height = widget.get_width(), widget.get_height()
    snapshot = Gtk.Snapshot()
    Gtk.WidgetPaintable(widget=widget).snapshot(snapshot, width, height)
    viewport = Graphene.Rect().init(0, 0, width, height)
    texture = widget.get_native().get_renderer().render_texture(
        snapshot.to_node(), viewport,
    )
    downloader = Gdk.TextureDownloader.new(texture)
    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
    data, stride = downloader.download_bytes()
    offset = y * stride + x * 4
    red, green, blue = data.get_data()[offset:offset + 3]
    return f"#{red:02x}{green:02x}{blue:02x}"


def has_focus(widget: Gtk.Widget) -> bool:
    """True if the widget or a part of it, like an entry's text, has focus."""
    focus = widget.get_root().get_focus()
    return focus is not None and (focus is widget or focus.is_ancestor(widget))


def label_of(check: Gtk.CheckButton) -> Gtk.Label:
    return find(check, Gtk.Label)[0]


def button(root: Gtk.Widget, label: str) -> Gtk.Button:
    found = find(root, Gtk.Button, lambda b: b.get_label() == label)
    assert found, f"no {label!r} button"
    return found[0]


XINPUT = XInput()
if XINPUT.has_extension("XWAYLAND"):
    pytest.skip(
        "refusing to open windows and move the pointer on a desktop session",
        allow_module_level=True,
    )


@pytest.fixture(scope="module")
def xinput() -> XInput:
    return XINPUT


@pytest.fixture(scope="module")
def app() -> Adw.Application:
    application = Adw.Application(
        application_id="io.github.marek_ryan.Seito.Tests",
        flags=Gio.ApplicationFlags.NON_UNIQUE,
    )
    application.register(None)
    return application


@pytest.fixture(autouse=True)
def light_theme(app: Adw.Application) -> Iterator[None]:
    manager = Adw.StyleManager.get_default()
    manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    yield
    manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)


class Driver:
    """Clicks and keys aimed at one Seito window."""

    def __init__(self, window: ui_gtk.SeitoWindow, xinput: XInput) -> None:
        self.window = window
        self.x = xinput

    @property
    def xid(self) -> int:
        return GdkX11.X11Surface.get_xid(self.window.get_surface())

    def center(self, widget: Gtk.Widget) -> Graphene.Point | None:
        """The widget's center in window coordinates, if a click lands on it.

        None while the widget is unmapped, or while something else would
        take the click at that spot, such as a dialog's backdrop or a
        layout that has not settled yet.
        """
        if not widget.get_mapped():
            return None
        native = widget.get_native()
        local = Graphene.Point()
        local.x = widget.get_width() / 2
        local.y = widget.get_height() / 2
        ok, point = widget.compute_point(native, local)
        if not ok:
            return None
        picked = native.pick(point.x, point.y, Gtk.PickFlags.DEFAULT)
        if picked is widget or (
            picked is not None and picked.is_ancestor(widget)
        ):
            return point
        return None

    def on_screen(self, widget: Gtk.Widget) -> tuple[int, int]:
        """The widget's center on the screen, once a click lands on it."""
        wait_until(
            lambda: self.center(widget) is not None,
            what=f"{widget} to take clicks",
        )
        native = widget.get_native()
        point = self.center(widget)
        dx, dy = native.get_surface_transform()
        xid = GdkX11.X11Surface.get_xid(native.get_surface())
        return self.x.to_root(xid, point.x + dx, point.y + dy)

    def click(self, widget: Gtk.Widget, settle: float = 0.25) -> None:
        self.x.click_at(*self.on_screen(widget))
        pump(settle)

    def wheel(self, widget: Gtk.Widget, notches: int) -> None:
        self.x.wheel_at(*self.on_screen(widget), notches)
        pump(0.3)

    def click_text(self, check: Gtk.CheckButton) -> None:
        """Click the words of a check button, not its box."""
        self.click(label_of(check))

    def key(self, name: str, *modifiers: str) -> None:
        self.x.key(name, *modifiers)

    def fill(self, entry: Gtk.Entry, text: str) -> None:
        """Click into an entry, select what is there and type over it."""
        self.click(entry)
        self.key("a", "Control_L")
        self.x.type_text(text)
        pump(0.1)

    def choose(self, dropdown: Gtk.DropDown, choice: str) -> None:
        """Open a drop-down and click one of its choices."""

        def item() -> Gtk.Label | None:
            found = find(
                dropdown, Gtk.Label,
                lambda label: label.get_label() == choice
                and label.get_ancestor(Gtk.Popover) is not None
                and label.get_mapped(),
            )
            return found[0] if found else None

        self.click(dropdown)
        wait_until(item, what=f"{choice!r} in the drop-down")
        self.click(item())
        wait_until(
            lambda: dropdown.get_selected_item().get_string() == choice,
            what=f"{choice!r} to be picked",
        )

    def answer(self, text: str, key: str = "Return") -> None:
        entry = self.window.answer_entry
        entry.grab_focus()
        entry.set_text(text)
        entry.set_position(-1)
        self.key(key)

    def dialog(self) -> Adw.Dialog | None:
        return self.window.get_visible_dialog()

    def wait_for_dialog(self, kind: type = Adw.Dialog) -> Adw.Dialog:
        wait_until(
            lambda: isinstance(self.dialog(), kind), what=f"a {kind.__name__}",
        )
        pump(0.3)
        return self.dialog()

    def wait_for_no_dialog(self) -> None:
        wait_until(lambda: self.dialog() is None, what="the dialog to close")
        pump(0.2)

    def page(self) -> str:
        return self.window.stack.get_visible_child_name()

    def wait_for_page(self, name: str) -> None:
        wait_until(lambda: self.page() == name, what=f"the {name} page")
        pump(0.2)

    def start_range(self, first: int | str, last: int | str) -> None:
        self.click_text(self.window.mode_checks[Mode.RANGE])
        self.fill(self.window.from_entry, str(first))
        self.fill(self.window.to_entry, str(last))
        self.click(self.window.start_button)
        self.wait_for_page("study")

    def shot(self, name: str) -> None:
        """Save the window to SEITO_SHOTS, when it is set."""
        if not SHOTS:
            return
        screen = screen_size()
        # Park the pointer off the window so no hover or tooltip shows.
        self.x.move(screen[0] - 1, screen[1] - 1)
        pump(0.4)
        folder = Path(SHOTS)
        folder.mkdir(parents=True, exist_ok=True)
        dx, dy = self.window.get_surface_transform()
        left, top = self.x.to_root(self.xid, dx, dy)
        width = min(self.window.get_width(), screen[0] - left)
        height = min(self.window.get_height(), screen[1] - top)
        dark = Adw.StyleManager.get_default().get_dark()
        theme = "dark" if dark else "light"
        target = folder / (
            f"gtk_{screen[0]}x{screen[1]}_{theme}_{name}.png"
        )
        subprocess.run(
            [
                "import", "-window", "root",
                "-crop", f"{width}x{height}+{left}+{top}", "+repage",
                str(target),
            ],
            check=True,
        )


def screen_size() -> tuple[int, int]:
    monitor = Gdk.Display.get_default().get_monitors().get_item(0)
    geometry = monitor.get_geometry()
    return geometry.width, geometry.height


def open_driver(
    app: Adw.Application,
    ctx,
    xinput: XInput,
    size: tuple[int, int] | None = None,
) -> Driver:
    if size is None:
        window = ui_gtk.open_window(app, ctx)
    else:
        window = ui_gtk.SeitoWindow(app, ctx)
        window.set_default_size(*size)
        window.present()
        window.refresh_start()
    wait_until(window.get_mapped, what="the window to map")
    pump(0.3)
    driver = Driver(window, xinput)
    xinput.focus(driver.xid)
    pump(0.1)
    return driver


@pytest.fixture
def ui(app, ctx, xinput) -> Iterator[Driver]:
    driver = open_driver(app, ctx, xinput)
    yield driver
    driver.window.destroy()
    pump(0.1)


@pytest.fixture
def demo_ui(app, demo_ctx, xinput) -> Iterator[Driver]:
    driver = open_driver(app, demo_ctx, xinput)
    yield driver
    driver.window.destroy()
    pump(0.1)


def word_id(words, japanese: str) -> int:
    return next(word.id for word in words if word.japanese == japanese)


# ----------------------------------------------------------------------
# Start page
# ----------------------------------------------------------------------


def test_start_page_shows_the_overview(demo_ui):
    window = demo_ui.window
    overview = window.ctx.overview()
    stats = window.start_stats
    assert stats["due"].get_label() == str(overview.due)
    assert stats["new"].get_label() == str(overview.new_today)
    assert stats["studied"].get_label() == str(overview.studied)
    assert window.studied_total.get_label() == "/ 999"
    assert window.studied_bar.get_fraction() == pytest.approx(
        overview.studied / 999,
    )
    assert window.mastered_label.get_label() == f"{overview.mastered} mastered"
    assert stats["accuracy"].get_label() == f"{overview.accuracy}%"
    labels = [check.get_label() for check in window.category_checks.values()]
    assert labels[0] == "Beginner"
    assert labels[-1] == "Expert"
    assert window.category_ranks[1].get_label() == "1-200"
    assert window.category_ranks[5].get_label() == "801-1000"
    beginner = window.category_counts[1].get_label()
    assert beginner == f"{overview.categories[0].new} new"
    assert window.title_widget.get_title() == "Seito (demo)"


def test_window_opens_at_its_default_size(ui):
    window = ui.window
    surface = window.get_surface()
    assert window.get_default_size() == (1000, 640)
    assert (surface.get_width(), surface.get_height()) == (1000, 640)
    # Start leads the numbers' column, the options fill the other.
    side = bounds_in(window.start_button, window)
    options = bounds_in(window.start_scroller, window)
    assert side.get_x() + side.get_width() < options.get_x()


def recent_rows(window: ui_gtk.SeitoWindow) -> list[list[str]]:
    """The visible recent sessions, each as the texts of its line."""
    rows = []
    for row in children(window.recent_list):
        if row.get_visible():
            rows.append([label.get_label() for label in find(row, Gtk.Label)])
    return rows


def assert_start_below_recent(window: ui_gtk.SeitoWindow) -> None:
    card = enclosing(window.recent_list, "seito-card-pad")
    recent = bounds_in(card, window)
    start = bounds_in(window.start_button, window)
    assert window.recent_list.get_height() == 30 * len(recent_rows(window))
    assert start.get_y() - (recent.get_y() + recent.get_height()) == 16
    assert start.get_width() == recent.get_width()


def test_start_page_shows_the_next_session_and_recent_ones(ui):
    window = ui.window
    tokens = theme.tokens(dark=False)
    hero = enclosing(window.start_stats["due"], "seito-hero")
    assert enclosing(window.start_stats["new"], "seito-hero") is hero
    assert window.next_label.is_ancestor(hero)
    for key in ("due", "new"):
        number = window.start_stats[key]
        assert hex_color(number.get_color()) == tokens["accent"]
    assert window.next_label.get_label() == "Next: up to 10 new"
    assert recent_rows(window) == [["No sessions yet"]]
    assert_start_below_recent(window)

    ui.click_text(window.mode_checks[Mode.RANGE])
    ui.fill(window.from_entry, "3")
    ui.fill(window.to_entry, "7")
    wait_until(
        lambda: window.next_label.get_label() == "Next: up to 5 words",
        what="the next session to follow the range",
    )
    ui.click(window.start_button)
    ui.wait_for_page("study")
    while (word := window.session.current) is not None:
        ui.answer(word.kana)
    ui.wait_for_page("results")
    ui.click(window.continue_button)
    ui.wait_for_page("start")
    finished = window.ctx.history()[0].finished
    assert recent_rows(window) == [
        [finished.strftime("%b %-d"), "Range 3-7", "100%"],
    ]
    assert_start_below_recent(window)


def test_recent_sessions_are_the_last_four_newest_first(demo_ui):
    history = demo_ui.window.ctx.history()
    assert len(history) > 4
    assert recent_rows(demo_ui.window) == [
        [
            record.finished.strftime("%b %-d"), record.mode_label,
            f"{record.percent}%",
        ]
        for record in reversed(history[-4:])
    ]


def test_start_finishes_level_with_the_options(app, demo_ctx, xinput):
    driver = open_driver(app, demo_ctx, xinput, size=(1200, 760))
    window = driver.window
    try:
        page = window.stack.get_child_by_name("start")
        for mode in (Mode.SRS, Mode.RANGE, Mode.DIFFICULT):
            if mode is Mode.SRS:
                last = window.category_checks[5].get_ancestor(Gtk.ListBoxRow)
            else:
                driver.click_text(window.mode_checks[mode])
                last = enclosing(window.scope_title, "seito-scope")
            assert last.get_mapped()
            assert_start_below_recent(window)
            start = bounds_in(window.start_button, page)
            end = bounds_in(last, page)
            bottom = start.get_y() + start.get_height()
            assert (start.get_width(), start.get_height()) == (340, 48)
            assert abs(bottom - (end.get_y() + end.get_height())) <= 2
            options = bounds_in(window.start_scroller, page)
            assert options.get_x() - (start.get_x() + start.get_width()) == 24
            assert abs(options.get_y() - (page.get_height() - bottom)) <= 2
    finally:
        window.destroy()
        pump(0.1)


def test_start_precedes_the_options_when_stacked(demo_ui):
    window = demo_ui.window
    recent = recent_rows(window)
    window.set_default_size(620, 900)
    wait_until(lambda: len(recent_rows(window)) == 3, what="panes to stack")
    window.refresh_start()
    pump(0.2)
    assert recent_rows(window) == recent[:3]
    assert_start_below_recent(window)
    start = bounds_in(window.start_button, window)
    options = bounds_in(window.start_scroller, window)
    assert options.get_y() - (start.get_y() + start.get_height()) == 24
    assert abs(start.get_width() - options.get_width()) <= 4

    window.set_default_size(1000, 640)
    wait_until(lambda: recent_rows(window) == recent, what="all four rows")


def test_stat_tiles_do_not_light_up_under_the_pointer(ui):
    # The numbers only inform: nothing around them reacts to the pointer.
    window = ui.window
    surface = theme.tokens(dark=False)["surface"]
    for key, card_class in (("due", "seito-hero"), ("studied", "seito-tile")):
        number = window.start_stats[key]
        card = enclosing(number, card_class)
        for kind in (Gtk.FlowBoxChild, Gtk.ListBoxRow, Gtk.Button):
            assert number.get_ancestor(kind) is None
        spot = (card.get_width() // 2, 4)
        assert pixel(card, *spot) == surface
        ui.x.move(*ui.on_screen(number))
        pump(0.3)
        assert pixel(card, *spot) == surface


def test_mode_radios_toggle_from_their_text(ui):
    window = ui.window
    checks = window.mode_checks
    assert checks[Mode.SRS].get_active()
    assert window.category_group.get_mapped()

    # The groups give way to what the range covers.
    ui.click_text(checks[Mode.RANGE])
    assert checks[Mode.RANGE].get_active()
    assert not checks[Mode.SRS].get_active()
    assert window.range_row.get_visible()
    assert not window.length_row.get_visible()
    assert window.scope_stack.get_visible_child_name() == "scope"
    assert not window.category_group.get_mapped()
    assert window.scope_title.get_label() == "Ranks 1-10  ·  10 words"

    ui.click_text(checks[Mode.DIFFICULT])
    assert checks[Mode.DIFFICULT].get_active()
    assert window.length_row.get_visible()
    assert not window.range_row.get_visible()
    assert "70%" in window.mode_hint.get_label()

    assert window.scope_title.get_label().startswith("Difficult words")

    ui.click_text(checks[Mode.SRS])
    assert checks[Mode.SRS].get_active()
    assert window.scope_stack.get_visible_child_name() == "groups"
    wait_until(window.category_group.get_mapped, what="the groups to show")


def test_difficult_scope_lists_what_the_session_draws_from(demo_ui):
    # A difficult word that is also due counts, as in the mode's hint.
    window = demo_ui.window
    ctx = window.ctx
    demo_ui.click_text(window.mode_checks[Mode.DIFFICULT])
    hard = difficult_rows(ctx.word_rows())
    assert len(hard) == ctx.overview().difficult
    assert any(row.status is not Status.DIFFICULT for row in hard)
    assert window.scope_title.get_label() == (
        f"Difficult words  ·  {len(hard)}"
    )
    listed = [
        children(line)[0].get_label() for line in children(window.scope_body)
    ]
    assert listed == [row.word.japanese for row in hard[:5]]


def focus_name(window: Gtk.Window) -> str | None:
    """What has the focus: a button's or an option row's label, or a type."""
    focus = window.get_focus()
    if focus is None:
        return None
    if isinstance(focus, Adw.ActionRow):
        return focus.get_title()
    if isinstance(focus, Gtk.ListBoxRow):
        return find(focus, Gtk.CheckButton)[0].get_label()
    dropdown = focus.get_ancestor(Gtk.DropDown)
    if dropdown is not None:
        return dropdown.get_tooltip_text()
    if isinstance(focus, Gtk.Button):
        return focus.get_label()
    if focus.get_ancestor(Adw.SpinRow) is not None:
        return "length"
    if focus.get_ancestor(Gtk.Entry) is not None:
        return focus.get_ancestor(Gtk.Entry).get_tooltip_text()
    return type(focus).__name__


def tab_stops(ui, count: int, *modifiers: str) -> list[str | None]:
    stops = []
    for _ in range(count):
        ui.key("Tab", *modifiers)
        pump(0.05)
        stops.append(focus_name(ui.window))
    return stops


def test_tab_goes_through_the_start_page(ui):
    # Each option is one stop, in order, and Tab never gets stuck: Start
    # leads its column, then the mode strip and the options beside it.
    window = ui.window
    window.progress_button.grab_focus()
    assert tab_stops(ui, 13) == [
        "Start", "Spaced repetition", "Word range", "Difficult words",
        "length", "Timer", "Beginner", "Elementary", "Intermediate",
        "Advanced", "Expert", "Words", "Progress",
    ]
    window.timer_row.grab_focus()
    assert tab_stops(ui, 3, "Shift_L") == [
        "length", "Difficult words", "Word range",
    ]

    ui.click_text(window.mode_checks[Mode.RANGE])
    window.progress_button.grab_focus()
    assert tab_stops(ui, 8) == [
        "Start", "Spaced repetition", "Word range", "Difficult words",
        "From", "To", "Timer", "Words",
    ]

    # The time per word is a stop only while the timer is on.
    window.timer_switch.set_active(True)
    window.progress_button.grab_focus()
    assert tab_stops(ui, 9) == [
        "Start", "Spaced repetition", "Word range", "Difficult words",
        "From", "To", "Timer", "Time per word", "Words",
    ]


def test_space_on_an_option_row_toggles_it(ui):
    window = ui.window
    check = window.category_checks[3]
    check.get_ancestor(Gtk.ListBoxRow).grab_focus()
    ui.key("space")
    pump(0.1)
    assert check.get_active()
    ui.key("space")
    pump(0.1)
    assert not check.get_active()
    # The arrows move along the mode strip, and Space picks.
    window.mode_checks[Mode.SRS].grab_focus()
    ui.key("Right")
    assert has_focus(window.mode_checks[Mode.RANGE])
    ui.key("space")
    pump(0.1)
    assert window.mode_checks[Mode.RANGE].get_active()
    assert not window.mode_checks[Mode.SRS].get_active()


def test_enter_at_launch_starts_a_session(ui):
    window = ui.window
    assert window.get_focus() is window.start_button
    ui.key("Return")
    ui.wait_for_page("study")
    assert has_focus(window.answer_entry)


def test_category_checks_toggle_from_their_text_and_box(ui):
    checks = ui.window.category_checks
    ui.click_text(checks[2])
    assert checks[2].get_active()
    ui.click_text(checks[2])
    assert not checks[2].get_active()
    box = checks[1].get_first_child()
    assert not isinstance(box, Gtk.Label)
    ui.click(box)
    assert not checks[1].get_active()
    ui.click(box)
    assert checks[1].get_active()


def test_length_buttons_and_typed_length(ui):
    row = ui.window.length_row
    assert row.get_value() == 20
    plus = find(row, Gtk.Button, lambda b: b.has_css_class("up"))[0]
    minus = find(row, Gtk.Button, lambda b: b.has_css_class("down"))[0]
    ui.click(plus)
    assert row.get_value() == 21
    ui.click(minus)
    ui.click(minus)
    assert row.get_value() == 19

    # Text that isn't a length puts the last one back rather than 1.
    text = find(row, Gtk.Text)[0]
    ui.fill(text, "abc")
    ui.key("Tab")
    assert row.get_value() == 19
    ui.fill(text, "")
    ui.key("BackSpace")
    ui.key("Tab")
    assert row.get_value() == 19
    # A length above the maximum becomes the maximum, as typed.
    ui.fill(text, "500")
    assert row.get_text() == "100"
    ui.key("Tab")
    assert row.get_value() == 100

    ui.fill(text, "3")
    ui.click(ui.window.start_button)
    ui.wait_for_page("study")
    assert ui.window.session.total == 3
    assert ui.window.ctx.settings.length == 3


def test_start_page_choices_are_kept_on_close(ui):
    window = ui.window
    ui.fill(find(window.length_row, Gtk.Text)[0], "7")
    ui.key("Tab")
    ui.click_text(window.category_checks[2])
    ui.key("q", "Control_L")
    wait_until(lambda: not window.get_visible(), what="the window to close")
    saved = Settings.from_dict(window.ctx.store.load_settings())
    assert saved.length == 7
    assert saved.categories == {1, 2}


def test_a_bad_range_on_close_keeps_the_saved_one(ui):
    window = ui.window
    ui.click_text(window.mode_checks[Mode.RANGE])
    ui.fill(window.from_entry, "abc")
    window.close()
    saved = Settings.from_dict(window.ctx.store.load_settings())
    assert saved.mode is Mode.RANGE
    assert (saved.range_start, saved.range_end) == (1, 10)


def test_closing_with_nothing_changed_writes_nothing(ui, data_dir):
    ui.window.close()
    pump(0.1)
    assert not data_dir.exists()


@pytest.mark.parametrize("fixture", ["ui", "demo_ui"])
def test_start_page_fits_without_scrolling(request, fixture):
    window = request.getfixturevalue(fixture).window
    assert window.selected_mode() is Mode.SRS
    page = window.stack.get_child_by_name("start")
    for scroller in (page, window.start_scroller):
        position = scroller.get_vadjustment()
        assert position.get_upper() <= position.get_page_size()


def test_timer_level_follows_the_switch(ui):
    window = ui.window
    switch, dropdown = window.timer_switch, window.timer_dropdown
    choices = dropdown.get_model()
    assert [choices.get_string(index) for index in range(3)] == [
        "Easy, 15 s", "Medium, 10 s", "Hard, 5 s",
    ]
    assert not switch.get_active()
    assert dropdown.get_selected_item().get_string() == "Medium, 10 s"
    assert not dropdown.get_sensitive()

    # The row's title toggles the switch, and so does Space on the row.
    title = find(
        window.timer_row, Gtk.Label,
        lambda label: label.get_label() == "Timer",
    )[0]
    ui.click(title)
    assert switch.get_active() and dropdown.get_sensitive()
    window.timer_row.grab_focus()
    ui.key("space")
    pump(0.1)
    assert not switch.get_active() and not dropdown.get_sensitive()
    ui.click(switch)
    assert switch.get_active()

    # Picking a time leaves the switch alone.
    ui.choose(dropdown, "Hard, 5 s")
    assert switch.get_active()
    ui.click(window.start_button)
    ui.wait_for_page("study")
    assert window.countdown.seconds == 5
    assert window.ctx.settings.timer_level is TimerLevel.HARD


def test_timer_choice_is_kept_on_close(app, ui):
    window = ui.window
    ui.click(window.timer_switch)
    ui.choose(window.timer_dropdown, "Easy, 15 s")
    ui.key("q", "Control_L")
    wait_until(lambda: not window.get_visible(), what="the window to close")
    saved = Settings.from_dict(window.ctx.store.load_settings())
    assert saved.timer
    assert saved.timer_level is TimerLevel.EASY

    again = ui_gtk.SeitoWindow(app, window.ctx)
    try:
        assert again.timer_switch.get_active()
        assert again.timer_dropdown.get_sensitive()
        chosen = again.timer_dropdown.get_selected_item().get_string()
        assert chosen == "Easy, 15 s"
    finally:
        again.destroy()


def test_timer_row_shows_in_every_mode(demo_ui):
    window = demo_ui.window
    window.timer_switch.set_active(True)
    for mode in (Mode.SRS, Mode.RANGE, Mode.DIFFICULT):
        demo_ui.click_text(window.mode_checks[mode])
        assert window.timer_row.get_mapped()
        demo_ui.click(window.start_button)
        demo_ui.wait_for_page("study")
        assert window.session.settings.mode is mode
        assert window.countdown is not None and window.countdown.running
        assert window.timer_bar.get_mapped()
        demo_ui.click(window.stop_button)
        demo_ui.wait_for_page("start")
        assert window.countdown is None


@pytest.mark.parametrize("field", ["from_entry", "to_entry"])
def test_enter_in_a_range_field_starts(ui, field):
    window = ui.window
    ui.click_text(window.mode_checks[Mode.RANGE])
    ui.fill(window.from_entry, "3")
    ui.fill(window.to_entry, "7")
    ui.click(getattr(window, field))
    ui.key("Return")
    ui.wait_for_page("study")
    session = window.session
    assert session.total == 5
    assert session.current.id in range(3, 8)
    assert window.title_widget.get_subtitle() == "Word range 3-7"
    assert window.ctx.settings.range_start == 3
    assert window.ctx.settings.range_end == 7


@pytest.mark.parametrize(
    ("first", "last", "message"),
    [
        ("5", "2", "From can't be larger than To."),
        ("1", "1001", "To can be at most 1000."),
        ("0", "10", "From must be at least 1."),
        ("a", "10", "From and To must be whole numbers."),
    ],
)
def test_bad_range_shows_a_message(ui, first, last, message):
    window = ui.window
    ui.click_text(window.mode_checks[Mode.RANGE])
    ui.fill(window.from_entry, first)
    ui.fill(window.to_entry, last)
    ui.click(window.start_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert dialog.get_heading() == "Can't start"
    assert dialog.get_body() == message
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()
    assert ui.page() == "start"
    assert window.session is None


def test_full_width_range_digits_are_accepted(ui):
    ui.start_range("２", "４")
    assert ui.window.session.total == 3


def test_nothing_to_study_message_and_escape(ui):
    ui.click_text(ui.window.mode_checks[Mode.DIFFICULT])
    ui.click(ui.window.start_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert "No difficult words yet" in dialog.get_body()
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert ui.page() == "start"


@pytest.mark.parametrize("opened", ["progress", "words", "alert"])
def test_ctrl_w_closes_a_dialog_and_ctrl_q_the_window(ui, opened):
    window = ui.window

    def open_dialog() -> None:
        if opened == "progress":
            ui.click(window.progress_button)
            ui.wait_for_dialog(ui_gtk.ProgressDialog)
        elif opened == "words":
            ui.click(window.words_button)
            ui.wait_for_dialog(ui_gtk.WordsDialog)
        else:
            ui.click_text(window.mode_checks[Mode.DIFFICULT])
            ui.click(window.start_button)
            ui.wait_for_dialog(Adw.AlertDialog)

    open_dialog()
    ui.key("w", "Control_L")
    ui.wait_for_no_dialog()
    assert window.get_mapped()
    open_dialog()
    ui.key("q", "Control_L")
    wait_until(lambda: not window.get_visible(), what="the window to close")


# ----------------------------------------------------------------------
# Study page
# ----------------------------------------------------------------------


def assert_no_feedback_yet(window: ui_gtk.SeitoWindow) -> None:
    """The previous-word card holds its place, with nothing in it yet."""
    assert window.feedback.get_visible()
    assert window.side_stack.get_visible_child_name() == "idle"
    assert not window.feedback_status.get_visible()


def test_answers_with_enter_and_submit(ui):
    window = ui.window
    ui.start_range(1, 3)
    session = window.session
    assert window.done_label.get_label() == "0 / 3"
    assert_no_feedback_yet(window)
    assert has_focus(window.answer_entry)

    first = session.current
    assert window.prompt_label.get_label() == first.english
    window.answer_entry.grab_focus()
    ui.x.type_text(first.kana)
    pump(0.1)
    assert window.answer_entry.get_text() == first.kana
    ui.key("Return")
    assert session.answers == 1
    assert window.feedback_status.get_label() == "Right"
    assert window.feedback_status.has_css_class("correct")
    assert window.side_stack.get_visible_child_name() == "feedback"
    assert window.feedback_values["prompt"].get_label() == first.english
    assert window.feedback_values["expected"].get_label() == first.japanese
    assert window.feedback_values["kana"].get_label() == first.kana
    assert window.feedback_values["answer"].get_label() == first.kana
    assert window.answer_entry.get_text() == ""
    second = session.current
    assert second is not None and second.id != first.id
    assert window.prompt_label.get_label() == second.english
    assert window.done_label.get_label() == "1 / 3"

    window.answer_entry.set_text("ちがう")
    ui.click(window.submit_button)
    assert session.mistakes == 1
    assert window.feedback_status.get_label() == "Wrong"
    assert window.feedback_status.has_css_class("wrong")
    assert not window.feedback_status.has_css_class("correct")
    assert window.feedback_values["expected"].get_label() == second.japanese
    assert window.feedback_values["expected"].has_css_class("seito-jp-display")
    assert window.feedback_values["answer"].get_label() == "ちがう"
    assert window.mistakes_label.get_label() == "1 mistake"

    # The missed word comes back until it is typed correctly.
    asked = [second.id]
    while (word := session.current) is not None:
        ui.answer(word.japanese)
        asked.append(word.id)
    assert asked.count(second.id) == 2
    ui.wait_for_page("results")
    assert bubble_states(window) == session_slots(window.trail, session.total)
    assert window.words_left.get_label() == "0 left"
    assert window.results_title.get_label() == "Session complete"
    values = {
        key: label.get_label() for key, label in window.result_values.items()
        if window.result_rows[key].get_visible()
    }
    assert values == {
        "words": "3", "first_try": "2", "answers": "4", "mistakes": "1",
        "percent": "75%",
    }
    assert [row.answers for row in window.ctx.history()] == [4]


def test_double_enter_grades_once(ui):
    window = ui.window
    ui.start_range(1, 5)
    session = window.session
    word = session.current
    window.answer_entry.set_text(word.kana)
    window.answer_entry.set_position(-1)
    ui.x.tap(ui.x.x11.XStringToKeysym(b"Return"))
    ui.x.tap(ui.x.x11.XStringToKeysym(b"Return"))
    pump(0.3)
    assert session.answers == 1
    assert session.done == 1
    assert session.current is not None
    assert window.prompt_label.get_label() == session.current.english
    assert window.feedback_values["prompt"].get_label() == word.english


def test_blank_answers_are_ignored(ui):
    ui.start_range(1, 2)
    session = ui.window.session
    ui.answer("")
    ui.answer("　 ")
    ui.click(ui.window.submit_button)
    assert session.answers == 0
    assert_no_feedback_yet(ui.window)


def test_extra_enters_after_the_last_word_change_nothing(ui):
    window = ui.window
    ui.start_range(1, 1)
    window.answer_entry.set_text(window.session.current.kana)
    ui.x.tap(ui.x.x11.XStringToKeysym(b"Return"))
    ui.x.tap(ui.x.x11.XStringToKeysym(b"Return"))
    pump(0.3)
    ui.key("Return")
    ui.wait_for_page("results")
    assert window.get_focus() is None
    assert ui.dialog() is None
    assert [record.answers for record in window.ctx.history()] == [1]

    # The buttons are still in reach of the keyboard.
    for _ in range(6):
        ui.key("Tab")
        if has_focus(window.continue_button):
            break
    assert has_focus(window.continue_button)
    ui.key("Return")
    ui.wait_for_page("start")


@pytest.mark.parametrize(
    ("spelling", "caption"), [("それ", "Hiragana"), ("テレビ", "Katakana")],
)
def test_kana_only_word_shows_one_labeled_spelling(ui, spelling, caption):
    window = ui.window
    rank = word_id(window.ctx.words, spelling)
    ui.start_range(rank, rank)
    ui.answer("これ")
    values, captions = window.feedback_values, window.feedback_captions
    assert values["expected"].get_label() == spelling
    assert captions["expected"].get_label() == caption
    assert captions["expected"].get_mapped()
    assert not values["kana"].get_visible()
    assert not captions["kana"].get_visible()
    assert not captions["also"].get_visible()


def test_long_spelling_wraps_without_moving_the_band(ui):
    window = ui.window
    computer = word_id(window.ctx.words, "コンピューター")
    ui.start_range(computer, computer)
    window.set_default_size(840, 760)
    wait_until(lambda: window.get_width() < 850, what="a narrower card")
    pump(0.2)
    band = window.feedback.get_parent()
    height = band.get_height()
    ui.answer("ちがう")
    spelling = window.feedback_values["expected"]
    assert spelling.get_layout().get_line_count() > 1
    assert not spelling.get_layout().is_ellipsized()
    bounds = bounds_in(spelling, window.side_stack)
    assert bounds.get_y() + bounds.get_height() <= window.side_stack.get_height()
    assert same_height(band.get_height(), height)


def test_katakana_is_accepted_and_other_words_are_listed(ui):
    window = ui.window
    words = window.ctx.words
    breakfast = word_id(words, "朝ご飯")
    ui.start_range(breakfast, breakfast)
    ui.answer("アサゴハン")
    values = window.feedback_values
    assert window.feedback_status.get_label() == "Right"
    assert values["expected"].get_label() == "朝ご飯"
    assert values["kana"].get_label() == "あさごはん"
    assert values["kana"].get_visible()
    assert values["also"].get_label() == "朝食 [ちょうしょく]"
    assert values["also"].get_visible()
    assert values["answer"].get_label() == "アサゴハン"
    assert {
        key: caption.get_label()
        for key, caption in window.feedback_captions.items()
        if caption.get_visible()
    } == {
        "prompt": "English", "expected": "Kanji", "kana": "Hiragana",
        "answer": "Your answer", "also": "Also right",
    }
    ui.wait_for_page("results")
    ui.click(window.continue_button)
    ui.wait_for_page("start")

    second_nani = [word.id for word in words if word.japanese == "何"][1]
    ui.start_range(second_nani, second_nani)
    ui.answer("ナニ")
    assert window.feedback_status.get_label() == "Right"
    ui.wait_for_page("results")


def test_other_word_for_a_shared_prompt_hides_the_asked_one(ui):
    # だれ for どなた is right, but どなた comes back, and its answer is not
    # given away.
    window = ui.window
    ui.start_range(721, 721)
    ui.answer("だれ")
    status = window.feedback_status
    assert status.get_label() == "Comes back"
    assert status.has_css_class("again")
    assert not status.has_css_class("correct")
    # The same accent as the word's dot on the results page.
    tokens = theme.tokens(dark=False)
    pump(0.2)
    assert hex_color(status.get_color()) == tokens["accent"]
    assert pixel(status, status.get_width() // 2, 1) == tokens["accent_tint"]
    # With no word to show, the sentence says what happened.
    note = window.feedback_note
    assert note.get_visible()
    assert note.get_label() == (
        "Right, that is 誰. Another word fits too and comes back."
    )
    values, captions = window.feedback_values, window.feedback_captions
    for key in ("expected", "kana", "also"):
        assert not values[key].get_visible()
        assert not captions[key].get_visible()
    assert "どなた" not in values["expected"].get_label()
    assert "どなた" not in values["kana"].get_label()
    assert values["prompt"].get_label() == "who"
    assert values["answer"].get_label() == "だれ"
    assert values["answer"].get_visible() and captions["answer"].get_visible()
    assert ui.page() == "study"
    assert window.prompt_label.get_label() == "who"
    assert window.session.current.id == 721

    ui.answer("ちがう")
    assert status.get_label() == "Wrong"
    assert values["expected"].get_visible()
    assert values["expected"].get_label() == "どなた"
    assert captions["expected"].get_visible()
    assert captions["expected"].get_label() == "Hiragana"
    assert not note.get_visible()


def test_input_method_commit_then_enter_submits(ui):
    window = ui.window
    shigoto = word_id(window.ctx.words, "仕事")
    ui.start_range(shigoto, shigoto)
    session = window.session
    window.answer_entry.grab_focus()
    # Each Enter here only commits the preedit and must not submit.
    ui.x.compose("仕事", finish="Return")
    assert window.answer_entry.get_text() == "仕事"
    assert session.answers == 0
    ui.key("Return")
    assert session.answers == 1
    assert window.feedback_status.get_label() == "Right"
    ui.wait_for_page("results")


def test_stop_saves_the_answers_so_far(ui):
    window = ui.window
    ui.start_range(1, 10)
    ui.answer(window.session.current.kana)
    ui.answer("ちがう")
    ui.click(window.stop_button)
    ui.wait_for_page("results")
    assert window.results_title.get_label() == "Session stopped"
    assert window.result_values["words"].get_label() == "2 of 10"
    history = window.ctx.history()
    assert [(r.answers, r.mistakes) for r in history] == [(2, 1)]


def test_stop_before_any_answer_goes_back_to_start(ui):
    ui.start_range(1, 10)
    ui.click(ui.window.stop_button)
    ui.wait_for_page("start")
    assert ui.window.ctx.history() == []
    assert ui.window.title_widget.get_subtitle() == ""


def study_cards(window: ui_gtk.SeitoWindow) -> list[Gtk.Widget]:
    """The answer card, the previous word and the session's tally."""
    page = window.stack.get_child_by_name("study")
    stage = find(page, Gtk.Box, lambda box: box.has_css_class("seito-stage"))
    tally = enclosing(window.session_counts["right"], "seito-session-card")
    return [stage[0], window.feedback, tally]


@pytest.mark.parametrize(
    ("size", "side_by_side"),
    [((1200, 760), True), (None, True), ((620, 960), False)],
)
def test_previous_word_and_tally_sit_under_the_answer_card(
    app, ctx, xinput, size, side_by_side,
):
    driver = open_driver(app, ctx, xinput, size=size)
    try:
        window = driver.window
        breakfast = word_id(window.ctx.words, "朝ご飯")
        driver.start_range(breakfast, breakfast + 1)
        page = window.stack.get_child_by_name("study")
        band = window.feedback.get_parent()
        height = band.get_height()
        assert height > 0
        # Both words come back. One also has a second correct answer.
        for answer in ("あ" * MAX_ANSWER_LENGTH, "い" * MAX_ANSWER_LENGTH, "x"):
            word = window.session.current
            driver.answer(answer)
            assert window.feedback_values["also"].get_mapped() == (
                word.id == breakfast
            )
            assert same_height(band.get_height(), height)
            position = page.get_vadjustment()
            assert position.get_upper() <= position.get_page_size()

        stage, previous, tally = (
            bounds_in(card, window) for card in study_cards(window)
        )
        under = stage.get_y() + stage.get_height()
        assert previous.get_y() > under and tally.get_y() > under
        # The answer card spans the band under it.
        assert stage.get_x() == previous.get_x()
        assert (
            stage.get_x() + stage.get_width()
            == tally.get_x() + tally.get_width()
        )
        if side_by_side:
            # The previous word is the wider card, the two always level.
            assert previous.get_x() + previous.get_width() < tally.get_x()
            assert previous.get_width() > tally.get_width()
            assert previous.get_y() == tally.get_y()
            assert previous.get_height() == tally.get_height()
        else:
            assert tally.get_y() > previous.get_y() + previous.get_height()
            assert tally.get_x() == previous.get_x()
            assert tally.get_width() == previous.get_width()
    finally:
        driver.window.destroy()
        pump(0.1)


def test_previous_word_shows_the_verdict_only_in_its_chip(ui, ticker):
    # The card keeps its plain surface and border whatever the answer
    # was. Only the chip takes the state's color, and the typed text the
    # wrong color after a wrong answer.
    window = ui.window
    tokens = theme.tokens(dark=False)
    card, status = window.feedback, window.feedback_status
    values = window.feedback_values
    start_timed(ui, 1, 5)
    session = window.session
    heights = [card.get_height()]

    def check(chip: str, color: str, typed: str) -> None:
        pump(0.2)
        assert status.get_label() == chip
        assert not any(card.has_css_class(name) for name in theme.STATE_COLORS)
        width, height = card.get_width(), card.get_height()
        assert pixel(card, width // 2, height - 4) == tokens["surface"]
        # The edge is smoothed, so its pixel is near the border color.
        assert distance(pixel(card, 0, height // 2), tokens["border"]) <= 12
        for key in ("prompt", "expected"):
            assert hex_color(values[key].get_color()) == tokens["text"]
        assert hex_color(status.get_color()) == tokens[color]
        assert pixel(status, status.get_width() // 2, 1) == (
            tokens[f"{color}_tint"]
        )
        assert hex_color(values["answer"].get_color()) == tokens[typed]
        heights.append(height)

    ui.answer(session.current.kana)
    check("Right", "right", "text")
    ui.answer("ちがう")
    check("Wrong", "wrong", "wrong")
    assert values["answer"].has_css_class("wrong")
    run_out(ui, ticker)
    check("Too slow", "late", "muted")
    assert values["answer"].has_css_class("late")
    ui.answer(session.current.kana)
    check("Right", "right", "text")
    # The band keeps its height from one answer to the next.
    assert same_height(min(heights), max(heights))


def test_study_shows_no_past_words_outside_the_previous_word(ui):
    window = ui.window
    ui.start_range(1, 6)
    session = window.session
    first = session.current
    ui.answer(first.kana)
    missed = session.current
    ui.answer("ちがう")
    previous = session.current
    ui.answer(previous.kana)
    assert session.mistakes == 1
    assert window.feedback_values["expected"].get_label() == previous.japanese
    page = window.stack.get_child_by_name("study")
    for label in find(page, Gtk.Label):
        if label.is_ancestor(window.feedback):
            continue
        for word in (first, missed, previous):
            for text in (word.japanese, word.kana, word.english):
                assert text not in label.get_label()


def bubble_states(window: ui_gtk.SeitoWindow) -> list[str | None]:
    return [
        next(
            (state for state in theme.STATE_COLORS
             if bubble.has_css_class(state)),
            None,
        )
        for bubble in children(window.session_map)
    ]


@pytest.mark.parametrize("dark", [False, True])
def test_tally_counts_answers_and_fills_bubbles_on_completion(ui, ticker, dark):
    window = ui.window
    if dark:
        manager = Adw.StyleManager.get_default()
        manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        pump(0.2)
    tokens = theme.tokens(dark)
    counts = window.session_counts

    def counted() -> dict[str, str]:
        return {key: label.get_label() for key, label in counts.items()}

    start_timed(ui, 1, 10)
    session = window.session
    assert counted() == {"right": "0", "missed": "0", "late": "0"}
    assert window.words_left.get_label() == "10 left"
    assert bubble_states(window) == [None] * 10
    for key, state in ui_gtk.COUNT_STATES.items():
        color = theme.STATE_COLORS[state]
        assert hex_color(counts[key].get_color()) == tokens[color]

    right = session.current
    ui.answer(right.kana)
    wrong = session.current
    ui.answer("ちがう")
    late = session.current
    run_out(ui, ticker)
    assert counted() == {"right": "1", "missed": "1", "late": "1"}
    assert window.words_left.get_label() == "9 left"
    assert bubble_states(window) == ["correct"] + [None] * 9

    # Typed right at last, a missed word's bubble shows its miss.
    done = [right.id]
    while not {wrong.id, late.id} <= set(done):
        word = session.current
        ui.answer(word.kana)
        done.append(word.id)
        assert bubble_states(window) == session_slots(window.trail, session.total)
    assert not session.is_finished
    misses = {wrong.id: "wrong", late.id: "late"}
    states = [misses.get(word_id, "correct") for word_id in done]
    assert bubble_states(window) == states + [None] * (10 - len(done))
    assert counted() == {
        "right": str(len(done)), "missed": "1", "late": "1",
    }
    pump(0.2)
    bubbles = children(window.session_map)
    for bubble, state in zip(bubbles, [*states, None], strict=False):
        color = "slot" if state is None else theme.STATE_COLORS[state]
        assert bubble.get_width() == bubble.get_height() >= 20
        center = bubble.get_width() // 2
        assert pixel(bubble, center, center) == tokens[color]
        assert pixel(bubble, 0, 0) != tokens[color]


def test_a_long_session_shares_bubbles_between_words(ui):
    window = ui.window
    ui.start_range(1, 200)
    session = window.session
    bubbles = children(window.session_map)
    assert len(bubbles) == MAX_SLOTS
    for index, bubble in enumerate(bubbles):
        assert window.session_map.query_child(bubble)[:2] == (
            index % 10, index // 10,
        )
        assert bubble.get_width() == bubble.get_height() >= 20
    for _ in range(200 // MAX_SLOTS):
        ui.answer(session.current.kana)
        assert bubble_states(window) == session_slots(window.trail, session.total)
    assert children(window.session_map) == bubbles
    assert bubble_states(window) == ["correct"] + [None] * (MAX_SLOTS - 1)


# ----------------------------------------------------------------------
# Answer timer
# ----------------------------------------------------------------------


def start_timed(ui, first: int, last: int) -> Countdown:
    """Start a range drill with the timer on and return its countdown."""
    ui.window.timer_switch.set_active(True)
    ui.start_range(first, last)
    countdown = ui.window.countdown
    assert countdown is not None
    return countdown


def run_out(ui, ticker) -> None:
    """Let the time for the word on screen run out, then tick."""
    ticker.advance(ui.window.countdown.remaining())
    ui.window.on_timer_tick()


def test_timer_bar_only_with_the_timer_on(ui, ticker):
    window = ui.window
    ui.start_range(1, 5)
    assert window.countdown is None
    assert not window.timer_bar.get_visible()
    assert not window._timer_source
    ticker.advance(60)
    pump(0.2)
    assert window.session.answers == 0
    ui.click(window.stop_button)
    ui.wait_for_page("start")

    start_timed(ui, 1, 5)
    bar = window.timer_bar
    assert bar.get_mapped() and bar.get_height() > 0
    assert bar.get_width() == window.progress_bar.get_width()
    ui.click(window.stop_button)
    ui.wait_for_page("start")
    assert window.countdown is None
    assert not window._timer_source


def test_time_out_counts_late_and_asks_again(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    # An inactive window holds the timer, and no word would ever run out.
    assert window.is_active()
    assert countdown.running
    assert countdown.seconds == 10
    session = window.session
    word = session.current
    ticker.advance(10)
    # The real tick this time, not one called by hand.
    wait_until(lambda: session.late == 1, what="the word to time out")
    status = window.feedback_status
    assert status.get_label() == "Too slow"
    assert status.has_css_class("late")
    assert not status.has_css_class("wrong")
    assert not status.has_css_class("correct")
    values = window.feedback_values
    assert values["prompt"].get_label() == word.english
    assert values["expected"].get_label() == word.japanese
    assert values["expected"].has_css_class("seito-jp-display")
    assert values["answer"].get_label() == "Nothing sent in time"
    assert window.mistakes_label.get_label() == "0 mistakes, 1 late"
    assert window.done_label.get_label() == "0 / 5"
    assert window.answer_entry.get_text() == ""
    assert has_focus(window.answer_entry)
    assert (session.answers, session.mistakes) == (1, 0)

    # Another word comes first, with its full time.
    assert session.current.id != word.id
    assert window.prompt_label.get_label() == session.current.english
    assert countdown.remaining() == 10
    assert window.timer_bar.get_fraction() == 1.0
    asked = []
    while session.current.id != word.id:
        asked.append(session.current.id)
        ui.answer(session.current.kana)
    assert 2 <= len(asked) <= 4


def test_time_out_drops_typed_text_and_preedit(ui, ticker):
    window = ui.window
    entry = window.answer_entry
    start_timed(ui, 1, 5)
    session = window.session
    entry.grab_focus()
    ui.x.type_text("abc")
    # Half a character still in the input method, as mid-conversion.
    ui.key("u", "Control_L", "Shift_L")
    for digit in "4ed":
        ui.key(digit)
    assert entry.get_text() == "abc"
    run_out(ui, ticker)
    assert session.late == 1
    assert entry.get_text() == ""
    # Enter would have finished the character into the field.
    ui.key("Return")
    pump(0.2)
    assert entry.get_text() == ""
    assert session.answers == 1


def test_last_word_time_out_comes_straight_back(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 1)
    session = window.session
    word = session.current
    run_out(ui, ticker)
    assert ui.page() == "study"
    assert session.current == word
    assert window.prompt_label.get_label() == word.english
    assert countdown.running and countdown.remaining() == 10
    run_out(ui, ticker)
    assert session.late == 2
    ui.answer(word.kana)
    ui.wait_for_page("results")
    assert window.result_values["late"].get_label() == "2"
    assert window.countdown is None
    assert not window._timer_source


def test_timer_turns_red_for_the_last_three_seconds(ui, ticker):
    window = ui.window
    bar = window.timer_bar
    start_timed(ui, 1, 5)
    assert bar.get_fraction() == 1.0
    assert not bar.has_css_class("seito-timer-low")
    ticker.advance(6.5)
    window.on_timer_tick()
    assert bar.get_fraction() == pytest.approx(0.35)
    assert not bar.has_css_class("seito-timer-low")
    ticker.advance(1)
    window.on_timer_tick()
    assert bar.has_css_class("seito-timer-low")
    # The next word starts full again.
    ui.answer("ちがう")
    assert bar.get_fraction() == 1.0
    assert not bar.has_css_class("seito-timer-low")


def test_timer_restarts_for_each_word(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    session = window.session
    ticker.advance(4)
    ui.answer(session.current.kana)
    assert session.done == 1
    assert countdown.remaining() == 10
    ticker.advance(4)
    ui.answer("ちがう")
    assert session.mistakes == 1
    assert countdown.remaining() == 10
    # A blank Enter isn't an answer, so the time runs on.
    ticker.advance(4)
    ui.answer("")
    assert session.answers == 2
    assert countdown.remaining() == 6


def test_enter_before_time_out_answers(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    session = window.session
    ticker.advance(9.9)
    ui.answer(session.current.kana)
    assert session.done == 1 and session.late == 0
    assert window.feedback_status.get_label() == "Right"

    # The time is up, but Enter comes before the tick that would see it.
    ticker.advance(10)
    window.answer_entry.set_text(session.current.kana)
    window.answer_entry.emit("activate")
    window.on_timer_tick()
    assert session.done == 2 and session.late == 0
    assert countdown.remaining() == 10


@pytest.mark.parametrize("opened", ["progress", "words", "alert"])
def test_timer_pauses_while_a_dialog_is_open(ui, ticker, monkeypatch, opened):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    session = window.session
    ticker.advance(4)
    if opened == "progress":
        ui.click(window.progress_button)
        ui.wait_for_dialog(ui_gtk.ProgressDialog)
    elif opened == "words":
        ui.click(window.words_button)
        ui.wait_for_dialog(ui_gtk.WordsDialog)
    else:
        def broken(progress):
            raise StoreError("disk full")

        monkeypatch.setattr(window.ctx.store, "save_progress", broken)
        ui.answer(session.current.kana)
        ui.wait_for_dialog(Adw.AlertDialog)
    assert countdown.paused
    ticker.advance(30)
    window.on_timer_tick()
    assert session.late == 0
    assert countdown.remaining() == 6
    ui.key("Escape")
    ui.wait_for_no_dialog()
    monkeypatch.undo()
    assert not countdown.paused
    assert countdown.remaining() == 6
    ticker.advance(6)
    window.on_timer_tick()
    assert session.late == 1


def test_timer_pauses_while_the_window_is_inactive(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    ticker.advance(3)
    # No window has the keyboard, as while another app is in front.
    ui.x.focus(0)
    wait_until(lambda: not window.is_active(), what="the window to go idle")
    assert countdown.paused
    ticker.advance(30)
    window.on_timer_tick()
    assert window.session.late == 0
    ui.x.focus(ui.xid)
    wait_until(window.is_active, what="the window to be active again")
    assert not countdown.paused
    assert countdown.remaining() == 7


def test_time_up_as_a_dialog_opens_waits_for_it_to_close(ui, ticker):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    session = window.session
    word = session.current
    # The time runs out after one tick, and Words opens before the next.
    GLib.source_remove(window._timer_source)
    window._timer_source = 0
    ticker.advance(10)
    words = open_words(ui)
    assert countdown.paused
    window.on_timer_tick()
    assert session.late == 0 and session.current == word
    assert ui.dialog() is words
    ui.key("Escape")
    ui.wait_for_no_dialog()
    window.on_timer_tick()
    assert session.late == 1
    assert countdown.remaining() == 10


def test_opening_a_dialog_takes_none_of_the_words_time(
    ui, ticker, monkeypatch,
):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    ticker.advance(4)
    overview = window.ctx.overview

    def slow_overview():
        # Reading the counts and drawing the chart can take a while.
        ticker.advance(3)
        return overview()

    monkeypatch.setattr(window.ctx, "overview", slow_overview)
    ui.click(window.progress_button)
    ui.wait_for_dialog(ui_gtk.ProgressDialog)
    assert countdown.paused and countdown.remaining() == 6
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert countdown.running and countdown.remaining() == 6

    # A dialog that can't be built gives way to the error, which holds
    # the time in turn.
    def broken():
        ticker.advance(3)
        raise StoreError("disk full")

    monkeypatch.setattr(window.ctx, "overview", broken)
    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert countdown.paused and countdown.remaining() == 6
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()
    assert countdown.running and countdown.remaining() == 6


def test_failed_time_out_gives_the_word_its_time_again(
    ui, ticker, monkeypatch,
):
    window = ui.window
    countdown = start_timed(ui, 1, 5)
    session = window.session
    word = session.current

    def broken(progress):
        raise StoreError("disk full")

    monkeypatch.setattr(window.ctx.store, "save_progress", broken)
    run_out(ui, ticker)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert "disk full" in dialog.get_body()
    assert session.current == word and session.late == 0
    assert countdown.paused and countdown.remaining() == 10
    monkeypatch.undo()
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()
    assert countdown.running and countdown.remaining() == 10
    assert has_focus(window.answer_entry)


def test_time_out_requests_the_late_sound(ui, ticker, monkeypatch):
    played = []
    sounds = ui.window.ctx.sounds
    for name in ("play_correct", "play_incorrect", "play_late"):
        monkeypatch.setattr(
            sounds, name, lambda name=name: played.append(name),
        )
    start_timed(ui, 1, 5)
    run_out(ui, ticker)
    assert played == ["play_late"]


def test_late_shows_on_results_progress_and_words(ui, ticker):
    window = ui.window
    start_timed(ui, 1, 3)
    session = window.session
    late = session.current
    run_out(ui, ticker)
    while (word := session.current) is not None:
        ui.answer(word.kana)
    ui.wait_for_page("results")
    values = window.result_values
    assert values["mistakes"].get_label() == "0"
    assert window.result_rows["late"].get_visible()
    assert values["late"].get_label() == "1"
    # The late answer isn't one of the right ones.
    assert values["percent"].get_label() == "75%"

    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(ui_gtk.ProgressDialog)
    assert dialog.stat_values["late"].get_label() == "1"
    cells = [
        label.get_label() for label in find(dialog.table, Gtk.Label)
        if label.get_mapped()
    ]
    assert cells[-6:] == [
        window.ctx.history()[0].finished.strftime("%Y-%m-%d %H:%M"),
        "Range 1-3", "3", "0", "1", "75%",
    ]
    ui.key("Escape")
    ui.wait_for_no_dialog()

    words = open_words(ui)
    ui.x.type_text(str(late.id))
    wait_for_count(words, "1 of 999 words")
    assert "0% (0/0/1)" in {label.get_label() for label in shown_cells(words)}
    ui.key("Escape")
    ui.wait_for_no_dialog()


# ----------------------------------------------------------------------
# Results page
# ----------------------------------------------------------------------


def missed_rows(window: ui_gtk.SeitoWindow) -> list[list[str]]:
    return [
        [label.get_label() for label in find(row, Gtk.Label)]
        for row in children(window.missed_list)
    ]


def word_pills(window: ui_gtk.SeitoWindow) -> list[tuple[list[str], str]]:
    """Each pill's lines, top to bottom, and its dot's state."""
    pills = []
    for child in children(window.session_words):
        dot, spelling = children(child.get_child())
        state = next(
            name for name in theme.STATE_COLORS if dot.has_css_class(name)
        )
        lines = [label.get_label() for label in find(spelling, Gtk.Label)]
        pills.append((lines, state))
    return pills


def test_results_list_the_missed_words_and_every_word(ui, ticker):
    window = ui.window
    start_timed(ui, 1, 3)
    session = window.session
    wrong = session.current
    ui.answer("ちがう")
    late = session.current
    run_out(ui, ticker)
    asked = [wrong, late]
    while (word := session.current) is not None:
        if word not in asked:
            asked.append(word)
        ui.answer(word.kana)
    ui.wait_for_page("results")

    assert missed_rows(window) == [
        [wrong.display, wrong.english, "1 miss"],
        [late.display, late.english, "1 late"],
    ]
    counts = find(
        window.missed_list, Gtk.Label,
        lambda label: label.has_css_class("seito-miss-count"),
    )
    assert [label.has_css_class("late") for label in counts] == [False, True]
    # Every word asked, in the order first answered, by its worst answer.
    assert word_pills(window) == [
        ([wrong.kana, wrong.japanese], "wrong"),
        ([late.kana, late.japanese], "late"),
        ([asked[2].kana, asked[2].japanese], "correct"),
    ]


@pytest.mark.parametrize("spelling", ["それ", "テレビ"])
def test_kana_only_pill_has_no_second_reading(ui, spelling):
    window = ui.window
    rank = word_id(window.ctx.words, spelling)
    ui.start_range(rank, rank)
    ui.answer(spelling)
    ui.wait_for_page("results")
    assert word_pills(window) == [([spelling], "correct")]


@pytest.mark.parametrize(
    ("size", "length", "misses"),
    [
        ((1200, 760), 20, 12),
        ((1000, 640), MAX_LENGTH, MAX_LENGTH),
        ((620, 960), MAX_LENGTH, MAX_LENGTH),
    ],
)
def test_long_results_keep_every_word_and_continue_in_reach(
    ui, size, length, misses,
):
    window = ui.window
    ui.start_range(1, length)
    window.set_default_size(*size)
    wait_until(
        lambda: window.get_surface().get_width() == size[0],
        what="the new size",
    )
    pump(0.2)
    asked: list[Word] = []
    while (word := window.session.current) is not None:
        answer = word.kana
        if word not in asked:
            asked.append(word)
            if len(asked) <= misses:
                answer = "ちがう"
        window.answer_entry.set_text(answer)
        window.answer_entry.emit("activate")
    ui.wait_for_page("results")
    assert len(asked) == length
    assert missed_rows(window) == [
        [word.display, word.english, "1 miss"] for word in asked[:misses]
    ]
    assert word_pills(window) == [
        (
            [word.japanese] if word.kana == word.japanese
            else [word.kana, word.japanese],
            "wrong" if index < misses else "correct",
        )
        for index, word in enumerate(asked)
    ]

    page = window.stack.get_child_by_name("results")
    position = page.get_vadjustment()
    assert position.get_upper() <= position.get_page_size()
    button = bounds_in(window.continue_button, page)
    assert 0 <= button.get_y() <= page.get_height() - button.get_height()
    for scroller, content in (
        (window.missed_scroller, window.missed_list),
        (window.session_scroller, window.session_words),
    ):
        scroll = scroller.get_vadjustment()
        assert scroll.get_value() == 0
        if length == MAX_LENGTH:
            assert scroll.get_upper() > scroll.get_page_size()
            ui.wheel(scroller, 2)
            assert scroll.get_value() > 0
            scroll.set_value(0)
            assert scroller.get_focusable()
            assert scroller.grab_focus()
            ui.key("Page_Down")
            assert scroll.get_value() > 0
        scroll.set_value(scroll.get_upper())
        pump(0.2)
        last = bounds_in(content.get_last_child(), scroller)
        assert 0 <= last.get_y() <= scroller.get_height() - last.get_height()
        assert position.get_value() == 0
    assert bounds_in(window.continue_button, page).get_y() == button.get_y()
    ui.click(window.continue_button)
    ui.wait_for_page("start")


def test_continue_keeps_the_settings_and_updates_the_counts(ui):
    window = ui.window
    ui.start_range(4, 6)
    while (word := window.session.current) is not None:
        ui.answer(word.kana)
    ui.wait_for_page("results")
    ui.click(window.continue_button)
    ui.wait_for_page("start")
    assert window.mode_checks[Mode.RANGE].get_active()
    assert window.from_entry.get_text() == "4"
    assert window.to_entry.get_text() == "6"
    assert window.start_stats["studied"].get_label() == "3"
    assert window.start_stats["accuracy"].get_label() == "100%"
    ui.click(window.start_button)
    ui.wait_for_page("study")
    assert window.session.total == 3


def test_late_row_only_after_a_timed_session(ui, ticker):
    window = ui.window
    late = window.result_rows["late"]

    def finish() -> None:
        while (word := window.session.current) is not None:
            ui.answer(word.kana)
        ui.wait_for_page("results")

    ui.start_range(1, 2)
    finish()
    assert not late.get_visible()
    assert window.result_rows["mistakes"].get_visible()

    ui.click(window.continue_button)
    ui.wait_for_page("start")
    start_timed(ui, 1, 2)
    finish()
    assert late.get_visible()
    assert window.result_values["late"].get_label() == "0"

    ui.click(window.continue_button)
    ui.wait_for_page("start")
    start_timed(ui, 1, 2)
    run_out(ui, ticker)
    finish()
    assert late.get_visible()
    assert window.result_values["late"].get_label() == "1"

    ui.click(window.continue_button)
    ui.wait_for_page("start")
    window.timer_switch.set_active(False)
    ui.start_range(1, 2)
    finish()
    assert not late.get_visible()


def test_progress_from_the_results_page(ui):
    window = ui.window
    ui.start_range(1, 1)
    ui.answer(window.session.current.kana)
    ui.wait_for_page("results")
    # The score says it all, so the sentence stays off the screen.
    assert window.results_text.get_label() == (
        "1 word, 100% of your answers right."
    )
    assert not window.results_text.get_visible()
    assert missed_rows(window) == [["Nothing missed."]]
    first = window.ctx.words.get(1)
    assert word_pills(window) == [([first.kana, first.japanese], "correct")]
    pill = window.session_words.get_first_child()
    reading, spelling = find(pill, Gtk.Label)
    top = bounds_in(reading, pill)
    assert top.get_y() + top.get_height() <= bounds_in(spelling, pill).get_y()
    assert top.get_height() < spelling.get_height()
    for scroller in (window.missed_scroller, window.session_scroller):
        position = scroller.get_vadjustment()
        assert position.get_upper() <= position.get_page_size()
        assert not scroller.get_focusable()
        assert scroller.get_height() < 80
    assert button(window, "Progress") is window.progress_button
    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(ui_gtk.ProgressDialog)
    assert dialog.chart_box is not None
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert ui.page() == "results"


# ----------------------------------------------------------------------
# Missed words
# ----------------------------------------------------------------------


def due_tile(ui) -> str:
    return ui.window.start_stats["due"].get_label()


def stop_and_continue(ui) -> None:
    ui.click(ui.window.stop_button)
    ui.wait_for_page("results")
    ui.click(ui.window.continue_button)
    ui.wait_for_page("start")


def start_srs(ui) -> None:
    window = ui.window
    assert window.mode_checks[Mode.SRS].get_active()
    ui.click(window.start_button)
    ui.wait_for_page("study")


def miss_then_stop(ui) -> Word:
    """Miss the first word of a new SRS lesson, stop and return the word."""
    start_srs(ui)
    word = ui.window.session.current
    ui.answer("ちがう")
    stop_and_continue(ui)
    return word


def test_missed_word_is_due_again_after_stop(ui):
    window = ui.window
    assert due_tile(ui) == "0"
    word = miss_then_stop(ui)
    assert due_tile(ui) == "1"

    start_srs(ui)
    subtitle = window.title_widget.get_subtitle()
    assert subtitle == "Spaced repetition: 1 review, 9 new"
    assert window.session.current == word
    assert window.prompt_label.get_label() == word.english


def test_missed_word_typed_right_later_is_due_tomorrow(ui, clock):
    window = ui.window
    word = miss_then_stop(ui)
    start_srs(ui)
    ui.answer(word.kana)
    assert window.feedback_status.get_label() == "Right"
    progress = window.ctx.store.get_progress(word.id)
    assert progress.due == clock().date() + timedelta(days=1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 1)

    stop_and_continue(ui)
    assert due_tile(ui) == "0"
    start_srs(ui)
    assert window.title_widget.get_subtitle() == "Spaced repetition: 9 new"
    assert word.id not in window.session.gradable


def test_time_out_then_stop_keeps_the_word_due_today(ui, clock, ticker):
    window = ui.window
    window.timer_switch.set_active(True)
    start_srs(ui)
    assert window.is_active() and window.countdown.running
    word = window.session.current
    run_out(ui, ticker)
    assert window.session.late == 1
    stop_and_continue(ui)
    progress = window.ctx.store.get_progress(word.id)
    assert progress.due == clock().date()
    assert (progress.seen, progress.late) == (1, 1)
    assert due_tile(ui) == "1"

    start_srs(ui)
    assert window.session.current == word


# ----------------------------------------------------------------------
# Progress dialog
# ----------------------------------------------------------------------


def chart_canvas(dialog: ui_gtk.ProgressDialog):
    from matplotlib.backends.backend_gtk4agg import FigureCanvasGTK4Agg

    canvases = find(dialog, FigureCanvasGTK4Agg)
    assert len(canvases) == 1
    return canvases[0]


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("progress_button", ui_gtk.ProgressDialog),
        ("words_button", ui_gtk.WordsDialog),
    ],
)
def test_double_click_opens_one_dialog(ui, name, kind):
    # With the pointer held still, the second click reached the button
    # again through the dialog as it opened.
    window = ui.window
    ui.x.click_at(*ui.on_screen(getattr(window, name)))
    pump(0.15)
    ui.x.click_here()
    ui.wait_for_dialog(kind)
    pump(0.3)
    assert len(find(window, kind)) == 1
    ui.key("Escape")
    ui.wait_for_no_dialog()


def test_closing_progress_mid_session_returns_to_the_answer(ui):
    window = ui.window
    ui.start_range(1, 5)
    ui.click(window.progress_button)
    ui.wait_for_dialog(ui_gtk.ProgressDialog)
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert has_focus(window.answer_entry)
    ui.x.type_text("ちがう")
    ui.key("Return")
    assert window.session.answers == 1


@pytest.mark.parametrize("close", ["Escape", "close button"])
def test_enter_after_closing_progress_starts_a_session(ui, close):
    # The focus went back to the Progress button, where Enter opened
    # Progress again.
    window = ui.window
    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(ui_gtk.ProgressDialog)
    if close == "Escape":
        ui.key("Escape")
    else:
        ui.click(
            find(dialog, Gtk.Button, lambda b: b.has_css_class("close"))[0],
        )
    ui.wait_for_no_dialog()
    assert has_focus(window.start_button)
    ui.key("Return")
    ui.wait_for_page("study")
    assert ui.dialog() is None


def test_enter_after_closing_progress_on_the_results_page(ui):
    window = ui.window
    ui.start_range(1, 1)
    ui.answer(window.session.current.kana)
    ui.wait_for_page("results")
    ui.click(window.progress_button)
    ui.wait_for_dialog(ui_gtk.ProgressDialog)
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert window.get_focus() is None
    ui.key("Return")
    pump(0.3)
    assert ui.page() == "results"
    assert ui.dialog() is None


def test_progress_dialog_with_history(demo_ui):
    window = demo_ui.window
    history = window.ctx.history()
    demo_ui.click(window.progress_button)
    dialog = demo_ui.wait_for_dialog(ui_gtk.ProgressDialog)

    canvas = chart_canvas(dialog)
    assert canvas.get_mapped()
    assert canvas.get_height() >= 200
    assert not canvas.get_focusable()
    assert not canvas.has_css_class("matplotlib-canvas")
    # The card's heading names the chart, not the figure.
    chart_card = enclosing(dialog.chart_box, "seito-card-pad")
    titles = [label.get_label() for label in find(chart_card, Gtk.Label)]
    assert "Success per session" in titles
    assert canvas.figure.axes[0].get_title(loc="left") == ""

    # The tiles, then the chart across the dialog, the history under it.
    table = dialog.table
    history_card = enclosing(table, "seito-card-pad")
    tiles, chart, rows = (
        bounds_in(widget, dialog)
        for widget in (dialog.stats, chart_card, history_card)
    )
    assert chart.get_x() == rows.get_x() == tiles.get_x()
    assert chart.get_width() == rows.get_width() == tiles.get_width()
    assert tiles.get_y() + tiles.get_height() <= chart.get_y()
    assert chart.get_y() + chart.get_height() <= rows.get_y()
    model = table.get_model()
    assert isinstance(model, Gtk.NoSelection)
    assert model.get_n_items() == len(history)
    assert model.get_item(0).record == history[-1]
    assert [c.get_title() for c in table.get_columns()] == [
        "Finished", "Mode", "Words", "Mistakes", "Late", "Success",
    ]
    cells = [
        label.get_label() for label in find(table, Gtk.Label)
        if label.get_mapped() and label.get_label()
    ]
    newest = history[-1]
    assert newest.finished.strftime("%Y-%m-%d %H:%M") in cells
    assert not find(table, Gtk.Editable)
    # Left-aligned, like the column titles above them.
    percents = find(
        table, Gtk.Label, lambda label: label.get_label().endswith("%"),
    )
    assert percents and all(label.get_xalign() == 0 for label in percents)

    # libadwaita 1.5 sends this button to window.close.
    close = find(dialog, Gtk.Button, lambda b: b.has_css_class("close"))[0]
    demo_ui.click(close)
    demo_ui.wait_for_no_dialog()
    assert window.get_mapped()

    demo_ui.click(window.progress_button)
    dialog = demo_ui.wait_for_dialog(ui_gtk.ProgressDialog)
    demo_ui.click(chart_canvas(dialog))
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_keyboard_reaches_the_history_table(demo_ui):
    window = demo_ui.window
    demo_ui.click(window.progress_button)
    dialog = demo_ui.wait_for_dialog(ui_gtk.ProgressDialog)
    demo_ui.key("Tab")
    pump(0.1)
    focus = window.get_focus()
    assert focus is not None and focus.is_ancestor(dialog.table)
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_progress_dialog_before_and_after_the_first_session(ui):
    window = ui.window
    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(ui_gtk.ProgressDialog)
    assert dialog.chart_box is None
    pages = find(dialog, Adw.StatusPage)
    assert pages and pages[0].get_title() == "No sessions yet"
    ui.key("Escape")
    ui.wait_for_no_dialog()

    ui.start_range(1, 2)
    while (word := window.session.current) is not None:
        ui.answer(word.kana)
    ui.wait_for_page("results")
    ui.click(window.progress_button)
    dialog = ui.wait_for_dialog(ui_gtk.ProgressDialog)
    assert chart_canvas(dialog).get_mapped()
    assert dialog.table.get_model().get_n_items() == 1


def test_progress_scrolls_in_a_quarter_screen_window(app, demo_ctx, xinput):
    driver = open_driver(app, demo_ctx, xinput, size=(683, 384))
    try:
        driver.click(driver.window.progress_button)
        dialog = driver.wait_for_dialog(ui_gtk.ProgressDialog)
        position = dialog.scroller.get_vadjustment()
        # Opened at the top, with the history further down.
        assert position.get_value() == 0
        assert position.get_upper() > position.get_page_size()
        # The wheel scrolls over the chart too, both ways. The tiles fill
        # the first screen of a window this short, so bring the chart up.
        canvas = chart_canvas(dialog)
        chart = bounds_in(canvas, dialog.scroller.get_child())
        middle = chart.get_y() + chart.get_height() / 2
        position.set_value(middle - position.get_page_size() / 2)
        pump(0.3)
        start = position.get_value()
        assert 0 < start < position.get_upper() - position.get_page_size()
        driver.wheel(canvas, 2)
        down = position.get_value()
        assert down > start
        driver.wheel(canvas, -2)
        assert position.get_value() < down

        position.set_value(position.get_upper())
        pump(0.3)
        found, bounds = dialog.table.compute_bounds(dialog)
        assert found
        assert bounds.get_y() + bounds.get_height() <= dialog.get_height()
    finally:
        driver.window.destroy()
        pump(0.1)


@pytest.mark.parametrize(("width", "rows"), [(None, [6]), (540, [3, 3])])
def test_progress_tiles_fill_their_rows_evenly(
    app, demo_ctx, xinput, width, rows,
):
    size = None if width is None else (width, 700)
    driver = open_driver(app, demo_ctx, xinput, size=size)
    try:
        driver.click(driver.window.progress_button)
        dialog = driver.wait_for_dialog(ui_gtk.ProgressDialog)
        tops: dict[float, int] = {}
        for tile in find(dialog.stats, Gtk.FlowBoxChild):
            found, bounds = tile.compute_bounds(dialog.stats)
            assert found
            top = bounds.get_y()
            tops[top] = tops.get(top, 0) + 1
        assert [tops[top] for top in sorted(tops)] == rows
        driver.key("Escape")
        driver.wait_for_no_dialog()
    finally:
        driver.window.destroy()
        pump(0.1)


def test_chart_follows_the_theme(demo_ui):
    manager = Adw.StyleManager.get_default()
    demo_ui.click(demo_ui.window.progress_button)
    dialog = demo_ui.wait_for_dialog(ui_gtk.ProgressDialog)
    light = chart_canvas(dialog).figure
    manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    pump(0.5)
    dark = chart_canvas(dialog).figure
    assert dark is not light
    def tick_color(figure) -> str:
        return figure.axes[0].yaxis.get_major_ticks()[0].label1.get_color()

    def ring_color(figure) -> str:
        return figure.axes[0].lines[-1].get_markeredgecolor()

    assert tick_color(light) != tick_color(dark)
    # The markers are ringed in the new window color, not the old one.
    assert ring_color(dark) == ui_gtk._surface_hex() != ring_color(light)
    assert light.patch.get_alpha() == 0 and dark.patch.get_alpha() == 0
    dialog.close()
    demo_ui.wait_for_no_dialog()
    manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    pump(0.3)
    assert dialog._style_handler == 0


# ----------------------------------------------------------------------
# Words dialog
# ----------------------------------------------------------------------


def open_words(driver: Driver) -> ui_gtk.WordsDialog:
    driver.click(driver.window.words_button)
    return driver.wait_for_dialog(ui_gtk.WordsDialog)


def shown_ids(dialog: ui_gtk.WordsDialog) -> list[int]:
    model = dialog.table.get_model()
    return [
        model.get_item(index).row.word.id
        for index in range(model.get_n_items())
    ]


def shown_cells(dialog: ui_gtk.WordsDialog) -> list[Gtk.Label]:
    """The cell labels on screen; the table only builds rows in view."""
    return [
        label for label in find(dialog.table, Gtk.Label)
        if label.get_mapped() and label.get_parent().get_css_name() == "cell"
    ]


def click_title(
    driver: Driver, dialog: ui_gtk.WordsDialog, title: str,
) -> None:
    """Click a column title, scrolling the table sideways to it first."""
    table = dialog.table
    columns = table.get_columns()
    column = next(
        columns.get_item(index) for index in range(columns.get_n_items())
        if columns.get_item(index).get_title() == title
    )
    table.scroll_to(0, column, Gtk.ListScrollFlags.NONE, None)
    pump(0.2)
    found = find(table, Gtk.Label, lambda label: label.get_label() == title)
    assert len(found) == 1, f"no single {title!r} column title"
    driver.click(found[0])


def pick_show(
    driver: Driver, dialog: ui_gtk.WordsDialog, choice: str,
) -> None:
    """Click one of the Show strip's choices."""
    toggle = next(
        toggle for toggle in dialog.show_toggles.values()
        if toggle.get_label() == choice
    )
    driver.click(toggle)
    assert toggle.get_active()


def shown_choice(dialog: ui_gtk.WordsDialog) -> str:
    """The Show strip's one active choice."""
    active = [
        toggle.get_label() for toggle in dialog.show_toggles.values()
        if toggle.get_active()
    ]
    assert len(active) == 1
    return active[0]


def wait_for_count(dialog: ui_gtk.WordsDialog, text: str) -> None:
    wait_until(
        lambda: dialog.count_label.get_label() == text,
        what=f"the count to read {text!r}",
    )


def matching_ids(ctx, query="", show=Show.ALL, group=None) -> list[int]:
    today = ctx.today()
    return [
        row.word.id for row in ctx.word_rows()
        if word_row_matches(row, query, show, group, today)
    ]


def test_words_open_on_the_studied_words(demo_ui):
    window = demo_ui.window
    overview = window.ctx.overview()
    assert button(window, "Words") is window.words_button
    assert window.words_button.get_tooltip_text() == (
        "Every word with its progress and schedule"
    )
    origin = Graphene.Point().init(0, 0)
    found, words_at = window.words_button.compute_point(window, origin)
    assert found
    found, progress_at = window.progress_button.compute_point(window, origin)
    assert found and words_at.x < progress_at.x

    dialog = open_words(demo_ui)
    assert dialog.get_title() == "Words"
    assert has_focus(dialog.search_entry)
    assert shown_choice(dialog) == "Studied"
    assert dialog.selected_show() is Show.STUDIED
    assert dialog.group_dropdown.get_selected_item().get_string() == "All"
    assert dialog.count_label.get_label() == (
        f"{overview.studied} of 999 words"
    )
    table = dialog.table
    assert [c.get_title() for c in table.get_columns()] == [
        "#", "Word", "Kana", "English", "Status", "Accuracy", "Next review",
        "Gap", "Seen", "Last seen", "Ease",
    ]
    ids = shown_ids(dialog)
    assert ids == sorted(ids)
    assert ids == matching_ids(window.ctx, show=Show.STUDIED)
    assert not find(table, Gtk.Editable)
    cells = {label.get_label() for label in shown_cells(dialog)}
    first = window.ctx.words.get(ids[0])
    assert {str(first.id), first.japanese, first.english} <= cells
    assert "New" not in cells
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_search_narrows_the_words(demo_ui):
    ctx = demo_ui.window.ctx
    dialog = open_words(demo_ui)
    pick_show(demo_ui, dialog, "All")
    wait_for_count(dialog, "999 of 999 words")

    demo_ui.fill(dialog.search_entry, "みる")
    wait_for_count(dialog, "1 of 999 words")
    assert shown_ids(dialog) == matching_ids(ctx, "みる") == [2]
    demo_ui.fill(dialog.search_entry, "look")
    english = matching_ids(ctx, "look")
    wait_for_count(dialog, f"{len(english)} of 999 words")
    assert 2 in english and shown_ids(dialog) == english
    # Katakana is read as hiragana, as in answers.
    demo_ui.fill(dialog.search_entry, "ミル")
    wait_for_count(dialog, "1 of 999 words")
    assert shown_ids(dialog) == [2]

    demo_ui.fill(dialog.search_entry, "zzz")
    wait_for_count(dialog, "0 of 999 words")
    assert dialog.stack.get_visible_child_name() == "empty"
    assert not dialog.table.get_mapped()
    assert dialog.empty_page.get_title() == "No matching words"
    assert dialog.empty_page.get_description() == (
        "Search by kanji, kana, English or rank."
    )
    # A number is a rank, not part of one.
    demo_ui.fill(dialog.search_entry, "12")
    wait_for_count(dialog, "1 of 999 words")
    assert shown_ids(dialog) == [12]
    demo_ui.key("BackSpace")
    demo_ui.key("BackSpace")
    wait_for_count(dialog, "999 of 999 words")
    assert dialog.table.get_mapped()
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_show_and_group_filter_the_words(demo_ui):
    ctx = demo_ui.window.ctx
    dialog = open_words(demo_ui)
    tokens = theme.tokens(dark=False)
    colors = {"Difficult": "wrong", "Mastered": "right"}
    for choice, show in (
        ("Difficult", Show.DIFFICULT), ("Mastered", Show.MASTERED),
    ):
        pick_show(demo_ui, dialog, choice)
        expected = matching_ids(ctx, show=show)
        assert expected
        wait_for_count(dialog, f"{len(expected)} of 999 words")
        assert shown_ids(dialog) == expected
        # The status is a chip in its status's color, centered in a row
        # that leaves room above and below it.
        status = [
            label for label in shown_cells(dialog)
            if label.get_label() == choice
        ]
        assert status
        for label in status:
            assert label.has_css_class(show.value)
            assert hex_color(label.get_color()) == tokens[colors[choice]]
            assert label.get_valign() is Gtk.Align.CENTER
            assert 22 <= label.get_height() < label.get_parent().get_height()

    pick_show(demo_ui, dialog, "New")
    demo_ui.choose(dialog.group_dropdown, "Expert")
    expected = matching_ids(ctx, show=Show.NEW, group=5)
    wait_for_count(dialog, f"{len(expected)} of 999 words")
    model = dialog.table.get_model()
    rows = [model.get_item(index).row for index in range(len(expected))]
    assert [row.word.id for row in rows] == expected
    assert all(
        row.status is Status.NEW and 801 <= row.word.id <= 1000
        for row in rows
    )
    pick_show(demo_ui, dialog, "All")
    wait_for_count(dialog, "200 of 999 words")
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_a_header_click_sorts_the_words(demo_ui):
    ctx = demo_ui.window.ctx
    today = ctx.today()
    rows = [
        row for row in ctx.word_rows()
        if word_row_matches(row, "", Show.STUDIED, None, today)
    ]
    dialog = open_words(demo_ui)

    def expected(column: int, reverse: bool = False) -> list[int]:
        # Equal keys stay in rank order either way.
        ordered = sorted(
            rows, key=lambda row: word_sort_keys(row)[column],
            reverse=reverse,
        )
        return [row.word.id for row in ordered]

    seen = 8
    click_title(demo_ui, dialog, "Seen")
    assert shown_ids(dialog) == expected(seen) != expected(0)
    click_title(demo_ui, dialog, "Seen")
    assert shown_ids(dialog) == expected(seen, reverse=True)
    # Equal statuses go by rank, not by the Seen sorted before.
    click_title(demo_ui, dialog, "Status")
    assert shown_ids(dialog) == expected(ui_gtk.STATUS_COLUMN)
    click_title(demo_ui, dialog, "#")
    assert shown_ids(dialog) == expected(0)

    # New words have no review date and go last either way.
    pick_show(demo_ui, dialog, "All")
    next_review = 6
    for reverse in (False, True):
        click_title(demo_ui, dialog, "Next review")
        ids = shown_ids(dialog)
        assert ids[:len(rows)] == expected(next_review, reverse)
        model = dialog.table.get_model()
        assert all(
            model.get_item(index).row.status is Status.NEW
            for index in range(len(rows), len(ids))
        )
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_new_filters_and_sorts_show_the_words_from_the_top(demo_ui):
    dialog = open_words(demo_ui)
    scroll = dialog.scroller.get_vadjustment()

    def scroll_down() -> None:
        scroll.set_value(scroll.get_upper() / 2)
        pump(0.2)
        assert scroll.get_value() > 0

    def first_row_on_top() -> None:
        pump(0.2)
        assert scroll.get_value() == 0
        top = min(
            (label for label in shown_cells(dialog)
             if label.get_label().isdigit()),
            key=lambda label: bounds_in(label, dialog.scroller).get_y(),
        )
        assert top.get_label() == str(shown_ids(dialog)[0])

    # The list kept whichever row it was on, so the first rows of a new
    # filter or a new order sat above the view.
    pick_show(demo_ui, dialog, "All")
    for choice in ("New", "All"):
        scroll_down()
        pick_show(demo_ui, dialog, choice)
        first_row_on_top()
    rank = find(
        dialog.table, Gtk.Label, lambda label: label.get_label() == "#",
    )
    for _ in range(2):
        scroll_down()
        demo_ui.click(rank[0])
        first_row_on_top()
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def edge_falls_between_columns(dialog: ui_gtk.WordsDialog) -> bool:
    """Whether the table's visible right edge is where a column ends."""
    page = dialog.scroller.get_hadjustment().get_page_size()
    header = dialog.table.get_first_child()
    ends = []
    title = header.get_first_child()
    while title is not None:
        found, point = title.compute_point(header, Graphene.Point())
        assert found
        ends.append(point.x)
        title = title.get_next_sibling()
    ends = [*ends[1:], header.get_width()]
    return any(abs(end - page) <= 1 for end in ends)


def test_words_table_ends_between_two_columns(demo_ui):
    dialog = open_words(demo_ui)
    rank = find(
        dialog.table, Gtk.Label, lambda label: label.get_label() == "#",
    )
    for step in ("open", Show.NEW, Show.ALL, "#", "#"):
        if step == "#":
            demo_ui.click(rank[0])
        elif isinstance(step, Show):
            dialog.show_toggles[step].set_active(True)
        wait_until(
            lambda: edge_falls_between_columns(dialog),
            what=f"the table to end between two columns after {step}",
        )
        pump(0.5)
        assert edge_falls_between_columns(dialog), step
    demo_ui.key("Escape")
    demo_ui.wait_for_no_dialog()


def test_words_opened_mid_session_show_the_answers_so_far(ui):
    window = ui.window
    ui.start_range(1, 5)
    word = window.session.current
    ui.answer(word.kana)
    dialog = open_words(ui)
    ui.x.type_text(str(word.id))
    wait_for_count(dialog, "1 of 999 words")
    assert shown_ids(dialog) == [word.id]
    row = dialog.table.get_model().get_item(0).row
    assert row.status is Status.LEARNING
    # Escape in the search closes Words and goes back to the answer.
    ui.key("Escape")
    ui.wait_for_no_dialog()
    assert has_focus(window.answer_entry)
    ui.x.type_text("ちがう")
    ui.key("Return")
    assert window.session.answers == 2


@pytest.mark.parametrize(
    "close", ["Escape in the search", "Escape in the table", "close button"],
)
def test_closing_words_keeps_the_app_open(demo_ui, close):
    window = demo_ui.window
    dialog = open_words(demo_ui)
    if close == "Escape in the search":
        demo_ui.x.type_text("ka")
        pump(0.3)
        assert has_focus(dialog.search_entry)
        demo_ui.key("Escape")
    elif close == "Escape in the table":
        cells = shown_cells(dialog)
        demo_ui.click(cells[len(cells) // 2])
        assert has_focus(dialog.table)
        demo_ui.key("Escape")
    else:
        demo_ui.click(
            find(dialog, Gtk.Button, lambda b: b.has_css_class("close"))[0],
        )
    demo_ui.wait_for_no_dialog()
    assert window.get_mapped()
    assert has_focus(window.start_button)


def test_words_before_the_first_session(ui):
    dialog = open_words(ui)
    assert dialog.count_label.get_label() == "0 of 999 words"
    assert dialog.stack.get_visible_child_name() == "empty"
    assert dialog.empty_page.get_title() == "No studied words yet"
    assert dialog.empty_page.get_description() == (
        "Pick All to see the whole list."
    )
    pick_show(ui, dialog, "All")
    wait_for_count(dialog, "999 of 999 words")
    assert dialog.stack.get_visible_child_name() == "table"
    cells = {label.get_label() for label in shown_cells(dialog)}
    assert {"1", "行く", "いく", "go", "New", "-", "0"} <= cells
    assert "Learning" not in cells
    ui.key("Escape")
    ui.wait_for_no_dialog()


def test_words_filters_stack_in_a_narrow_window(app, demo_ctx, xinput):
    driver = open_driver(app, demo_ctx, xinput, size=(400, 700))
    try:
        dialog = open_words(driver)
        filters = dialog.search_entry.get_parent()
        assert filters.get_orientation() == Gtk.Orientation.VERTICAL
        assert dialog.get_width() <= driver.window.get_width()
        assert driver.center(dialog.group_dropdown) is not None
        driver.key("Escape")
        driver.wait_for_no_dialog()
    finally:
        driver.window.destroy()
        pump(0.1)


# ----------------------------------------------------------------------
# Desktop theme
# ----------------------------------------------------------------------

# Two themes in the shape the picker writes: a dark one with a navy
# surface and a blue accent, and a light one.
NIGHT = {
    "bg": "#1a1b26", "shade": "#16161e", "surface": "#1f2335",
    "surface_alt": "#24283b", "raised": "#1e2030", "selection": "#283457",
    "frame": "#3b4261", "border": "#2f344d", "text": "#c0caf5",
    "text_bright": "#dde3fa", "dim": "#a9b1d6", "accent": "#7aa2f7",
    "on_accent": "#1a1b26", "highlight": "#ff9e64", "error": "#f7768e",
}
DAY = {
    "bg": "#faf4ed", "shade": "#dfdad9", "surface": "#fffaf3",
    "surface_alt": "#f2e9e1", "selection": "#dfdad9", "frame": "#cecacd",
    "border": "#e4dfde", "text": "#575279", "text_bright": "#26233a",
    "dim": "#797593", "accent": "#286983", "on_accent": "#fffaf3",
    "error": "#b4637a",
}
# What _install_css keeps once per process.
THEME_STATE = ("_css_provider", "_palette", "_theme_monitor")


def theme_file(name: str, mode: str, ui: dict[str, str]) -> str:
    return json.dumps({"version": 1, "name": name, "mode": mode, "ui": ui})


def switch_theme(current: Path, folder: Path) -> None:
    """Point the theme folder at another theme in one step, as the picker
    does."""
    link = current.with_name("current.new")
    link.symlink_to(folder)
    os.replace(link, current)


@pytest.fixture
def desktop_theme(tmp_path, monkeypatch) -> Iterator[Callable[..., None]]:
    """A theme folder of the test's own, read afresh by the next window.

    Yields `use(name, text)`, which writes a theme's colors.json and
    switches to it.
    """
    display = Gdk.Display.get_default()
    saved = {name: getattr(ui_gtk, name) for name in THEME_STATE}
    if saved["_css_provider"] is not None:
        Gtk.StyleContext.remove_provider_for_display(
            display, saved["_css_provider"],
        )
    for name in THEME_STATE:
        setattr(ui_gtk, name, None)
    current = tmp_path / "state" / "current"
    current.parent.mkdir()
    monkeypatch.setenv("THEME_CURRENT", str(current))

    def use(name: str, text: str) -> None:
        folder = tmp_path / "themes" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "colors.json").write_text(text)
        switch_theme(current, folder)

    yield use
    if ui_gtk._theme_monitor is not None:
        ui_gtk._theme_monitor.cancel()
    if ui_gtk._css_provider is not None:
        Gtk.StyleContext.remove_provider_for_display(
            display, ui_gtk._css_provider,
        )
    ui_gtk._theme_forced_scheme = False
    for name, value in saved.items():
        setattr(ui_gtk, name, value)
    if saved["_css_provider"] is not None:
        saved["_css_provider"].load_from_string(
            ui_gtk._font_css() + ui_gtk._theme_css(),
        )
        Gtk.StyleContext.add_provider_for_display(
            display, saved["_css_provider"],
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )


def distance(first: str, second: str) -> int:
    pairs = zip(
        bytes.fromhex(first[1:]), bytes.fromhex(second[1:]), strict=True,
    )
    return sum((a - b) ** 2 for a, b in pairs)


def page_colors(window: ui_gtk.SeitoWindow) -> dict[str, str]:
    """The accent, card and page colors the start page is drawn in."""
    hero = enclosing(window.start_stats["due"], "seito-hero")
    return {
        "accent": hex_color(window.start_stats["due"].get_color()),
        "surface": pixel(hero, hero.get_width() // 2, 4),
        "window": pixel(window, 2, window.get_height() - 2),
    }


def test_a_desktop_theme_lends_its_accent_and_a_tint(
    app, ctx, xinput, desktop_theme,
):
    desktop_theme("night", theme_file("night", "dark", NIGHT))
    driver = open_driver(app, ctx, xinput)
    try:
        window = driver.window
        assert Adw.StyleManager.get_default().get_dark()
        palette = theme.desktop_palette()
        expected = theme.tokens(True, palette)
        own = theme.tokens(True)
        shown = page_colors(window)
        # The accent is the theme's own, the page stays Seito's gray with
        # only a tint of the theme's navy.
        assert shown["accent"] == NIGHT["accent"] == expected["accent"]
        for key, role in (("surface", "surface"), ("window", "bg")):
            assert shown[key] == expected[key]
            assert distance(shown[key], own[key]) < distance(
                shown[key], NIGHT[role],
            )
        assert ui_gtk._surface_hex() == expected["surface"]
    finally:
        driver.window.destroy()
        pump(0.1)


@pytest.mark.parametrize(
    "text",
    [theme_file("genfukei", "dark", NIGHT), "{\"version\": 1, \"name\""],
    ids=["base theme", "broken file"],
)
def test_without_a_usable_theme_seito_keeps_its_own_look(
    app, ctx, xinput, desktop_theme, text,
):
    desktop_theme("other", text)
    driver = open_driver(app, ctx, xinput)
    try:
        assert ui_gtk._palette is None
        assert not Adw.StyleManager.get_default().get_dark()
        own = theme.tokens(False)
        shown = page_colors(driver.window)
        assert shown == {key: own[key] for key in shown}
    finally:
        driver.window.destroy()
        pump(0.1)


def test_a_theme_switch_while_open_is_picked_up(
    app, ctx, xinput, desktop_theme,
):
    desktop_theme("night", theme_file("night", "dark", NIGHT))
    driver = open_driver(app, ctx, xinput)
    try:
        window = driver.window
        assert page_colors(window)["accent"] == NIGHT["accent"]
        desktop_theme("day", theme_file("day", "light", DAY))
        wait_until(
            lambda: page_colors(window)["accent"] == DAY["accent"],
            what="the new theme's accent",
        )
        assert not Adw.StyleManager.get_default().get_dark()
        expected = theme.tokens(False, theme.desktop_palette())
        assert page_colors(window)["surface"] == expected["surface"]

        # Back to the base theme: Seito's own look, in the system's mode.
        desktop_theme("genfukei", theme_file("genfukei", "dark", NIGHT))
        wait_until(
            lambda: ui_gtk._palette is None, what="the theme to be dropped",
        )
        pump(0.2)
        own = theme.tokens(Adw.StyleManager.get_default().get_dark())
        assert page_colors(window)["accent"] == own["accent"]
    finally:
        driver.window.destroy()
        pump(0.1)


def test_a_theme_folder_made_after_launch_is_picked_up(
    app, ctx, xinput, desktop_theme, tmp_path, monkeypatch,
):
    # The picker's state folder can appear while Seito runs, with the
    # first theme already in it.
    current = tmp_path / "later" / "theme" / "current"
    monkeypatch.setenv("THEME_CURRENT", str(current))
    driver = open_driver(app, ctx, xinput)
    try:
        assert ui_gtk._palette is None
        folder = tmp_path / "themes" / "night"
        folder.mkdir(parents=True)
        (folder / "colors.json").write_text(theme_file("night", "dark", NIGHT))
        current.parent.mkdir(parents=True)
        switch_theme(current, folder)
        # GLib looks for a missing folder every few seconds.
        wait_until(
            lambda: page_colors(driver.window)["accent"] == NIGHT["accent"],
            timeout=12, what="the first theme's accent",
        )
    finally:
        driver.window.destroy()
        pump(0.1)


def test_a_theme_switch_redraws_the_chart_once(
    app, demo_ctx, xinput, desktop_theme,
):
    # Dark to light both reloads the colors and flips the mode.
    desktop_theme("night", theme_file("night", "dark", NIGHT))
    driver = open_driver(app, demo_ctx, xinput)
    try:
        driver.click(driver.window.progress_button)
        dialog = driver.wait_for_dialog(ui_gtk.ProgressDialog)
        drawn = []
        show_chart = dialog.show_chart

        def counted() -> None:
            drawn.append(Adw.StyleManager.get_default().get_dark())
            show_chart()

        dialog.show_chart = counted
        desktop_theme("day", theme_file("day", "light", DAY))
        wait_until(lambda: drawn, what="the chart to be redrawn")
        pump(0.5)
        assert drawn == [False]
    finally:
        driver.window.destroy()
        pump(0.1)


def test_css_variables_only_where_gtk_has_them(app, monkeypatch):
    # GTK before 4.16 has no custom properties and warns about each one.
    monkeypatch.setattr(Gtk, "get_minor_version", lambda: 14)
    css = ui_gtk._theme_css()
    assert ":root" not in css and "--accent-color" not in css
    assert "@define-color accent_color" in css
    monkeypatch.undo()
    if Gtk.get_minor_version() >= 16:
        assert "--accent-color" in ui_gtk._theme_css()


# ----------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------


def test_unexpected_error_is_shown_and_reported(
    ui, monkeypatch, callback_errors,
):
    def broken() -> list:
        raise RuntimeError("history is gone")

    monkeypatch.setattr(ui.window.ctx, "history", broken)
    ui.click(ui.window.progress_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert dialog.get_heading() == "Something went wrong"
    assert dialog.get_body() == (
        "RuntimeError: history is gone\n\n"
        "If anything looks wrong now, restart Seito."
    )
    assert isinstance(dialog.get_extra_child(), Gtk.Expander)
    assert [error[0] for error in callback_errors] == [RuntimeError]
    callback_errors.clear()
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()

    monkeypatch.undo()
    ui.click(ui.window.progress_button)
    ui.wait_for_dialog(ui_gtk.ProgressDialog)


def test_unreadable_words_show_the_data_folder_problem(ui, monkeypatch):
    window = ui.window

    def broken() -> list:
        raise StoreError("the word list can't be read")

    monkeypatch.setattr(window.ctx, "word_rows", broken)
    ui.click(window.words_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert dialog.get_heading() == "Problem with the data folder"
    assert dialog.get_body() == "the word list can't be read"
    assert not find(window, ui_gtk.WordsDialog)
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()

    monkeypatch.undo()
    open_words(ui)


def test_failed_save_keeps_the_word_and_the_answer(ui, monkeypatch):
    window = ui.window
    ui.start_range(1, 3)
    session = window.session
    word = session.current
    store = window.ctx.store
    real = store.save_progress

    def broken(progress):
        raise StoreError("disk full")

    monkeypatch.setattr(store, "save_progress", broken)
    window.answer_entry.set_text(word.kana)
    window.answer_entry.set_position(-1)
    ui.key("Return")
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert dialog.get_heading() == "Problem with the data folder"
    assert "disk full" in dialog.get_body()
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()

    # Enter now must grade the same word, not the next one.
    assert session.current == word and session.answers == 0
    assert window.prompt_label.get_label() == word.english
    assert window.answer_entry.get_text() == word.kana
    monkeypatch.setattr(store, "save_progress", real)
    ui.key("Return")
    assert session.answers == 1 and session.done == 1
    assert store.get_progress(word.id).seen == 1
    assert window.feedback_values["prompt"].get_label() == word.english


def test_failed_history_row_still_shows_the_results(ui, monkeypatch):
    window = ui.window
    ui.start_range(1, 1)

    def broken(record):
        raise StoreError("disk full")

    monkeypatch.setattr(window.ctx.store, "add_session", broken)
    word = window.session.current
    ui.answer(word.kana)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert ui.page() == "results"
    assert "could not be added to your history" in (
        window.results_text.get_label()
    )
    assert window.results_text.get_visible()
    # The last answer counted, so the word still shows with it.
    assert word_pills(window) == [([word.kana, word.japanese], "correct")]
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()


def test_unreadable_data_folder_blanks_the_numbers(app, ctx, xinput):
    ctx.store.data_dir.mkdir(parents=True)
    (ctx.store.data_dir / DB_NAME).write_bytes(b"not a database" * 300)
    driver = open_driver(app, ctx, xinput)
    try:
        dialog = driver.wait_for_dialog(Adw.AlertDialog)
        assert dialog.get_heading() == "Problem with the data folder"
        labels = {
            label.get_label()
            for label in driver.window.start_stats.values()
        }
        assert labels == {"-"}
        driver.click(button(dialog, "OK"))
        driver.wait_for_no_dialog()
    finally:
        driver.window.destroy()
        pump(0.1)


def test_unreadable_counts_leave_no_stale_number(demo_ui, monkeypatch):
    window = demo_ui.window
    demo_ui.click_text(window.mode_checks[Mode.DIFFICULT])
    assert children(window.scope_body)
    assert window.mastered_label.get_label()
    assert children(window.recent_list)

    def broken():
        raise StoreError("unreadable")

    monkeypatch.setattr(window.ctx, "overview", broken)
    window.refresh_start()
    dialog = demo_ui.wait_for_dialog(Adw.AlertDialog)
    shown = {label.get_label() for label in window.start_stats.values()}
    assert shown == {"-"}
    assert window.studied_total.get_label() == ""
    assert window.mastered_label.get_label() == ""
    assert window.studied_bar.get_fraction() == 0
    for number, meter in window.category_meters.items():
        assert meter.get_fraction() == 0
        assert window.category_ranks[number].get_label() == ""
        assert window.category_counts[number].get_label() == "-"
    assert children(window.recent_list) == []
    assert children(window.scope_body) == []
    assert window.scope_title.get_label() == "Difficult words"
    demo_ui.click(button(dialog, "OK"))
    demo_ui.wait_for_no_dialog()


def run_families(label: Gtk.Label) -> set[str]:
    """The fonts Pango picks for a label's text.

    The text is itemized afresh: reading the font of a laid-out run
    crashes PyGObject 3.48, the version on Ubuntu 24.04.
    """
    text = label.get_label()
    items = Pango.itemize(
        label.get_pango_context(), text, 0, len(text.encode()),
        Pango.AttrList(), None,
    )
    return {item.analysis.font.describe().get_family() for item in items}


@pytest.mark.parametrize(
    ("key", "font"),
    [("expected", "Noto Serif CJK JP"), ("answer", "Noto Sans CJK JP")],
)
def test_kanji_use_a_japanese_font(ui, key, font):
    # The previous word is drawn in the serif cut, what was typed in sans.
    font_map = ui.window.get_pango_context().get_font_map()
    installed = {family.get_name() for family in font_map.list_families()}
    if font not in installed:
        pytest.skip(f"needs {font}")
    label = ui.window.feedback_values[key]
    label.set_label("送る 近い 曜日")
    assert font in run_families(label)
    assert not {
        family for family in run_families(label)
        if "CJK" in family and family != font
    }


def test_latin_text_keeps_a_latin_font_without_adwaita_sans(ui, monkeypatch):
    # Where Adwaita Sans is missing, Latin text must not fall through to
    # the Latin letters of a Japanese font.
    font_map = ui.window.get_pango_context().get_font_map()
    installed = {family.get_name() for family in font_map.list_families()}
    if not installed & set(ui_gtk.LATIN_FONTS):
        pytest.skip(f"needs one of {ui_gtk.LATIN_FONTS}")
    provider = ui_gtk._css_provider
    label = ui.window.prompt_label
    label.set_label("Seito")
    monkeypatch.setattr(ui_gtk, "UI_FONT", "No Such Sans")
    try:
        provider.load_from_string(ui_gtk._font_css() + ui_gtk._theme_css())
        pump(0.1)
        families = run_families(label)
        assert families
        assert not any("CJK" in family for family in families)
    finally:
        monkeypatch.undo()
        provider.load_from_string(ui_gtk._font_css() + ui_gtk._theme_css())


def test_long_answer_keeps_the_window_size(ui):
    window = ui.window
    ui.start_range(1, 3)
    width = window.get_width()
    ui.answer("x" * 92)
    pump(0.3)
    shown = window.feedback_values["answer"].get_label()
    assert shown == "x" * MAX_ANSWER_LENGTH
    assert window.get_width() == width
    minimum, _natural, _, _ = window.feedback_values["answer"].measure(
        Gtk.Orientation.HORIZONTAL, -1,
    )
    assert minimum < 100


def test_data_folder_problem_is_shown(ui):
    ctx = ui.window.ctx
    ctx.store.data_dir.parent.mkdir(parents=True, exist_ok=True)
    ctx.store.data_dir.write_text("a file where the data folder should be")
    ui.click(ui.window.start_button)
    dialog = ui.wait_for_dialog(Adw.AlertDialog)
    assert dialog.get_heading() == "Problem with the data folder"
    assert str(ctx.store.data_dir) in dialog.get_body()
    ui.click(button(dialog, "OK"))
    ui.wait_for_no_dialog()
    assert ui.page() == "start"


# ----------------------------------------------------------------------
# The application
# ----------------------------------------------------------------------


def test_second_activation_reuses_the_window(app, ui):
    studied = ui.window.start_stats["studied"]
    assert studied.get_label() == "0"
    ui.window.ctx.store.save_progress(Progress(word_id=1, seen=1))
    again = ui_gtk.open_window(app, ui.window.ctx)
    assert again is ui.window
    windows = [
        w for w in app.get_windows() if isinstance(w, ui_gtk.SeitoWindow)
    ]
    assert windows == [ui.window]
    # Launching Seito again reads the counts again.
    assert studied.get_label() == "1"


def test_counts_are_read_again_on_a_new_day(ui, clock):
    window = ui.window
    tomorrow = clock().date() + timedelta(days=1)
    window.ctx.store.save_progress(
        Progress(word_id=1, interval=1, reps=1, due=tomorrow, seen=1),
    )
    assert window.is_active()
    # The same day: nothing to read again.
    window.notify("is-active")
    assert window.start_stats["due"].get_label() == "0"
    clock.advance(days=1)
    window.notify("is-active")
    assert window.start_stats["due"].get_label() == "1"


def test_counts_are_read_again_at_midnight(ui, clock, monkeypatch):
    # The window can stay focused from evening to morning.
    window = ui.window
    timers: list[int] = []
    add_timer = GLib.timeout_add_seconds

    def record(seconds: int, callback: Callable[[], bool]) -> int:
        timers.append(seconds)
        return add_timer(seconds, callback)

    monkeypatch.setattr(GLib, "timeout_add_seconds", record)
    window.refresh_start()
    # 09:00 now, so midnight is 15 hours off, plus a second to be sure.
    assert timers == [15 * 3600 + 1]
    tomorrow = clock().date() + timedelta(days=1)
    window.ctx.store.save_progress(
        Progress(word_id=1, interval=1, reps=1, due=tomorrow, seen=1),
    )
    clock.advance(hours=15)
    window.on_midnight()
    assert window.start_stats["due"].get_label() == "1"
    assert timers[-1] == 24 * 3600 + 1


def test_run_returns_when_the_window_closes(ctx, xinput, data_dir):
    ctx.app_id = "io.github.marek_ryan.Seito.RunTest"
    steps: list[str] = []
    errors: list[BaseException] = []

    def scenario() -> bool:
        window = next(
            (
                w for w in Gtk.Window.list_toplevels()
                if isinstance(w, ui_gtk.SeitoWindow) and w.get_mapped()
            ),
            None,
        )
        if window is None:
            return True
        try:
            driver = Driver(window, xinput)
            xinput.focus(driver.xid)
            driver.start_range(1, 5)
            driver.answer("ちがう")
            driver.click(window.progress_button)
            driver.wait_for_dialog(ui_gtk.ProgressDialog)
            steps.append("dialog open")
            window.close()
            GLib.timeout_add(2000, still_open, window)
        except BaseException as error:
            # Raised from a main loop callback, this would only reach the
            # excepthook and leave run() waiting for a window nobody closes.
            errors.append(error)
            window.destroy()
        return False

    def still_open(window: ui_gtk.SeitoWindow) -> bool:
        if window.get_visible():
            steps.append("still open")
            window.destroy()
        return False

    GLib.timeout_add(100, scenario)
    started = time.monotonic()
    assert ui_gtk.run(ctx) == 0
    if errors:
        raise errors[0]
    assert time.monotonic() - started < 30
    assert steps == ["dialog open"]
    ctx.close()
    with Store(data_dir) as store:
        assert [(r.answers, r.mistakes) for r in store.sessions()] == [(1, 1)]
        assert Settings.from_dict(store.load_settings()).range_end == 5


CLOSE_DRIVER = """
import sys, time
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk
from seito.app import main
from seito.ui_gtk import SeitoWindow

def step():
    windows = [w for w in Gtk.Window.list_toplevels()
               if isinstance(w, SeitoWindow) and w.get_mapped()]
    if not windows:
        return True
    window = windows[0]
    getattr(window, sys.argv[2]).emit("clicked")
    GLib.timeout_add(1500, close, window)
    return False

def close(window):
    dialog = window.get_visible_dialog()
    if sys.argv[1] == "closed" and dialog is not None:
        dialog.close()
        GLib.timeout_add(800, close, window)
        sys.argv[1] = "open"
        return False
    print("dialog", type(dialog).__name__, flush=True)
    print("closing", flush=True)
    window.close()
    return False

GLib.timeout_add(200, step)
sys.exit(main(["--demo", "--ui", "gtk"]))
"""


@pytest.mark.parametrize("dialog_state", ["open", "closed"])
@pytest.mark.parametrize(
    ("name", "kind"),
    [("progress_button", "ProgressDialog"), ("words_button", "WordsDialog")],
)
def test_process_exits_quickly_after_a_dialog_was_opened(
    tmp_path, dialog_state, name, kind,
):
    script = tmp_path / "close_driver.py"
    script.write_text(CLOSE_DRIVER)
    process = subprocess.Popen(
        [sys.executable, str(script), dialog_state, name],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        lines = []
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line.strip())
            if line.strip() == "closing":
                break
        closed_at = time.monotonic()
        assert "closing" in lines, process.stderr.read()
        expected = kind if dialog_state == "open" else "NoneType"
        assert f"dialog {expected}" in lines
        code = process.wait(timeout=10)
        assert time.monotonic() - closed_at < 2.0
        assert code == 0
        assert "Traceback" not in process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


THEME_DRIVER = """
import os, sys
from pathlib import Path
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk
from seito import ui_gtk
from seito.app import main

def step():
    windows = [w for w in Gtk.Window.list_toplevels()
               if isinstance(w, ui_gtk.SeitoWindow) and w.get_mapped()]
    if not windows:
        return True
    print("theme", ui_gtk._palette.name, flush=True)
    switch(sys.argv[1])
    GLib.timeout_add(50, close_when_switched, windows[0])
    return False

def switch(folder):
    current = Path(os.environ["THEME_CURRENT"])
    link = current.with_name("current.new")
    link.symlink_to(folder)
    os.replace(link, current)

def close_when_switched(window):
    if ui_gtk._palette.name == "night":
        return True
    print("theme", ui_gtk._palette.name, flush=True)
    # A switch still settling as the window goes.
    switch(sys.argv[2])
    print("closing", flush=True)
    window.close()
    return False

GLib.timeout_add(200, step)
sys.exit(main(["--demo", "--ui", "gtk"]))
"""


def test_theme_watcher_lets_the_process_exit(tmp_path):
    folders = {}
    for name, mode, ui in (
        ("night", "dark", NIGHT), ("day", "light", DAY),
        ("genfukei", "light", DAY),
    ):
        folders[name] = tmp_path / "themes" / name
        folders[name].mkdir(parents=True)
        (folders[name] / "colors.json").write_text(theme_file(name, mode, ui))
    current = tmp_path / "state" / "current"
    current.parent.mkdir()
    current.symlink_to(folders["night"])
    script = tmp_path / "theme_driver.py"
    script.write_text(THEME_DRIVER)
    process = subprocess.Popen(
        [sys.executable, str(script), str(folders["day"]),
         str(folders["genfukei"])],
        cwd=tmp_path,
        env={
            **os.environ, "PYTHONPATH": str(REPO),
            "THEME_CURRENT": str(current),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        lines = []
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line.strip())
            if line.strip() == "closing":
                break
        closed_at = time.monotonic()
        assert lines == ["theme night", "theme day", "closing"], (
            process.stderr.read()
        )
        code = process.wait(timeout=10)
        assert time.monotonic() - closed_at < 2.0
        assert code == 0
        assert "Traceback" not in process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


SIGNAL_DRIVER = """
import faulthandler, os, signal, sys
# A hang shows where it is stuck instead of only timing out.
faulthandler.dump_traceback_later(30, exit=True)
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk
from seito.app import main
from seito.ui_gtk import SeitoWindow

def step():
    windows = [w for w in Gtk.Window.list_toplevels()
               if isinstance(w, SeitoWindow) and w.get_mapped()]
    if not windows:
        return True
    window = windows[0]
    window.start_button.emit("clicked")
    window.answer_entry.set_text(window.session.current.kana)
    window.answer_entry.emit("activate")
    os.kill(os.getpid(), getattr(signal, sys.argv[2]))
    return False

GLib.timeout_add(200, step)
sys.exit(main(["--ui", "gtk", "--data-dir", sys.argv[1]]))
"""


def test_signals_fall_back_when_glibunix_has_no_signal_add(monkeypatch):
    """Ubuntu 24.04 ships the GLibUnix namespace but its PyGObject has no
    signal_add in it, so the handler has to go through GLib instead."""
    bare = types.ModuleType("GLibUnix")
    calls = []
    monkeypatch.setattr(gi, "require_version", lambda *args: None)
    monkeypatch.setattr(gi.repository, "GLibUnix", bare, raising=False)
    monkeypatch.setitem(sys.modules, "gi.repository.GLibUnix", bare)
    monkeypatch.setattr(
        ui_gtk.GLib, "unix_signal_add", lambda *args: calls.append(args) or 7,
    )
    handler = lambda: True  # noqa: E731
    assert ui_gtk._unix_signal_add(0, signal.SIGTERM, handler) == 7
    assert calls == [(0, signal.SIGTERM, handler)]


# SIGHUP is what closing the terminal Seito was started from sends.
@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_a_signal_saves_the_session_and_exits(tmp_path, name):
    script = tmp_path / "signal_driver.py"
    script.write_text(SIGNAL_DRIVER)
    data_dir = tmp_path / "data"
    result = subprocess.run(
        [sys.executable, str(script), str(data_dir), name],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 128 + getattr(signal, name), result.stderr
    assert "Traceback" not in result.stderr
    with Store(data_dir) as store:
        assert [record.answers for record in store.sessions()] == [1]


BUS_CONFIG = """\
<!DOCTYPE busconfig PUBLIC
 "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:abstract=seito-tests-{name}</listen>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

INSTANCE_DRIVER = """
import sys
from pathlib import Path
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk
from seito.app import main
from seito.ui_gtk import SeitoWindow

release = Path(sys.argv[2])

def windows():
    return [w for w in Gtk.Window.list_toplevels()
            if isinstance(w, SeitoWindow) and w.get_mapped()]

def wait_for_window():
    if not windows():
        return True
    print("window", windows()[0].ctx.store.data_dir, flush=True)
    Gio.Application.get_default().connect_after(
        "activate", lambda _app: print("activated", flush=True),
    )
    GLib.timeout_add(100, wait_for_release)
    return False

def wait_for_release():
    if not release.exists():
        return True
    for window in windows():
        window.close()
    return False

GLib.timeout_add(100, wait_for_window)
sys.exit(main(["--ui", "gtk", "--data-dir", sys.argv[1]]))
"""


@pytest.fixture
def session_bus(tmp_path: Path) -> Iterator[str]:
    """A bus of our own, so GTK's single instance works as on a desktop."""
    if shutil.which("dbus-daemon") is None:
        pytest.skip("needs dbus-daemon")
    config = tmp_path / "bus.conf"
    config.write_text(BUS_CONFIG.format(name=os.getpid()))
    daemon = subprocess.Popen(
        ["dbus-daemon", f"--config-file={config}", "--nofork",
         "--print-address"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        address = daemon.stdout.readline().strip()
        assert address, "dbus-daemon did not start"
        yield address
    finally:
        daemon.terminate()
        daemon.wait(timeout=5)


def test_each_data_folder_gets_its_own_window(tmp_path, session_bus):
    script = tmp_path / "instance_driver.py"
    script.write_text(INSTANCE_DRIVER)
    release = tmp_path / "release"
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO),
        "DBUS_SESSION_BUS_ADDRESS": session_bus,
    }

    def launch(folder: str) -> subprocess.Popen:
        return subprocess.Popen(
            [
                sys.executable, str(script), str(tmp_path / folder),
                str(release),
            ],
            cwd=tmp_path, env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    first = launch("first")
    second = None
    try:
        assert first.stdout.readline().split()[0] == "window"
        second = launch("second")
        line = second.stdout.readline().split()
        assert line and line[0] == "window", second.stderr.read()
        assert line[1] == str(tmp_path / "second")

        # The same folder again goes to the window already open. That
        # instance may hear of it a little after the new one has exited.
        again = launch("first")
        out, _ = again.communicate(timeout=30)
        assert again.returncode == 0
        assert "window" not in out
        ready, _, _ = select.select([first.stdout], [], [], 30)
        assert ready and first.stdout.readline().strip() == "activated"
        assert first.poll() is None and second.poll() is None
    finally:
        release.touch()
        for process in (first, second):
            if process is not None:
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    assert first.returncode == 0 and second.returncode == 0


# ----------------------------------------------------------------------
# Screenshots
# ----------------------------------------------------------------------


@pytest.mark.skipif(not SHOTS, reason="set SEITO_SHOTS to save screenshots")
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("fill_screen", [False, True])
def test_screenshots(app, demo_ctx, xinput, theme, fill_screen):
    scheme = (
        Adw.ColorScheme.FORCE_DARK if theme == "dark"
        else Adw.ColorScheme.FORCE_LIGHT
    )
    Adw.StyleManager.get_default().set_color_scheme(scheme)
    size = screen_size() if fill_screen else None
    driver = open_driver(app, demo_ctx, xinput, size)
    window = driver.window
    suffix = "_full" if fill_screen else ""
    try:
        driver.shot(f"01_start{suffix}")
        driver.click_text(window.mode_checks[Mode.RANGE])
        driver.shot(f"02_start_range{suffix}")
        driver.click_text(window.mode_checks[Mode.SRS])
        driver.click(window.start_button)
        driver.wait_for_page("study")
        driver.shot(f"03_study{suffix}")
        driver.answer(window.session.current.kana)
        driver.shot(f"04_correct{suffix}")
        driver.answer("ちがう")
        driver.shot(f"05_wrong{suffix}")
        driver.click(window.progress_button)
        driver.wait_for_dialog(ui_gtk.ProgressDialog)
        driver.shot(f"06_progress{suffix}")
        driver.key("Escape")
        driver.wait_for_no_dialog()
        driver.click(window.words_button)
        driver.wait_for_dialog(ui_gtk.WordsDialog)
        driver.shot(f"07_words{suffix}")
        driver.key("Escape")
        driver.wait_for_no_dialog()
        driver.click(window.stop_button)
        driver.wait_for_page("results")
        driver.shot(f"08_results{suffix}")
        driver.click(window.continue_button)
        driver.wait_for_page("start")
        driver.click_text(window.mode_checks[Mode.RANGE])
        driver.fill(window.from_entry, "9")
        driver.fill(window.to_entry, "3")
        driver.key("Return")
        driver.wait_for_dialog(Adw.AlertDialog)
        driver.shot(f"09_error{suffix}")
        driver.key("Escape")
        driver.wait_for_no_dialog()
    finally:
        window.destroy()
        pump(0.1)

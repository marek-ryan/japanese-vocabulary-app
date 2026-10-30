"""Click through Seito with real X input and report which controls work.

Each scenario launches the real app (`main.py --ui gtk` or `--ui qt`) on a
private Xvfb display and drives it the way a person would, through XTest:
clicks on the center of every button and on the text of every check box
and radio label, the timer's switch and drop-down, typing, Enter, Escape,
the mouse wheel and closing the window. A screenshot is saved after every
action.

Widgets are found by a small read-only probe that a generated
sitecustomize loads into the app process. It reports where everything is
and what it shows, from the GUI thread, and never changes anything.
AT-SPI would avoid the probe, but GTK 4 reports positions there without
the padding of parent widgets, so clicks would land up to 20 pixels off.

The app gets a throwaway HOME, XDG folders, data folder and session bus
inside the output folder, so the learner's own progress is never touched.

    python scripts/check_buttons.py
    python scripts/check_buttons.py --ui gtk --size 1366x768 --out /tmp/run

Needs Xvfb, xvfb-run, dbus-daemon, python-xlib and Pillow, and for both
versions GTK 4 and PySide6 in the Python that runs it. The exit code is 0
when every check passed.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import warnings
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, ClassVar

REPO = Path(__file__).resolve().parents[1]
MAIN = REPO / "main.py"
UIS = ("gtk", "qt")
SIZES = ("1400x1000", "1366x768")
SCENARIOS = (
    "tour", "close-with-progress", "empty-folder", "second-launch",
    "from-root", "no-audio",
)
PROBE_ENV = "SEITO_CHECK_PROBE"
WORKER_ENV = "SEITO_CHECK_WORKER"
# The app must be gone this long after its window is closed.
EXIT_LIMIT = 2.0
WINDOW_TIMEOUT = 30.0

SITECUSTOMIZE = """\
import importlib.util
import sys

_spec = importlib.util.spec_from_file_location("_seito_probe", {path!r})
_probe = sys.modules[_spec.name] = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_probe)
_probe.install_probe()
"""

BUS_CONFIG = """\
<!DOCTYPE busconfig PUBLIC
 "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:abstract={name}</listen>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

Rect = list[float]


# ----------------------------------------------------------------------
# Probe: runs inside the app process
# ----------------------------------------------------------------------


def install_probe() -> None:
    """Serve widget snapshots on the socket named in SEITO_CHECK_PROBE.

    The socket is watched from the default GLib main context. GTK runs
    that context, and so does Qt's event dispatcher on Linux, so every
    snapshot is taken on the GUI thread between two events.
    """
    name = os.environ.get(PROBE_ENV)
    if not name:
        return
    from gi.repository import GLib

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("\0" + name)
    server.listen(8)
    server.setblocking(False)

    def on_request(_fd: int, _condition: Any) -> bool:
        try:
            connection, _ = server.accept()
        except OSError:
            return True
        with connection:
            try:
                connection.settimeout(5)
                connection.recv(256)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    reply = {"ok": True, **_snapshot()}
            except Exception:
                # Anything raised here would reach the app's error dialog.
                reply = {"ok": False, "error": traceback.format_exc()}
            with contextlib.suppress(OSError):
                connection.sendall(json.dumps(reply).encode() + b"\n")
        return True

    GLib.io_add_watch(
        server.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN,
        on_request,
    )


def _snapshot() -> dict[str, Any]:
    if "PySide6.QtWidgets" in sys.modules:
        from PySide6.QtWidgets import QApplication

        if QApplication.instance() is not None:
            return _qt_snapshot()
    if "gi.repository.Gtk" in sys.modules:
        return _gtk_snapshot()
    return {"windows": [], "widgets": []}


def _intersect(a: Rect, b: Rect) -> Rect | None:
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right = min(a[0] + a[2], b[0] + b[2])
    bottom = min(a[1] + a[3], b[1] + b[3])
    if right <= left or bottom <= top:
        return None
    return [left, top, right - left, bottom - top]


def _gtk_children(widget: Any) -> Iterator[Any]:
    child = widget.get_first_child()
    while child is not None:
        yield child
        child = child.get_next_sibling()


def _gtk_snapshot() -> dict[str, Any]:
    import gi

    gi.require_version("GdkX11", "4.0")
    from gi.repository import Adw, GdkX11, Gtk

    windows: list[dict[str, Any]] = []
    widgets: list[dict[str, Any]] = []
    for window in Gtk.Window.list_toplevels():
        surface = window.get_surface()
        if not window.get_mapped():
            continue
        if not isinstance(surface, GdkX11.X11Surface):
            continue
        xid = surface.get_xid()
        dx, dy = window.get_surface_transform()
        windows.append({
            "xid": xid, "title": window.get_title() or "",
            "kind": "window",
        })

        def bounds(
            widget: Any, window: Any = window, dx: float = dx, dy: float = dy,
        ) -> Rect | None:
            ok, rect = widget.compute_bounds(window)
            if not ok:
                return None
            return [
                rect.get_x() + dx, rect.get_y() + dy,
                rect.get_width(), rect.get_height(),
            ]

        focus = window.get_focus()
        start = {
            "clip": bounds(window), "page": None, "dialog": None,
            "scroll": None,
        }
        stack: list[tuple[Any, dict[str, Any]]] = [(window, start)]
        while stack:
            widget, inherited = stack.pop()
            rect = bounds(widget) if widget.get_mapped() else None
            if rect is None:
                continue
            visible = _intersect(rect, inherited["clip"])
            info = _gtk_describe(widget, Adw, Gtk, bounds)
            # Parents clip their children, so a hidden parent hides them.
            context = dict(inherited, clip=visible or [0, 0, 0, 0])
            if isinstance(widget, Adw.Dialog):
                context["dialog"] = info["text"] if info else ""
            if isinstance(widget, Gtk.ScrolledWindow):
                context["scroll"] = visible
            if info is not None:
                info.update(
                    xid=xid, rect=rect, visible=visible,
                    page=inherited["page"], dialog=inherited["dialog"],
                    scroll=inherited["scroll"],
                    sensitive=widget.is_sensitive(),
                    focus=focus is not None and (
                        focus is widget or focus.is_ancestor(widget)
                    ),
                    css=list(widget.get_css_classes()),
                    name=widget.get_tooltip_text(),
                )
                widgets.append(info)
            for child in reversed(list(_gtk_children(widget))):
                child_context = context
                if isinstance(widget, Gtk.Stack):
                    page = widget.get_page(child).get_name()
                    if page:
                        child_context = dict(context, page=page)
                stack.append((child, child_context))
    return {"windows": windows, "widgets": widgets}


def _gtk_describe(
    widget: Any, Adw: Any, Gtk: Any, bounds: Callable[[Any], Rect | None],
) -> dict[str, Any] | None:
    """Kind, text and state of the widgets a check needs, else None."""
    if isinstance(widget, Adw.AlertDialog):
        return {
            "kind": "dialog", "text": widget.get_heading() or "",
            "body": widget.get_body() or "",
        }
    if isinstance(widget, Adw.Dialog):
        return {"kind": "dialog", "text": widget.get_title() or ""}
    if isinstance(widget, Gtk.CheckButton):
        children = list(_gtk_children(widget))
        radio = any(child.get_css_name() == "radio" for child in children)
        info = {
            "kind": "radio" if radio else "check",
            "text": widget.get_label() or "",
            "checked": widget.get_active(),
        }
        label = next(
            (child for child in children if isinstance(child, Gtk.Label)),
            None,
        )
        origin = bounds(label) if label is not None else None
        if label is not None and origin is not None:
            _ink, logical = label.get_layout().get_pixel_extents()
            offset_x, offset_y = label.get_layout_offsets()
            info["text_rect"] = [
                origin[0] + offset_x + logical.x,
                origin[1] + offset_y + logical.y,
                logical.width, logical.height,
            ]
        return info
    if isinstance(widget, Gtk.Switch):
        return {"kind": "switch", "text": "", "checked": widget.get_active()}
    if isinstance(widget, Gtk.DropDown):
        item = widget.get_selected_item()
        return {"kind": "choice", "text": item.get_string() if item else ""}
    if isinstance(widget, Gtk.ProgressBar):
        return {"kind": "bar", "text": "", "value": widget.get_fraction()}
    if isinstance(widget, Gtk.Button):
        return {"kind": "button", "text": widget.get_label() or ""}
    if isinstance(widget, Gtk.SpinButton):
        info = {
            "kind": "spin", "text": widget.get_text(),
            "value": widget.get_value(),
        }
        for child in _gtk_children(widget):
            if isinstance(child, Gtk.Text):
                info["text_rect"] = bounds(child)
            elif isinstance(child, Gtk.Button):
                for part in ("up", "down"):
                    if part in child.get_css_classes():
                        info[part] = bounds(child)
        return info
    if isinstance(widget, Gtk.Entry):
        return {"kind": "entry", "text": widget.get_text()}
    if isinstance(widget, Gtk.Label):
        return {"kind": "label", "text": widget.get_text()}
    if isinstance(widget, Gtk.Stack):
        return {"kind": "stack", "text": widget.get_visible_child_name()}
    if isinstance(widget, Adw.StatusPage):
        return {
            "kind": "status", "text": widget.get_title() or "",
            "body": widget.get_description() or "",
        }
    if isinstance(widget, Gtk.ColumnView):
        rows = widget.get_model().get_n_items()
        return {"kind": "table", "text": "", "rows": rows}
    if type(widget).__name__.startswith("FigureCanvas"):
        return {"kind": "chart", "text": ""}
    return None


def _qt_snapshot() -> dict[str, Any]:
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import (
        QAbstractScrollArea,
        QApplication,
        QDialog,
        QStackedWidget,
    )

    windows = [
        {
            "xid": int(top.winId()), "title": top.windowTitle(),
            "kind": "dialog" if isinstance(top, QDialog) else "window",
        }
        for top in QApplication.topLevelWidgets() if top.isVisible()
    ]
    focus = QApplication.focusWidget()
    widgets: list[dict[str, Any]] = []
    for widget in QApplication.allWidgets():
        top = widget.window()
        if not widget.isVisible() or not top.isVisible():
            continue
        info = _qt_describe(widget)
        if info is None:
            continue

        def in_window(
            rect: Rect, source: Any = widget, top: Any = top,
        ) -> Rect:
            x, y, width, height = rect
            origin = source.mapTo(top, QPoint(x, y))
            return [origin.x(), origin.y(), width, height]

        page = scroll = None
        ancestor = widget.parentWidget()
        child = widget
        while ancestor is not None:
            if isinstance(ancestor, QStackedWidget) and page is None:
                page = _page_name(child)
            if isinstance(ancestor, QAbstractScrollArea) and scroll is None:
                viewport = ancestor.viewport()
                scroll = in_window(
                    [0, 0, viewport.width(), viewport.height()], viewport,
                )
            child, ancestor = ancestor, ancestor.parentWidget()
        for key in ("text_rect", "up", "down"):
            if key in info:
                info[key] = in_window(info[key])
        region = widget.visibleRegion().boundingRect()
        info.update(
            xid=int(top.winId()),
            rect=in_window([0, 0, widget.width(), widget.height()]),
            visible=None if region.isEmpty() else in_window([
                region.x(), region.y(), region.width(), region.height(),
            ]),
            page=page,
            dialog=top.windowTitle() if isinstance(top, QDialog) else None,
            scroll=scroll,
            sensitive=widget.isEnabled(),
            focus=focus is not None and (
                focus is widget or widget.isAncestorOf(focus)
            ),
            role=widget.property("role"),
            name=widget.accessibleName() or widget.objectName() or None,
        )
        widgets.append(info)
    return {"windows": windows, "widgets": widgets}


def _page_name(page: Any) -> str:
    """The name the checker uses for a page: StartPage is "start"."""
    return type(page).__name__.removesuffix("Page").lower()


def _plain(text: str) -> str:
    """Button text without its mnemonic marker."""
    return text.replace("&&", "\0").replace("&", "").replace("\0", "&")


def _qt_describe(widget: Any) -> dict[str, Any] | None:
    from PySide6.QtWidgets import (
        QAbstractSpinBox,
        QCheckBox,
        QComboBox,
        QDialog,
        QLabel,
        QLineEdit,
        QMessageBox,
        QProgressBar,
        QPushButton,
        QRadioButton,
        QSpinBox,
        QStackedWidget,
        QStyle,
        QStyleOptionButton,
        QStyleOptionSpinBox,
        QTableWidget,
    )

    if isinstance(widget, QMessageBox):
        return {
            "kind": "dialog", "text": widget.windowTitle(),
            "body": f"{widget.text()} {widget.informativeText()}",
        }
    if isinstance(widget, QDialog):
        return {"kind": "dialog", "text": widget.windowTitle()}
    if isinstance(widget, (QCheckBox, QRadioButton)):
        radio = isinstance(widget, QRadioButton)
        option = QStyleOptionButton()
        widget.initStyleOption(option)
        element = (
            QStyle.SubElement.SE_RadioButtonContents if radio
            else QStyle.SubElement.SE_CheckBoxContents
        )
        contents = widget.style().subElementRect(element, option, widget)
        text = _plain(widget.text())
        width = widget.fontMetrics().horizontalAdvance(text)
        return {
            "kind": "radio" if radio else "check",
            "text": text,
            "checked": widget.isChecked(),
            "text_rect": [
                contents.x(), contents.y(),
                min(width, contents.width()), contents.height(),
            ],
        }
    if isinstance(widget, QPushButton):
        return {"kind": "button", "text": _plain(widget.text())}
    if isinstance(widget, QComboBox):
        return {"kind": "choice", "text": widget.currentText()}
    if isinstance(widget, QProgressBar):
        span = widget.maximum() - widget.minimum()
        filled = (widget.value() - widget.minimum()) / span if span else 0.0
        return {"kind": "bar", "text": "", "value": filled}
    if isinstance(widget, QSpinBox):
        option = QStyleOptionSpinBox()
        widget.initStyleOption(option)
        info: dict[str, Any] = {
            "kind": "spin", "text": widget.text(), "value": widget.value(),
        }
        for key, part in (
            ("up", QStyle.SubControl.SC_SpinBoxUp),
            ("down", QStyle.SubControl.SC_SpinBoxDown),
            ("text_rect", QStyle.SubControl.SC_SpinBoxEditField),
        ):
            rect = widget.style().subControlRect(
                QStyle.ComplexControl.CC_SpinBox, option, part, widget,
            )
            info[key] = [rect.x(), rect.y(), rect.width(), rect.height()]
        return info
    if isinstance(widget, QLineEdit):
        if isinstance(widget.parentWidget(), QAbstractSpinBox):
            return None
        return {"kind": "entry", "text": widget.text()}
    if isinstance(widget, QLabel):
        return {"kind": "label", "text": widget.text()}
    if isinstance(widget, QStackedWidget):
        current = widget.currentWidget()
        name = _page_name(current) if current is not None else ""
        return {"kind": "stack", "text": name}
    if isinstance(widget, QTableWidget):
        return {"kind": "table", "text": "", "rows": widget.rowCount()}
    if type(widget).__name__.startswith("FigureCanvas"):
        return {"kind": "chart", "text": ""}
    return None


# ----------------------------------------------------------------------
# Snapshots, as the checker sees them
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    width: int
    height: int

    @classmethod
    def place(cls, values: Rect | None, origin: tuple[int, int]) -> Box | None:
        """A probe rectangle moved from window to screen coordinates."""
        if not values:
            return None
        x, y, width, height = (round(value) for value in values)
        return cls(x + origin[0], y + origin[1], width, height)

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def contains(self, other: Box, slack: int = 1) -> bool:
        return (
            other.x >= self.x - slack and other.y >= self.y - slack
            and other.x + other.width <= self.x + self.width + slack
            and other.bottom <= self.bottom + slack
        )

    def __str__(self) -> str:
        return f"{self.width}x{self.height}+{self.x}+{self.y}"


@dataclass
class Widget:
    """One widget from a probe snapshot, with boxes in screen pixels."""

    kind: str
    text: str
    xid: int
    rect: Box
    visible: Box | None
    text_rect: Box | None
    up: Box | None
    down: Box | None
    scroll: Box | None
    page: str | None
    dialog: str | None
    checked: bool | None
    value: float | None
    rows: int | None
    body: str
    sensitive: bool
    focus: bool
    css: list[str]
    role: str | None
    name: str | None

    @classmethod
    def from_probe(
        cls, data: dict[str, Any], origin: tuple[int, int],
    ) -> Widget:
        boxes = {
            key: Box.place(data.get(key), origin)
            for key in ("visible", "text_rect", "up", "down", "scroll")
        }
        return cls(
            rect=Box.place(data["rect"], origin) or Box(0, 0, 0, 0),
            kind=data["kind"], text=data.get("text") or "", xid=data["xid"],
            page=data.get("page"), dialog=data.get("dialog"),
            checked=data.get("checked"), value=data.get("value"),
            rows=data.get("rows"), body=data.get("body", ""),
            sensitive=data.get("sensitive", True),
            focus=data.get("focus", False), css=data.get("css", []),
            role=data.get("role"), name=data.get("name"),
            **boxes,
        )

    def describe(self) -> str:
        text = f" {self.text!r}" if self.text else ""
        return f"{self.kind}{text} at {self.rect}"


class Snapshot:
    def __init__(
        self, data: dict[str, Any], origins: dict[int, tuple[int, int]],
    ) -> None:
        self.windows: list[dict[str, Any]] = data["windows"]
        self.widgets = [
            Widget.from_probe(item, origins.get(item["xid"], (0, 0)))
            for item in data["widgets"]
        ]

    def all(
        self,
        kind: str | None = None,
        text: str | None = None,
        where: Callable[[Widget], Any] | None = None,
        **fields: Any,
    ) -> list[Widget]:
        """Widgets of a kind and text whose other fields match exactly."""
        return [
            widget for widget in self.widgets
            if (kind is None or widget.kind == kind)
            and (text is None or widget.text == text)
            and all(
                getattr(widget, key) == value for key, value in fields.items()
            )
            and (where is None or where(widget))
        ]

    def find(self, *args: Any, **kwargs: Any) -> Widget | None:
        found = self.all(*args, **kwargs)
        return found[0] if found else None

    def beside(self, caption: str, **fields: Any) -> str | None:
        """Text of the label to the right of `caption`, on the same line."""
        label = self.find("label", caption, **fields)
        if label is None:
            return None
        middle = label.rect.y + label.rect.height / 2
        candidates = sorted(
            (
                other for other in self.all("label", **fields)
                if other.rect.x > label.rect.x
                and abs(other.rect.y + other.rect.height / 2 - middle) < 10
            ),
            key=lambda other: other.rect.x,
        )
        return candidates[0].text if candidates else None


# ----------------------------------------------------------------------
# What differs between the two toolkits
# ----------------------------------------------------------------------


class UiMap:
    name = ""
    modes: ClassVar[dict[str, str]] = {}
    pages = ("start", "study", "results")

    def page(self, snap: Snapshot) -> str | None:
        stack = snap.find(
            "stack", where=lambda stack: stack.text in self.pages,
        )
        return stack.text if stack else None

    def start_progress(self, snap: Snapshot) -> Widget | None:
        raise NotImplementedError

    def results_progress(self, snap: Snapshot) -> Widget | None:
        return snap.find("button", "Progress", page="results")

    def prompt(self, snap: Snapshot) -> Widget | None:
        raise NotImplementedError

    def done(self, snap: Snapshot) -> tuple[int, int] | None:
        for label in snap.all("label", page="study"):
            match = re.fullmatch(r"(\d+) / (\d+)", label.text)
            if match:
                return int(match[1]), int(match[2])
        return None

    def _counts(self, snap: Snapshot) -> tuple[int, int] | None:
        """Mistakes and late answers, from "3 mistakes, 2 late"."""
        for label in snap.all("label", page="study"):
            match = re.fullmatch(
                r"(\d+) mistakes?(?:, (\d+) late)?", label.text,
            )
            if match:
                return int(match[1]), int(match[2] or 0)
        return None

    def mistakes(self, snap: Snapshot) -> int | None:
        counts = self._counts(snap)
        return counts[0] if counts else None

    def late(self, snap: Snapshot) -> int | None:
        counts = self._counts(snap)
        return counts[1] if counts else None

    def verdict(self, snap: Snapshot) -> str | None:
        label = snap.find(
            "label", page="study",
            where=lambda label: label.text in ("Correct", "Wrong", TOO_SLOW),
        )
        return label.text if label else None

    def categories(self, snap: Snapshot) -> list[Widget]:
        return snap.all(
            "check", page="start", where=lambda box: box.text != TIMER,
        )

    def timer_toggle(self, snap: Snapshot) -> Widget | None:
        raise NotImplementedError

    def timer_choice(self, snap: Snapshot) -> Widget | None:
        return snap.find("choice", page="start", name=TIME_PER_WORD)

    def timer_bar(self, snap: Snapshot) -> Widget | None:
        """The bar under the prompt. The one above it counts the words."""
        prompt = self.prompt(snap)
        if prompt is None:
            return None
        return snap.find(
            "bar", page="study", where=lambda bar: bar.rect.y > prompt.rect.y,
        )

    def results_title(self, snap: Snapshot) -> str | None:
        raise NotImplementedError

    def progress_dialog(self, snap: Snapshot) -> Widget | None:
        return snap.find("dialog", "Progress")

    def progress_rows(self, snap: Snapshot) -> int | None:
        """Sessions in the Progress table, 0 for the empty state."""
        raise NotImplementedError

    def dialog_close(self, snap: Snapshot, title: str) -> Widget | None:
        raise NotImplementedError

    def window_close(self, snap: Snapshot) -> Widget | None:
        """A close button drawn by the app itself, if there is one."""
        return None

    def entry(self, snap: Snapshot, name: str) -> Widget | None:
        return snap.find("entry", name=name, page="start")

    def mode_shows(self, snap: Snapshot, mode: str) -> tuple[bool, str]:
        """Whether the start page shows the controls `mode` needs.

        Both toolkits hide the controls a mode does not use.
        """
        shown = (
            snap.find("spin", page="start") is not None,
            self.entry(snap, "From") is not None,
            bool(self.categories(snap)),
            self.timer_toggle(snap) is not None,
        )
        return shown == MODE_CONTROLS[mode], ", ".join(
            f"{name} {'shown' if on else 'hidden'}"
            for name, on in zip(
                ("length", "range", "categories", "timer"), shown,
                strict=True,
            )
        )


# Length, range, category and timer controls each mode needs.
MODE_CONTROLS = {
    "srs": (True, False, True, True),
    "range": (False, True, False, True),
    "difficult": (True, False, False, True),
}
# The mode names on the start page, the same in both toolkits.
MODES = {
    "srs": "Spaced repetition (SRS)", "range": "Word range",
    "difficult": "Difficult words",
}
# The timer's controls, its default and quickest times, and its verdict.
TIMER = "Timer"
TIME_PER_WORD = "Time per word"
TIMER_DEFAULT = "Medium, 10 s"
TIMER_HARD = "Hard, 5 s"
HARD_SECONDS = 5
TOO_SLOW = "Too slow"


class GtkUi(UiMap):
    name = "gtk"
    modes: ClassVar[dict[str, str]] = MODES

    def start_progress(self, snap: Snapshot) -> Widget | None:
        # The header bar sits outside the pages.
        return snap.find("button", "Progress", page=None, dialog=None)

    def results_progress(self, snap: Snapshot) -> Widget | None:
        return self.start_progress(snap)

    def prompt(self, snap: Snapshot) -> Widget | None:
        return snap.find(
            "label", page="study", where=lambda label: "title-1" in label.css,
        )

    def results_title(self, snap: Snapshot) -> str | None:
        status = snap.find("status", page="results")
        return status.text if status else None

    def timer_toggle(self, snap: Snapshot) -> Widget | None:
        return snap.find("switch", page="start")

    def progress_rows(self, snap: Snapshot) -> int | None:
        if snap.find("status", "No sessions yet", dialog="Progress"):
            return 0
        table = snap.find("table", dialog="Progress")
        return table.rows if table else None

    def dialog_close(self, snap: Snapshot, title: str) -> Widget | None:
        return snap.find(
            "button", dialog=title, where=lambda button: "close" in button.css,
        )

    def window_close(self, snap: Snapshot) -> Widget | None:
        return snap.find(
            "button", dialog=None, page=None,
            where=lambda button: "close" in button.css,
        )


class QtUi(UiMap):
    name = "qt"
    modes: ClassVar[dict[str, str]] = MODES

    def start_progress(self, snap: Snapshot) -> Widget | None:
        return snap.find("button", "Progress", page="start")

    def prompt(self, snap: Snapshot) -> Widget | None:
        return snap.find("label", page="study", role="prompt")

    def results_title(self, snap: Snapshot) -> str | None:
        label = snap.find("label", page="results", role="title")
        return label.text if label else None

    def timer_toggle(self, snap: Snapshot) -> Widget | None:
        return snap.find("check", TIMER, page="start")

    def progress_rows(self, snap: Snapshot) -> int | None:
        empty = snap.find(
            "label", dialog="Progress",
            where=lambda label: label.text.startswith("No sessions yet"),
        )
        if empty:
            return 0
        table = snap.find("table", dialog="Progress")
        return table.rows if table else None

    def dialog_close(self, snap: Snapshot, title: str) -> Widget | None:
        return snap.find("button", "Close", dialog=title)


# ----------------------------------------------------------------------
# X input and screenshots
# ----------------------------------------------------------------------


def _difference(first: tuple[int, ...], second: tuple[int, ...]) -> int:
    return sum(abs(a - b) for a, b in zip(first, second, strict=True))


class XServer:
    """Real input through XTest, plus screenshots, on the current DISPLAY."""

    def __init__(self) -> None:
        from Xlib import XK, X, display
        from Xlib.error import XError
        from Xlib.ext import xtest

        self.X, self.XK, self.xtest, self.XError = X, XK, xtest, XError
        self.display = display.Display()
        screen = self.display.screen()
        self.root = screen.root
        self.size = screen.width_in_pixels, screen.height_in_pixels
        info = self.display.display.info
        first, last = info.min_keycode, info.max_keycode
        mapping = self.display.get_keyboard_mapping(first, last - first + 1)
        self.spare_keycodes = [
            first + index for index, syms in enumerate(mapping)
            if not any(syms)
        ]
        self._last_click = (0.0, -100, -100)

    def mapped_windows(self) -> list[Any]:
        return [
            window for window in self.root.query_tree().children
            if window.get_attributes().map_state == self.X.IsViewable
        ]

    def _window(self, xid: int) -> Any:
        return self.display.create_resource_object("window", xid)

    def origin(self, xid: int) -> tuple[int, int]:
        reply = self.root.translate_coords(self._window(xid), 0, 0)
        return reply.x, reply.y

    def _sync(self, pause: float = 0.03) -> None:
        self.display.sync()
        time.sleep(pause)

    def move(self, x: int, y: int) -> None:
        self.xtest.fake_input(self.display, self.X.MotionNotify, x=x, y=y)
        self._sync(0.06)

    def click(self, x: int, y: int) -> None:
        # Two presses on one spot inside the double-click time would be
        # read as a double click.
        last_time, last_x, last_y = self._last_click
        if abs(x - last_x) < 6 and abs(y - last_y) < 6:
            time.sleep(max(0.0, 0.7 - (time.monotonic() - last_time)))
        self.move(x, y)
        self.xtest.fake_input(self.display, self.X.ButtonPress, 1)
        self._sync(0.05)
        self.xtest.fake_input(self.display, self.X.ButtonRelease, 1)
        self._sync()
        self._last_click = (time.monotonic(), x, y)

    def wheel(self, x: int, y: int, down: bool) -> None:
        self.move(x, y)
        button = 5 if down else 4
        self.xtest.fake_input(self.display, self.X.ButtonPress, button)
        self.xtest.fake_input(self.display, self.X.ButtonRelease, button)
        self._sync(0.15)

    def _keycode(self, name: str) -> int:
        return self.display.keysym_to_keycode(self.XK.string_to_keysym(name))

    def _tap(self, code: int) -> None:
        self.xtest.fake_input(self.display, self.X.KeyPress, code)
        self.xtest.fake_input(self.display, self.X.KeyRelease, code)

    def key(self, name: str, modifiers: tuple[str, ...] = ()) -> None:
        held = [self._keycode(modifier) for modifier in modifiers]
        for code in held:
            self.xtest.fake_input(self.display, self.X.KeyPress, code)
        self._tap(self._keycode(name))
        for code in reversed(held):
            self.xtest.fake_input(self.display, self.X.KeyRelease, code)
        self._sync(0.08)

    def type_text(self, text: str) -> None:
        """Type `text` key by key. Kana go through spare keycodes."""
        direct = {
            char: self._keycode(char) for char in set(text)
            if char.isascii() and (char.isdigit() or char.islower())
        }
        position = 0
        while position < len(text):
            # The longest stretch whose other characters fit the spare keys.
            mapped: dict[str, int] = {}
            end = position
            while end < len(text):
                char = text[end]
                if char not in direct and char not in mapped:
                    if len(mapped) == len(self.spare_keycodes):
                        break
                    mapped[char] = self.spare_keycodes[len(mapped)]
                end += 1
            if end == position:
                raise RuntimeError("no spare keycodes to type with")
            for char, code in mapped.items():
                point = ord(char)
                keysym = point if point < 0x100 else 0x01000000 | point
                self.display.change_keyboard_mapping(code, [(keysym, keysym)])
            if mapped:
                # Toolkits reload their keymap on MappingNotify; give them
                # the time to do it before the first key arrives.
                self._sync(0.3)
            for char in text[position:end]:
                self._tap(direct.get(char) or mapped[char])
                self._sync(0.03)
            position = end
        self._sync(0.1)

    def focus(self, xid: int) -> None:
        """Give a window the keyboard, as a window manager does on click."""
        self._window(xid).set_input_focus(
            self.X.RevertToPointerRoot, self.X.CurrentTime,
        )
        self._sync(0.1)

    def close_window(self, xid: int) -> None:
        """Send WM_DELETE_WINDOW, as a window manager's close button does."""
        from Xlib.protocol import event

        window = self._window(xid)
        message = event.ClientMessage(
            window=window,
            client_type=self.display.intern_atom("WM_PROTOCOLS"),
            data=(32, [
                self.display.intern_atom("WM_DELETE_WINDOW"),
                self.X.CurrentTime, 0, 0, 0,
            ]),
        )
        window.send_event(message, event_mask=self.X.NoEventMask)
        self.display.sync()

    def grab(self, box: Box | None = None) -> Any:
        from PIL import Image

        box = box or Box(0, 0, *self.size)
        raw = self.root.get_image(
            box.x, box.y, box.width, box.height, self.X.ZPixmap, 0xFFFFFFFF,
        )
        return Image.frombytes(
            "RGB", (box.width, box.height), raw.data, "raw", "BGRX",
        )

    def ink(self, box: Box) -> float:
        """Share of pixels in `box` that differ from its main color."""
        image = self.grab(box)
        area = image.width * image.height
        colors = image.getcolors(area) or []
        if not colors:
            return 0.0
        _, background = max(colors)
        marked = sum(
            count for count, color in colors
            if _difference(color, background) > 90
        )
        return marked / area

    def painted(self, xid: int) -> bool:
        """True once a window shows anything but the black it maps with."""
        geometry = self._window(xid).get_geometry()
        box = Box(*self.origin(xid), geometry.width, geometry.height)
        _, brightest = self.grab(box).convert("L").getextrema()
        return brightest > 40


# ----------------------------------------------------------------------
# The app under test
# ----------------------------------------------------------------------


class ProbeClient:
    def __init__(self, name: str) -> None:
        self.name = name

    def request(self, timeout: float = 5.0) -> dict[str, Any]:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(timeout)
            client.connect("\0" + self.name)
            client.sendall(b"snapshot\n")
            chunks: list[bytes] = []
            while not chunks or not chunks[-1].endswith(b"\n"):
                chunk = client.recv(1 << 16)
                if not chunk:
                    break
                chunks.append(chunk)
        reply = json.loads(b"".join(chunks))
        if not reply.get("ok"):
            raise RuntimeError(f"probe failed:\n{reply.get('error')}")
        return reply


@dataclass
class AppProcess:
    process: subprocess.Popen[bytes]
    probe: ProbeClient
    log: Path

    def exit_within(self, limit: float) -> tuple[bool, float, int | None]:
        """Wait for the process to end. Returns (in time, seconds, code)."""
        started = time.monotonic()
        try:
            code = self.process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            return False, time.monotonic() - started, None
        return True, time.monotonic() - started, code

    def kill(self) -> None:
        if self.process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, 9)
            self.process.wait(timeout=5)

    def output(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")


@dataclass
class Result:
    control: str
    ok: bool
    evidence: str
    scenario: str
    shot: str | None = None


class StepFailed(Exception):
    """The app is not in the state a scenario needs, so stop that scenario."""


Find = Callable[[Snapshot], Widget | None]


def state(widget: Widget | None, name: str) -> Any:
    """A widget's field, or None for a widget that is not there."""
    return None if widget is None else getattr(widget, name)


# ----------------------------------------------------------------------
# One worker: one toolkit at one screen size, inside xvfb-run
# ----------------------------------------------------------------------


@dataclass
class Worker:
    ui: UiMap
    size: str
    out: Path
    x: XServer
    bus: str
    words: Any
    results: list[Result] = field(default_factory=list)
    app: AppProcess | None = None
    scenario: str = ""
    shots: int = 0
    origins: dict[int, tuple[int, int]] = field(default_factory=dict)

    # Bookkeeping

    def record(
        self, control: str, ok: Any, evidence: str, shot: str | None = None,
    ) -> bool:
        result = Result(control, bool(ok), evidence, self.scenario, shot)
        self.results.append(result)
        mark = "ok  " if result.ok else "FAIL"
        where = f"  [{shot}]" if shot else ""
        print(f"  {mark} {control}: {evidence}{where}", flush=True)
        return result.ok

    def shot(self, label: str) -> str:
        self.shots += 1
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
        name = f"{self.shots:03d}-{self.scenario}-{slug}.png"
        path = self.out / "shots" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        # Let a crossfade or a dialog animation finish first.
        time.sleep(0.2)
        self.x.grab().save(path)
        return name

    def log_lines(self, scenario: str) -> list[str]:
        path = self.out / "logs" / f"{scenario}.log"
        return path.read_text(encoding="utf-8", errors="replace").splitlines()

    # Reading the app

    def snap(self) -> Snapshot:
        if self.app is None:
            raise StepFailed("the app is not running")
        data = self.app.probe.request()
        xids = {window["xid"] for window in data["windows"]}
        xids.update(widget["xid"] for widget in data["widgets"])
        for xid in xids:
            # A window that closed a moment ago has no origin any more.
            with contextlib.suppress(self.x.XError):
                self.origins[xid] = self.x.origin(xid)
        return Snapshot(data, self.origins)

    def wait(
        self, test: Callable[[Snapshot], Any], timeout: float = 5.0,
    ) -> tuple[Any, Snapshot]:
        """Poll until `test` returns something true or the time is up."""
        deadline = time.monotonic() + timeout
        while True:
            snap = self.snap()
            value = test(snap)
            if value or time.monotonic() > deadline:
                return value, snap
            time.sleep(0.1)

    def wait_state(
        self, find: Find, name: str, wanted: Any,
    ) -> tuple[bool, Any]:
        """Wait for a widget's field to become `wanted`.

        Returns whether it did and the value it ended on.
        """
        reached, snap = self.wait(
            lambda snap: state(find(snap), name) == wanted,
        )
        return bool(reached), state(find(snap), name)

    def need(self, find: Find, what: str, timeout: float = 3.0) -> Widget:
        """Wait for a widget to show up and hold still.

        Dialogs slide and fade in, and a widget found halfway through is
        not where it ends up. A widget that never shows up is recorded as
        missing and stops the scenario.
        """
        deadline = time.monotonic() + timeout
        last = None
        while True:
            widget = find(self.snap())
            if widget and last and widget.rect == last.rect:
                return widget
            if time.monotonic() > deadline:
                break
            last = widget
            time.sleep(0.12)
        if widget is None:
            shot = self.shot(f"missing {what}")
            self.record(what, False, "not found on screen", shot)
            raise StepFailed(f"{what} not found")
        return widget

    def button(self, text: str, **where: Any) -> Widget:
        return self.need(
            lambda snap: snap.find("button", text, **where), f"{text} button",
        )

    def field(self, name: str) -> Widget:
        return self.need(
            lambda snap: self.ui.entry(snap, name), f"{name} field",
        )

    def reveal(self, find: Find, what: str) -> Widget:
        """Scroll with the mouse wheel until the widget is fully on screen."""
        for _ in range(20):
            widget = self.need(find, what)
            target = widget.text_rect or widget.rect
            visible, area = widget.visible, widget.scroll
            if visible is not None and visible.contains(target):
                return widget
            if area is None:
                break
            down = (
                target.bottom > visible.bottom if visible
                else target.y >= area.y
            )
            # The left margin of a scrolled page holds nothing that takes
            # the wheel for itself, as a spin box would.
            self.x.wheel(area.x + 6, area.y + area.height // 2, down)
            time.sleep(0.2)
        self.record(
            f"{what} reachable", False,
            f"{widget.describe()} not fully visible, visible part "
            f"{widget.visible}",
            self.shot(f"{what} hidden"),
        )
        raise StepFailed(f"{what} can't be scrolled into view")

    def main_xid(self, snap: Snapshot) -> int | None:
        for window in snap.windows:
            if window["kind"] == "window":
                return window["xid"]
        return None

    def focus_main(self) -> None:
        xid = self.main_xid(self.snap())
        if xid is not None:
            self.x.focus(xid)

    def focus_dialog(self, title: str) -> None:
        """Give the keyboard to a dialog in its own window, as a WM would."""
        for window in self.snap().windows:
            if window["kind"] == "dialog" and window["title"] == title:
                self.x.focus(window["xid"])

    # Acting

    def click(self, widget: Widget) -> str:
        """Click the middle of what is visible of a widget."""
        self.x.click(*(widget.visible or widget.rect).center)
        return f"clicked {widget.describe()}"

    def click_text(self, widget: Widget) -> float:
        """Click the middle of a label's text. Returns the share of ink."""
        box = widget.text_rect or widget.rect
        ink = self.x.ink(box)
        self.x.click(*box.center)
        return ink

    def fill(self, widget: Widget, text: str) -> None:
        """Click into a field, select what is there and type over it."""
        box = widget.text_rect if widget.kind == "spin" else None
        self.x.click(*(box or widget.visible or widget.rect).center)
        self.x.key("a", ("Control_L",))
        self.x.type_text(text)

    # Launching and closing

    def app_env(self, scenario: str, probe: str) -> dict[str, str]:
        """The environment for one launch, every folder inside `out`."""
        root = self.out / "env" / scenario
        folders = {
            "HOME": root / "home",
            "XDG_DATA_HOME": root / "data-home",
            "XDG_CONFIG_HOME": root / "config",
            "XDG_CACHE_HOME": root / "cache",
            "XDG_STATE_HOME": root / "state",
            "TMPDIR": root / "tmp",
            "MPLCONFIGDIR": root / "cache" / "matplotlib",
            # Only read when no --data-dir is given.
            "SEITO_DATA_DIR": root / "seito-data",
        }
        for path in folders.values():
            path.mkdir(parents=True, exist_ok=True)
        runtime = root / "runtime"
        runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        probe_dir = self.out / "probe"
        probe_dir.mkdir(exist_ok=True)
        (probe_dir / "sitecustomize.py").write_text(
            SITECUSTOMIZE.format(path=str(Path(__file__).resolve())),
            encoding="utf-8",
        )
        env = {
            key: value for key, value in os.environ.items()
            if key not in ("WAYLAND_DISPLAY", "PYTHONPATH", WORKER_ENV)
        }
        env.update({key: str(path) for key, path in folders.items()})
        env.update({
            "XDG_RUNTIME_DIR": str(runtime),
            "DBUS_SESSION_BUS_ADDRESS": self.bus,
            "GDK_BACKEND": "x11",
            "QT_QPA_PLATFORM": "xcb",
            "GSETTINGS_BACKEND": "memory",
            "GTK_A11Y": "none",
            "NO_AT_BRIDGE": "1",
            "SDL_AUDIODRIVER": "dummy",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(probe_dir),
            PROBE_ENV: probe,
        })
        return env

    def launch(
        self,
        scenario: str,
        args: list[str],
        *,
        cwd: Path = REPO,
        env: dict[str, str] | None = None,
    ) -> Snapshot:
        """Start the app and wait for its start page to be drawn."""
        self.scenario = scenario
        probe = f"seito-check-{uuid.uuid4().hex}"
        app_env = self.app_env(scenario, probe) | (env or {})
        log = self.out / "logs" / f"{scenario}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, str(MAIN), "--ui", self.ui.name, *args]
        print(
            f"\n[{self.ui.name} {self.size}] {scenario}: python "
            f"{' '.join(command[1:])} (in {cwd})",
            flush=True,
        )
        with open(log, "wb") as handle:
            process = subprocess.Popen(
                command, cwd=cwd, env=app_env, stdout=handle,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
        self.app = AppProcess(process, ProbeClient(probe), log)
        self.origins.clear()
        started = time.monotonic()
        while time.monotonic() - started < WINDOW_TIMEOUT:
            if process.poll() is not None:
                break
            # Until the main loop runs, the probe accepts but can't answer.
            with contextlib.suppress(OSError, ValueError):
                snap = self.snap()
                xid = self.main_xid(snap)
                if xid and self.ui.page(snap) == "start" and (
                    self.x.painted(xid)
                ):
                    self.x.focus(xid)
                    self.record(
                        "window opens", True,
                        f"start page after {time.monotonic() - started:.1f} s",
                        self.shot("window open"),
                    )
                    return self.snap()
            time.sleep(0.25)
        self.record(
            "window opens", False,
            f"no start page after {time.monotonic() - started:.0f} s, "
            f"exit code {process.poll()}, log ends "
            f"{self.app.output()[-300:]!r}",
            self.shot("no window"),
        )
        raise StepFailed("the window did not open")

    def finish(self, how: str, close: Callable[[], object]) -> bool:
        """Close the window with `close` and time the process exit.

        An app that is still running afterwards is left running, so the
        scenario can look at what kept it open.
        """
        app = self.app
        if app is None:
            return False
        close()
        in_time, seconds, code = app.exit_within(EXIT_LIMIT)
        if in_time:
            evidence = f"process exited {seconds:.2f} s later, code {code}"
        else:
            titles = [window["title"] for window in self.snap().windows]
            evidence = (
                f"still running {EXIT_LIMIT:.0f} s after the close, "
                f"windows still open: {titles}"
            )
        self.record(
            f"close: {how}", in_time and code == 0, evidence,
            self.shot(f"after {how}"),
        )
        if in_time:
            self.end_app()
        return in_time

    def close_window(self, how: str) -> bool:
        """Close the main window and time the exit.

        `how` is "button" for the window's own close button (GTK draws it
        in the header bar), "ctrl+q" for the keyboard shortcut, or else a
        name for a window manager's close request.
        """
        if how == "button":
            button = self.need(self.ui.window_close, "window close button")
            return self.finish(
                "window close button", lambda: self.click(button),
            )
        if how == "ctrl+q":
            self.focus_main()
            return self.finish(
                "Ctrl+Q", lambda: self.x.key("q", ("Control_L",)),
            )
        xid = self.main_xid(self.snap())
        if xid is None:
            raise StepFailed("no main window to close")
        return self.finish(how, lambda: self.x.close_window(xid))

    def end_app(self) -> None:
        app, self.app = self.app, None
        if app is None:
            return
        if app.process.poll() is None:
            app.kill()
            self.record(
                "process ends", False, "had to be killed after the scenario",
            )
        problems = [
            line for line in app.output().splitlines()
            if "Traceback" in line or "Error in sitecustomize" in line
        ]
        self.record(
            "no tracebacks in the log", not problems,
            f"{problems[:3]}, see logs/{app.log.name}" if problems
            else "clean",
        )

    def run(self, scenario: Callable[[], None]) -> None:
        try:
            scenario()
        except StepFailed as error:
            print(f"  scenario stopped: {error}", flush=True)
        except Exception:
            traceback.print_exc()
            self.record(
                "checker itself", False,
                traceback.format_exc().strip().splitlines()[-1],
            )
        finally:
            self.end_app()

    # Steps shared by the scenarios

    def choose_mode(self, mode: str, control: str | None = None) -> None:
        label = self.ui.modes[mode]

        def find(snap: Snapshot) -> Widget | None:
            return snap.find("radio", label, page="start")

        radio = self.reveal(find, f"{label} radio")
        ink = self.click_text(radio)
        checked, snap = self.wait(lambda snap: state(find(snap), "checked"))
        shows, detail = self.ui.mode_shows(snap, mode)
        others = [
            other.text for other in snap.all("radio", page="start")
            if other.text != label and other.checked
        ]
        shot = self.shot(f"mode {mode}")
        if control:
            self.record(
                control, checked and shows and not others and ink > 0.01,
                f"clicked the text of {label!r} at "
                f"{(radio.text_rect or radio.rect).center} "
                f"({ink:.0%} ink): {'checked' if checked else 'NOT checked'}"
                f", {detail}" + (f", also checked {others}" if others else ""),
                shot,
            )

    def open_progress(self, find: Find, control: str) -> int | None:
        """Click a Progress button and read the dialog. Returns its rows."""
        button = self.need(find, "Progress button")
        action = self.click(button)
        dialog, _ = self.wait(self.ui.progress_dialog, timeout=8)
        if dialog is None:
            shot = self.shot("no progress")
            self.record(control, False, f"{action}: no dialog", shot)
            raise StepFailed("Progress did not open")
        self.focus_dialog("Progress")
        self.need(
            lambda snap: self.ui.dialog_close(snap, "Progress"),
            "Progress close button",
        )
        snap = self.snap()
        rows = self.ui.progress_rows(snap)
        chart = snap.find("chart", dialog="Progress")
        self.record(
            control, rows is not None,
            f"{action}: dialog open, "
            + ("empty state" if rows == 0 else f"{rows} rows")
            + (f", chart {chart.rect.width}x{chart.rect.height}" if chart
               else ", no chart"),
            self.shot("progress open"),
        )
        return rows

    def close_progress(self, how: str) -> None:
        if how == "escape":
            self.x.key("Escape")
            control, action = "Progress dialog: Escape", "pressed Escape"
        else:
            button = self.need(
                lambda snap: self.ui.dialog_close(snap, "Progress"),
                "Progress close button",
            )
            control = "Progress dialog: close button"
            action = self.click(button)
        gone, _ = self.wait(lambda snap: self.ui.progress_dialog(snap) is None)
        self.record(
            control, gone,
            f"{action}: dialog {'closed' if gone else 'still open'}",
            self.shot(f"progress closed {how}"),
        )
        if not gone:
            raise StepFailed("Progress did not close")
        self.focus_main()

    def answer_for(self, prompt: str) -> str:
        for word in self.words:
            if word.english == prompt:
                return word.kana
        raise StepFailed(f"no word has the prompt {prompt!r}")

    def wrong_for(self, prompt: str) -> str:
        word = next(word for word in self.words if word.english == prompt)
        return next(
            guess for guess in ("ぬぬぬ", "ゑゑゑ", "zzz")
            if self.words.match(word, guess) is None
        )

    def study_state(self, snap: Snapshot) -> tuple[Any, ...]:
        ui = self.ui
        return ui.page(snap), ui.done(snap), ui.mistakes(snap), ui.late(snap)

    def answer(self, text: str | None, submit: str, control: str) -> Snapshot:
        """Type an answer and send it with Enter or the Submit button.

        With `text` None the right answer for the prompt is typed.
        """
        entry = self.need(
            lambda snap: snap.find("entry", page="study"), "answer field",
        )
        prompt = self.need(self.ui.prompt, "prompt").text
        text = self.answer_for(prompt) if text is None else text
        before = self.study_state(self.snap())
        if not entry.focus:
            self.click(entry)
        self.x.type_text(text)
        typed = self.snap().find("entry", page="study")
        typed_text = typed.text if typed else None
        if submit == "enter":
            self.x.key("Return")
            action = "Enter"
        else:
            action = self.click(self.button("Submit", page="study"))
        changed, snap = self.wait(
            lambda snap: self.study_state(snap) != before,
        )
        finished = self.ui.page(snap) == "results"
        previous = snap.beside("Previous word", page="study")
        if not changed:
            outcome = "NOTHING HAPPENED"
        elif finished:
            outcome = "session over, results shown"
        else:
            outcome = (
                f"verdict {self.ui.verdict(snap)!r}, count "
                f"{self.ui.done(snap)}, mistakes {self.ui.mistakes(snap)}"
            )
        self.record(
            control,
            changed and typed_text == text
            and (finished or previous == prompt),
            f"{prompt!r}: typed {typed_text!r}, {action}: {outcome}",
            self.shot(control),
        )
        if not changed:
            raise StepFailed(f"{control} did nothing")
        return snap

    def start(self, how: str, control: str) -> Snapshot:
        """Start a session with the Start button or with Enter."""
        if how == "click":
            action = self.click(self.button("Start", page="start"))
        else:
            self.x.key("Return")
            action = "pressed Enter"
        prompt, snap = self.wait(
            lambda snap: self.ui.page(snap) == "study"
            and self.ui.prompt(snap),
        )
        if prompt:
            evidence = (
                f"{action}: study page, count {self.ui.done(snap)}, "
                f"prompt {prompt.text!r}"
            )
        else:
            dialogs = [dialog.text for dialog in snap.all("dialog")]
            evidence = f"{action}: on {self.ui.page(snap)}, dialogs {dialogs}"
        self.record(control, prompt, evidence, self.shot(control))
        if not prompt:
            raise StepFailed("the session did not start")
        self.focus_main()
        return snap

    def press(
        self, page: str, text: str, control: str,
        until: Callable[[Snapshot], Any],
    ) -> Snapshot:
        action = self.click(self.button(text, page=page))
        reached, snap = self.wait(until)
        where = self.ui.page(snap)
        title = self.ui.results_title(snap) if where == "results" else None
        self.record(
            control, reached,
            f"{action}: now on the {where} page"
            + (f" ({title})" if title else ""),
            self.shot(control),
        )
        if not reached:
            raise StepFailed(f"{control} did nothing")
        return snap

    def on_start_page(self, snap: Snapshot) -> bool:
        return self.ui.page(snap) == "start"

    # Scenarios

    def tour(self) -> None:
        """Every control on every screen, in the demo."""
        ui = self.ui
        self.launch("tour", ["--demo"])

        for mode in ("range", "difficult", "srs"):
            self.choose_mode(mode, f"mode radio: {mode}")
        self.check_boxes()
        self.length_controls()
        self.timer_controls()

        rows = self.open_progress(ui.start_progress, "Progress button (start)")
        self.close_progress("button")
        self.open_progress(ui.start_progress, "Progress button (start)")
        self.close_progress("escape")

        self.choose_mode("range")
        self.range_error()
        self.fill(self.field("From"), "1")
        self.fill(self.field("To"), "3")
        self.start("enter", "Enter in the To field")
        self.answer(None, "enter", "answer + Enter")

        before = self.study_state(self.snap())
        self.x.key("Return")
        time.sleep(0.5)
        after = self.study_state(self.snap())
        self.record(
            "Enter on an empty answer", after == before,
            f"ignored, state {after}" if after == before
            else f"changed {before} -> {after}",
            self.shot("blank enter"),
        )
        prompt = self.need(ui.prompt, "prompt").text
        snap = self.answer(self.wrong_for(prompt), "submit", "Submit button")
        self.record(
            "wrong answer marked wrong", ui.verdict(snap) == "Wrong",
            f"verdict {ui.verdict(snap)!r}, mistakes {ui.mistakes(snap)}",
        )
        for _ in range(8):
            if ui.page(snap) != "study":
                break
            snap = self.answer(None, "enter", "answer + Enter")
        title = ui.results_title(snap)
        self.record(
            "range session runs to the end", title == "Session complete",
            f"page {ui.page(snap)}, title {title!r}",
        )

        after_rows = self.open_progress(
            ui.results_progress, "Progress button (results)",
        )
        self.record(
            "finished session listed in Progress",
            rows is not None and after_rows == rows + 1,
            f"rows {rows} -> {after_rows}",
        )
        self.close_progress("button")
        self.press(
            "results", "Continue", "Continue button", self.on_start_page,
        )

        self.choose_mode("srs")
        self.toggle_timer("timer switch on again")
        self.start("click", "Start button")
        self.time_out()
        self.answer(None, "enter", "answer + Enter")
        self.press(
            "study", "Stop", "Stop button (after answers)",
            lambda snap: ui.results_title(snap) == "Session stopped",
        )
        self.press(
            "results", "Continue", "Continue button", self.on_start_page,
        )
        self.toggle_timer("timer switch off again")

        self.difficult_session()
        self.choose_mode("srs")
        dialogs = [dialog.text for dialog in self.snap().all("dialog")]
        self.record(
            "no unexpected dialogs", not dialogs,
            f"open: {dialogs}" if dialogs else "none open",
        )
        self.close_window(
            "button" if ui.window_close(self.snap())
            else "window manager close",
        )

    def check_boxes(self) -> None:
        """Click the text of every category check box, twice."""
        boxes = sorted(
            self.ui.categories(self.snap()), key=lambda box: box.rect.y,
        )
        for check in boxes:
            name = check.text.split(" (")[0]

            def find(snap: Snapshot, text: str = check.text) -> Widget | None:
                return snap.find("check", text, page="start")

            for turn in (1, 2):
                box = self.reveal(find, f"{name} check box")
                ink = self.click_text(box)
                flipped, now = self.wait_state(
                    find, "checked", not box.checked,
                )
                where = (box.text_rect or box.rect).center
                self.record(
                    f"category check box {name!r}", flipped and ink > 0.01,
                    f"clicked the text at {where} ({ink:.0%} ink): "
                    f"{box.checked} -> {now}",
                    self.shot(f"category {name} {turn}"),
                )

    def length_controls(self) -> None:
        """The session length's arrow buttons and typing into it."""

        def spin(snap: Snapshot) -> Widget | None:
            return snap.find("spin", page="start")

        for part, step in (("up", 1), ("down", -1)):
            box = self.reveal(spin, "session length")
            arrow = getattr(box, part)
            if arrow is None or box.value is None:
                raise StepFailed(f"session length has no {part} button")
            self.x.click(*arrow.center)
            changed, now = self.wait_state(spin, "value", box.value + step)
            self.record(
                f"session length {'+' if step > 0 else '-'} button", changed,
                f"clicked {arrow}: {box.value:g} -> {now}",
                self.shot(f"length {part}"),
            )
        self.fill(self.reveal(spin, "session length"), "5")
        self.x.key("Return")
        typed, now = self.wait_state(spin, "value", 5)
        self.record(
            "session length typed", typed, f"typed 5, Enter: value {now}",
            self.shot("length typed"),
        )

    def timer_controls(self) -> None:
        """The timer's switch and time per word: on, Hard, then off."""
        ui = self.ui
        toggle = self.reveal(ui.timer_toggle, "timer switch")
        choice = self.need(ui.timer_choice, "time per word")
        self.record(
            "timer off by default",
            toggle.checked is False and not choice.sensitive
            and choice.text == TIMER_DEFAULT,
            f"switch {'on' if toggle.checked else 'off'}, time per word "
            f"{choice.text!r}, "
            f"{'enabled' if choice.sensitive else 'grayed out'}",
        )
        self.toggle_timer("timer switch on")
        action = self.click(self.reveal(ui.timer_choice, "time per word"))
        # Hard is the last in the list. GTK opens the list with no row
        # focused and Qt on Medium, so Down would land on different rows.
        time.sleep(0.5)
        self.x.key("End")
        self.x.key("Return")
        chosen, now = self.wait_state(ui.timer_choice, "text", TIMER_HARD)
        self.record(
            "time per word drop-down", chosen,
            f"{action}, End, Enter: {now!r}", self.shot("time per word"),
        )
        self.toggle_timer("timer switch off")

    def toggle_timer(self, control: str) -> None:
        """Click the timer's switch. The time per word follows it."""
        ui = self.ui
        toggle = self.reveal(ui.timer_toggle, "timer switch")
        on = not toggle.checked
        ink = self.click_text(toggle)
        flipped, snap = self.wait(
            lambda snap: state(ui.timer_toggle(snap), "checked") == on,
        )
        choice = ui.timer_choice(snap)
        follows = state(choice, "sensitive") == on
        self.record(
            control, flipped and follows,
            f"clicked {toggle.describe()} ({ink:.0%} ink): timer "
            f"{'on' if on else 'off'}{'' if flipped else ' NOT reached'}, "
            f"time per word "
            f"{'enabled' if state(choice, 'sensitive') else 'grayed out'}",
            self.shot(control),
        )
        if not flipped:
            raise StepFailed(f"{control} did nothing")

    def time_out(self) -> None:
        """Type an answer, don't send it, and let the time run out."""
        ui = self.ui
        entry = self.need(
            lambda snap: snap.find("entry", page="study"), "answer field",
        )
        prompt = self.need(ui.prompt, "prompt").text
        full = self.need(ui.timer_bar, "timer bar")
        if not entry.focus:
            self.click(entry)
        self.x.type_text("zzz")
        before = full.value or 0.0
        after = self.need(ui.timer_bar, "timer bar").value or 0.0
        self.record(
            "timer bar drains", before > after,
            f"{before:.2f} -> {after:.2f} of the time left",
        )
        late, snap = self.wait(
            lambda snap: ui.late(snap) == 1, timeout=HARD_SECONDS + 3,
        )
        field = snap.find("entry", page="study")
        previous = snap.beside("Previous word", page="study")
        self.record(
            "time runs out",
            late and ui.verdict(snap) == TOO_SLOW
            and state(field, "text") == "" and previous == prompt,
            f"{prompt!r}: typed 'zzz', not sent: verdict "
            f"{ui.verdict(snap)!r}, late {ui.late(snap)}, answer field "
            f"{state(field, 'text')!r}, previous word {previous!r}",
            self.shot("time out"),
        )
        if not late:
            raise StepFailed("the time never ran out")

    def range_error(self) -> None:
        """From larger than To must bring up an error that can be closed."""
        self.fill(self.field("From"), "20")
        self.fill(self.field("To"), "10")
        snap = self.snap()
        fields = tuple(
            state(self.ui.entry(snap, name), "text") for name in ("From", "To")
        )
        self.record(
            "From and To fields", fields == ("20", "10"),
            f"typed 20 and 10: From {fields[0]!r}, To {fields[1]!r}",
        )
        action = self.click(self.button("Start", page="start"))
        alert, snap = self.wait(
            lambda snap: snap.find("dialog", "Can't start"),
        )
        self.record(
            "Start with From > To", alert and "larger" in alert.body,
            f"{action}: dialog {alert.text!r} says {alert.body!r}" if alert
            else f"{action}: no dialog, page {self.ui.page(snap)}",
            self.shot("range error"),
        )
        if not alert:
            raise StepFailed("no error dialog")
        self.focus_dialog("Can't start")
        action = self.click(self.button("OK", dialog="Can't start"))
        gone, _ = self.wait(
            lambda snap: snap.find("dialog", "Can't start") is None,
        )
        self.record(
            "error dialog OK button", gone,
            f"{action}: dialog {'closed' if gone else 'still open'}",
            self.shot("error closed"),
        )
        self.focus_main()

    def difficult_session(self) -> None:
        """Start the difficult words and stop before answering."""
        self.choose_mode("difficult")
        action = self.click(self.button("Start", page="start"))
        _, snap = self.wait(
            lambda snap: self.ui.page(snap) == "study"
            or snap.find("dialog", "Can't start"),
        )
        if snap.find("dialog", "Can't start"):
            self.record(
                "Start button (difficult words)", True,
                f"{action}: no difficult words yet, error dialog shown",
                self.shot("difficult"),
            )
            self.focus_dialog("Can't start")
            self.click(self.button("OK", dialog="Can't start"))
        else:
            self.record(
                "Start button (difficult words)",
                self.ui.page(snap) == "study",
                f"{action}: now on the {self.ui.page(snap)} page",
                self.shot("difficult"),
            )
            self.press(
                "study", "Stop", "Stop button (no answers)",
                self.on_start_page,
            )
        self.focus_main()

    def close_with_progress(self) -> None:
        """Close the main window while Progress is still open."""
        self.launch("close-with-progress", ["--demo"])
        self.open_progress(self.ui.start_progress, "Progress button (start)")
        if self.close_window("window manager close, Progress open"):
            return
        # Still open: see whether closing Progress first lets it go.
        self.focus_dialog("Progress")
        self.close_progress("escape")
        self.close_window("window manager close, after closing Progress")

    def empty_folder(self, data_dir: Path) -> None:
        """A first run on an empty data folder, closed mid-session."""
        snap = self.launch("empty-folder", ["--data-dir", str(data_dir)])
        numbers = [
            label.text for label in snap.all("label", page="start")
            if re.fullmatch(r"\d+%?|-", label.text)
        ]
        contents = sorted(path.name for path in data_dir.iterdir())
        self.record(
            "empty data folder: start page", self.ui.page(snap) == "start",
            f"numbers on the start page {numbers}, folder holds {contents}",
        )
        rows = self.open_progress(
            self.ui.start_progress, "Progress button (no history)",
        )
        self.record(
            "Progress with no history", rows == 0,
            "empty state shown" if rows == 0 else f"{rows} rows",
        )
        self.close_progress("escape")
        self.start("click", "Start button")
        self.answer(None, "enter", "answer + Enter")
        self.answer(None, "enter", "answer + Enter")
        self.close_window("window manager close")
        contents = sorted(path.name for path in data_dir.iterdir())
        self.record(
            "data folder written", "seito.db" in contents,
            f"folder holds {contents}",
        )

    def second_launch(self, data_dir: Path) -> None:
        """Start again on the folder the last run closed mid-session."""
        self.launch("second-launch", ["--data-dir", str(data_dir)])
        rows = self.open_progress(
            self.ui.start_progress, "Progress button (start)",
        )
        self.record(
            "session closed mid-way was saved", rows == 1,
            f"{rows} row(s) in Progress after the relaunch",
        )
        self.close_progress("button")
        self.close_window("ctrl+q")

    def from_root(self) -> None:
        """Launch from / so nothing can lean on the current folder."""
        self.launch("from-root", ["--demo"], cwd=Path("/"))
        self.start("click", "Start button")
        self.answer(None, "enter", "answer + Enter")
        self.close_window("window manager close")
        complaints = [
            line for line in self.log_lines("from-root")
            if "Can't load" in line or "Sound is off" in line
        ]
        self.record(
            "sounds load when started from /", not complaints,
            str(complaints) if complaints else "no sound warnings in the log",
        )

    def no_audio(self) -> None:
        """An audio driver that does not exist must not stop the app."""
        env = {"SDL_AUDIODRIVER": "nosuchdriver"}
        self.launch("no-audio", ["--demo"], env=env)
        self.start("click", "Start button")
        self.answer(None, "enter", "answer + Enter")
        self.close_window("window manager close")
        line = next(
            (
                line for line in self.log_lines("no-audio")
                if "Sound is off" in line
            ),
            None,
        )
        self.record(
            "SDL_AUDIODRIVER=nosuchdriver", line is not None,
            f"started and answered, log says {line!r}" if line
            else "no 'Sound is off' line in the log",
        )

    def run_all(self, only: list[str] | None = None) -> None:
        data_dir = self.out / "empty-data"
        if data_dir.exists():
            shutil.rmtree(data_dir)
        data_dir.mkdir(parents=True)
        scenarios: dict[str, Callable[[], None]] = {
            "tour": self.tour,
            "close-with-progress": self.close_with_progress,
            "empty-folder": lambda: self.empty_folder(data_dir),
            "second-launch": lambda: self.second_launch(data_dir),
            "from-root": self.from_root,
            "no-audio": self.no_audio,
        }
        for name, scenario in scenarios.items():
            if not only or name in only:
                self.run(scenario)
        self.scenario = "all"
        leftovers = sorted(
            str(path.relative_to(self.out))
            for path in (self.out / "env").glob("*/tmp/seito-demo-*")
        )
        self.record(
            "demo folders removed on exit", not leftovers,
            f"left behind {leftovers}" if leftovers else "none left behind",
        )


@contextlib.contextmanager
def private_bus(folder: Path) -> Iterator[str]:
    """A session bus of our own, so app ids never meet a real session."""
    name = f"seito-check-{uuid.uuid4().hex}"
    config = folder / "bus.conf"
    config.write_text(BUS_CONFIG.format(name=name), encoding="utf-8")
    daemon = subprocess.Popen(
        [
            "dbus-daemon", f"--config-file={config}", "--nofork",
            "--print-address",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        address = daemon.stdout.readline().strip() if daemon.stdout else ""
        if not address:
            raise RuntimeError("dbus-daemon did not start")
        yield address
    finally:
        daemon.terminate()
        daemon.wait(timeout=5)


def run_worker(
    ui_name: str, size: str, out: Path, only: list[str] | None,
) -> int:
    if os.environ.get(WORKER_ENV) != "1" or not os.environ.get("DISPLAY"):
        print("--worker is for the script's own xvfb-run", file=sys.stderr)
        return 2
    x = XServer()
    if x.mapped_windows():
        print("refusing to run: the display has windows", file=sys.stderr)
        return 2
    sys.path.insert(0, str(REPO))
    from seito.words import WordList

    out.mkdir(parents=True, exist_ok=True)
    ui = GtkUi() if ui_name == "gtk" else QtUi()
    with private_bus(out) as bus:
        worker = Worker(ui, size, out, x, bus, WordList.load())
        worker.run_all(only)
    report = [asdict(result) for result in worker.results]
    (out / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8",
    )
    return 0


# ----------------------------------------------------------------------
# Driver: one xvfb-run per toolkit and size, then the summary
# ----------------------------------------------------------------------


def summarize(runs: dict[str, list[Result] | None]) -> tuple[str, bool]:
    """A control-by-run table, the failures, and whether all passed."""
    controls: dict[str, dict[str, list[Result]]] = {}
    for run, results in runs.items():
        for result in results or []:
            per_run = controls.setdefault(result.control, {})
            per_run.setdefault(run, []).append(result)
    width = max((len(control) for control in controls), default=10)
    lines = [
        "control".ljust(width) + "  "
        + "  ".join(name.ljust(15) for name in runs),
    ]
    failures: list[str] = []
    for control, per_run in controls.items():
        cells = []
        for run, results in runs.items():
            found = per_run.get(run, [])
            if results is None:
                cell = "no run"
            elif not found:
                cell = "-"
            elif all(result.ok for result in found):
                cell = f"works ({len(found)})" if len(found) > 1 else "works"
            else:
                cell = "BROKEN"
                failures.extend(
                    f"{run} [{result.scenario}] {control}: {result.evidence}"
                    + (f" ({result.shot})" if result.shot else "")
                    for result in found if not result.ok
                )
            cells.append(cell.ljust(15))
        lines.append(control.ljust(width) + "  " + "  ".join(cells))
    if failures:
        lines += ["", "Failures:", *failures]
    passed = not failures and None not in runs.values()
    return "\n".join(lines), passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ui", nargs="+", choices=UIS, default=list(UIS))
    parser.add_argument(
        "--size", nargs="+", default=list(SIZES), metavar="WxH",
    )
    parser.add_argument(
        "--scenario", nargs="+", choices=SCENARIOS,
        help="run only these scenarios (default: all)",
    )
    parser.add_argument(
        "--out", type=Path,
        help="folder for screenshots, logs and the throwaway app folders "
        "(default: a new temporary folder)",
    )
    parser.add_argument(
        "--worker", action="store_true", help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    for size in args.size:
        if not re.fullmatch(r"\d+x\d+", size):
            parser.error(f"--size wants WIDTHxHEIGHT, got {size!r}")
    if args.worker:
        return run_worker(args.ui[0], args.size[0], args.out, args.scenario)

    for tool in ("xvfb-run", "Xvfb", "dbus-daemon"):
        if shutil.which(tool) is None:
            parser.error(f"{tool} is needed and was not found")
    out = args.out or Path(tempfile.mkdtemp(prefix="seito-buttons-"))
    out = out.resolve()
    hidden = ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
    env = {
        key: value for key, value in os.environ.items() if key not in hidden
    }
    env[WORKER_ENV] = "1"
    runs: dict[str, list[Result] | None] = {}
    for ui in args.ui:
        for size in args.size:
            name = f"{ui} {size}"
            folder = out / f"{ui}-{size}"
            if folder.exists():
                shutil.rmtree(folder)
            command = [
                "xvfb-run", "-a", "-s", f"-screen 0 {size}x24",
                sys.executable, str(Path(__file__).resolve()), "--worker",
                "--ui", ui, "--size", size, "--out", str(folder),
            ]
            if args.scenario:
                command += ["--scenario", *args.scenario]
            completed = subprocess.run(
                command, env=env, timeout=1800, check=False,
            )
            report = folder / "results.json"
            if completed.returncode != 0 or not report.exists():
                print(
                    f"{name}: worker failed, exit code {completed.returncode}",
                    file=sys.stderr,
                )
                runs[name] = None
                continue
            items = json.loads(report.read_text(encoding="utf-8"))
            runs[name] = [Result(**item) for item in items]
    table, passed = summarize(runs)
    print(f"\n{table}\n\nScreenshots and logs: {out}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

"""GTK 4 and libadwaita interface.

One window holds the start, study and results pages in a Gtk.Stack under
a shared header bar. Progress opens in an Adw.Dialog with the chart and
the session history, Words in another with every word and its schedule.
Signal handlers go through `guarded`, so an error ends up in a dialog
instead of leaving a button that silently does nothing.
"""

from __future__ import annotations

import functools
import logging
import signal
import string
import sys
import traceback
import unicodedata
from collections.abc import Callable, Iterable
from datetime import date
from typing import TYPE_CHECKING, Any, TypeVar

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import (  # noqa: E402
    Adw,
    Gdk,
    Gio,
    GLib,
    Graphene,
    GObject,
    Gtk,
    Pango,
)

from seito import labels, theme  # noqa: E402
from seito.session import (  # noqa: E402
    MAX_LENGTH,
    MIN_LENGTH,
    AnswerResult,
    Countdown,
    HistoryNotSaved,
    Overview,
    Session,
    SessionError,
    SessionSummary,
    Settings,
    Show,
    Status,
    WordRow,
    difficult_rows,
    word_row_matches,
)
from seito.store import Mode, SessionRecord, StoreError  # noqa: E402
from seito.words import CATEGORY_NAMES  # noqa: E402

if TYPE_CHECKING:
    from seito.app import AppContext

log = logging.getLogger(__name__)

# Without a Japanese font named first, fontconfig often picks the Korean or
# Chinese cut of Noto CJK for kanji, which draws many of them differently.
JAPANESE_FONTS = (
    "Noto Sans CJK JP",
    "Noto Sans JP",
    "Source Han Sans JP",
    "IPAexGothic",
    "IPAGothic",
)
# The interface font is pinned, so the type scale looks the same everywhere.
UI_FONT = "Adwaita Sans"
# For systems older than Adwaita Sans, so Latin text keeps a Latin font
# rather than falling through to a Japanese font's Latin letters.
LATIN_FONTS = ("Cantarell", "Noto Sans")
DEFAULT_SIZE = (1000, 640)
# Breakpoints need a minimum size. A small one leaves a tiling window
# manager free; the pages scroll instead.
MIN_SIZE = (400, 350)
# Below this width each page's panes stack.
NARROW = "max-width: 760sp"
# The companion pane beside each page's main pane.
SIDE_WIDTH = 340
# Bubbles in a row of the session card, so it reads in tens.
BUBBLES_PER_ROW = 10
# A bubble's column: its 22px circle and the gap to the next one.
BUBBLE_PITCH = 38
# The answer state whose color each of the session's counts takes.
COUNT_STATES = {"right": "correct", "missed": "wrong", "late": "late"}
# Finished sessions on the start page. Drop the last when the panes stack.
RECENT_ROWS = 4
# Words previewed in the Difficult words scope.
DIFFICULT_ROWS = 5
# How often the answer timer's bar moves on, in milliseconds.
TIMER_TICK = 50
# Wait after a keystroke in the range fields before counting the range.
SCOPE_DELAY = 300

# libadwaita's own colors. The named colors serve libadwaita 1.5, the
# variables 1.6 and later.
NAMED_COLORS_CSS = """
@define-color window_bg_color $window;
@define-color window_fg_color $text;
@define-color view_bg_color $surface;
@define-color view_fg_color $text;
@define-color card_bg_color $surface;
@define-color card_fg_color $text;
@define-color headerbar_bg_color $window;
@define-color headerbar_fg_color $text;
@define-color dialog_bg_color $window;
@define-color dialog_fg_color $text;
@define-color popover_bg_color $surface;
@define-color popover_fg_color $text;
@define-color accent_bg_color $accent_bg;
@define-color accent_fg_color $on_accent;
@define-color accent_color $accent;
@define-color success_color $right;
@define-color error_color $wrong;
@define-color warning_color $late;
"""
# GTK before 4.16 has no custom properties and warns about each one.
VARIABLES_CSS = """
:root {
  --window-bg-color: $window;
  --window-fg-color: $text;
  --view-bg-color: $surface;
  --view-fg-color: $text;
  --card-bg-color: $surface;
  --card-fg-color: $text;
  --headerbar-bg-color: $window;
  --headerbar-fg-color: $text;
  --dialog-bg-color: $window;
  --dialog-fg-color: $text;
  --popover-bg-color: $surface;
  --popover-fg-color: $text;
  --accent-bg-color: $accent_bg;
  --accent-fg-color: $on_accent;
  --accent-color: $accent;
  --success-color: $right;
  --error-color: $wrong;
  --warning-color: $late;
}
"""

RULES = """
.seito-muted { color: $muted; }
.seito-surface-probe { color: $surface; }
.seito-eyebrow {
  font-size: 9pt;
  font-weight: 700;
  letter-spacing: 1px;
  color: $muted;
}
.seito-caption { font-size: 9.5pt; color: $muted; }

.seito-hero, .seito-stage, .seito-session-card, .seito-feedback,
.seito-scope, .seito-card-pad {
  background-color: $surface;
  border: 1px solid $border;
  border-radius: 18px;
}
.seito-hero { padding: 20px 22px; }
.seito-stage { padding: 10px 32px; }
.seito-session-card { padding: 16px 20px; }
.seito-feedback { padding: 16px 20px; }
.seito-scope { padding: 16px 18px; }
.seito-card-pad { padding: 14px 16px; }

.seito-hero-number { font-size: 30pt; font-weight: 800; color: $accent; }
.seito-next { font-weight: 600; }
separator.seito-hero-divider {
  background: none;
  min-height: 0;
  border-top: 1px dashed $divider;
  margin: 14px 0 12px 0;
}

.seito-tile {
  background-color: $surface;
  border: 1px solid $border;
  border-radius: 14px;
  padding: 12px 14px;
}
.seito-tile-number { font-size: 18pt; font-weight: 700; }
.seito-tile-total { font-size: 11pt; font-weight: 600; color: $muted; }
.seito-tile-caption { font-size: 9.5pt; color: $muted; }

progressbar.seito-thin > trough,
progressbar.seito-thin > trough > progress {
  min-height: 6px;
  border-radius: 999px;
}
progressbar.seito-thin > trough { background-color: $raised; }
progressbar.seito-thin > trough > progress {
  background-color: $accent_bg;
  border: none;
}
progressbar.seito-meter > trough,
progressbar.seito-meter > trough > progress { min-height: 4px; }
progressbar.seito-timer > trough > progress {
  transition: background-color 200ms ease-out;
}
progressbar.seito-timer-low > trough > progress { background-color: $late; }

.seito-segmented {
  background-color: $raised;
  border-radius: 999px;
  padding: 3px;
}
.seito-segmented > button {
  background: none;
  box-shadow: none;
  border-radius: 999px;
  min-height: 30px;
  padding: 0 14px;
  font-weight: 600;
  color: $muted;
}
.seito-segmented > button:hover { color: $text; }
.seito-segmented > button:checked,
.seito-segmented > button:checked:hover {
  background-color: $toggle_on;
  color: $toggle_text;
  box-shadow: 0 1px 3px $shade;
}
.seito-segmented > button:checked > label { color: $toggle_text; }
.seito-segmented.compact > button { padding: 0 12px; }

button.seito-start {
  min-height: 28px;
  padding: 10px 24px;
  font-size: 12pt;
  font-weight: 700;
}
list.seito-groups > row { padding: 7px 16px 8px 14px; }
.seito-session-group list.boxed-list, list.seito-groups {
  box-shadow: none;
  border: 1px solid $border;
  border-radius: 14px;
}
row .subtitle, windowtitle .subtitle { opacity: 1; color: $muted; }
.seito-tiles > flowboxchild, .seito-session-words > flowboxchild { padding: 0; }
.seito-group-meter { margin-left: 26px; margin-top: 4px; }
.seito-count { font-weight: 600; }
.seito-word-pill {
  background-color: $raised;
  border-radius: 999px;
  padding: 3px 14px 3px 12px;
}
.seito-result-tiles .seito-tile {
  padding: 8px 10px;
  border-radius: 12px;
  background-color: $raised;
  border: none;
}
.seito-review:focus-visible {
  outline: 2px solid $accent;
  outline-offset: 2px;
  border-radius: 6px;
}
progressbar.seito-score > trough > progress { background-color: $right; }

.seito-strip { font-weight: 700; }
.seito-prompt { font-size: 36pt; font-weight: 800; }
.seito-prompt-hint { font-size: 11.5pt; color: $muted; }
entry.seito-answer {
  min-height: 54px;
  border-radius: 14px;
  font-family: "Noto Sans CJK JP", "Noto Sans JP", sans-serif;
  font-size: 21pt;
  font-weight: 500;
  background-color: $raised;
}

button.seito-stage-button {
  min-height: 40px;
  padding: 0 30px;
  font-size: 11.5pt;
}
.seito-typed { font-size: 14pt; }
.seito-typed.wrong { color: $wrong; }
.seito-typed.late { color: $muted; }

.seito-verdict {
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 9.5pt;
  font-weight: 700;
}
.seito-verdict.correct { background-color: $right_tint; color: $right; }
.seito-verdict.wrong { background-color: $wrong_tint; color: $wrong; }
.seito-verdict.late { background-color: $late_tint; color: $late; }
.seito-verdict.again { background-color: $accent_tint; color: $accent; }
.seito-previous { font-size: 14pt; font-weight: 600; }

.seito-jp-display {
  font-family: "Noto Sans CJK JP", "Noto Sans JP", sans-serif;
  font-size: 33pt;
  font-weight: 700;
}
.seito-kana {
  font-family: "Noto Sans CJK JP", "Noto Sans JP", sans-serif;
  font-size: 14pt;
}
.seito-jp-cell {
  font-family: "Noto Sans CJK JP", "Noto Sans JP", sans-serif;
  font-size: 12pt;
  font-weight: 500;
}
.seito-jp {
  font-family: "Noto Sans CJK JP", "Noto Sans JP", sans-serif;
  font-weight: 500;
}

.seito-dot {
  min-width: 8px;
  min-height: 8px;
  border-radius: 999px;
  background-color: $muted;
}
.seito-bubble {
  min-width: 22px;
  min-height: 22px;
  border-radius: 999px;
  background-color: $slot;
}
.seito-dot.correct, .seito-bubble.correct { background-color: $right; }
.seito-dot.wrong, .seito-bubble.wrong { background-color: $wrong; }
.seito-dot.late, .seito-bubble.late { background-color: $late; }
.seito-dot.again { background-color: $accent; }

list.seito-recent, list.seito-recent > row,
list.seito-missed, list.seito-missed > row { background: none; }
list.seito-recent > row { padding: 3px 0; min-height: 24px; }
.seito-session-number { font-size: 15pt; font-weight: 700; }
.seito-session-number.correct { color: $right; }
.seito-session-number.wrong { color: $wrong; }
.seito-session-number.late { color: $late; }

.seito-display { font-size: 54pt; font-weight: 800; color: $text; }
.seito-display.correct { color: $right; }
.seito-display.late { color: $late; }
.seito-miss-count { font-weight: 600; color: $wrong; }
.seito-miss-count.late { color: $late; }
list.seito-missed > row { padding: 4px 2px; min-height: 24px; }
list.seito-missed > row:not(:last-child) { border-bottom: 1px solid $border; }

.seito-chip {
  min-height: 22px;
  padding: 1px 10px;
  border-radius: 999px;
  font-size: 9.5pt;
  font-weight: 600;
}
.seito-chip.new { background-color: $raised; color: $muted; }
.seito-chip.learning { background-color: $accent_tint; color: $accent; }
.seito-chip.due { background-color: $late_tint; color: $late; }
.seito-chip.difficult { background-color: $wrong_tint; color: $wrong; }
.seito-chip.mastered { background-color: $right_tint; color: $right; }

columnview.data-table > header > button > box { color: $muted; font-weight: 700; }
columnview.data-table > listview > row { min-height: 34px; }
.seito-tiles.compact .seito-tile { padding: 8px 14px; border-radius: 12px; }
.seito-tiles.compact .seito-tile-number { font-size: 15pt; }
.seito-chart-card { padding: 12px 16px 8px 16px; }
.seito-history-card { padding: 4px 8px; }
.seito-history-card columnview.data-table > listview > row { min-height: 29px; }
.seito-card-pad columnview, .seito-card-pad scrolledwindow { background: none; }
"""

HandlerT = TypeVar("HandlerT", bound=Callable[..., Any])

_css_provider: Gtk.CssProvider | None = None
# The desktop theme in use, None for Seito's own look.
_palette: theme.Palette | None = None
# Whether the color scheme was set from a desktop theme's mode.
_theme_forced_scheme = False
_theme_monitor: Gio.FileMonitor | None = None
# Called after a desktop theme switch, once the CSS is reloaded.
_theme_listeners: list[Callable[[], None]] = []
_close_hook_installed = False
# More dialogs than the app ever stacks, so a dialog that refuses to close
# can't keep the close hook looping.
_MAX_DIALOGS = 8


def guarded(handler: HandlerT) -> HandlerT:
    """Run a signal handler and pass any error to `self.report_error`.

    Without this, PyGObject prints the traceback to the terminal and the
    button that triggered it just looks dead.
    """

    @functools.wraps(handler)
    def wrapper(self: Any, *args: Any) -> Any:
        try:
            return handler(self, *args)
        except Exception as error:
            self.report_error(error)
            return None

    return wrapper  # type: ignore[return-value]


def _font_css() -> str:
    """The pinned interface font, with a Japanese font before any other."""
    listed = ", ".join(
        f'"{item}"' for item in (UI_FONT, *LATIN_FONTS, *JAPANESE_FONTS)
    )
    return f"window, dialog {{ font-family: {listed}, sans-serif; }}\n"


def active_tokens() -> dict[str, str]:
    """The tokens the window is drawn with right now."""
    return theme.tokens(Adw.StyleManager.get_default().get_dark(), _palette)


def _theme_css() -> str:
    variables = (Gtk.get_major_version(), Gtk.get_minor_version()) >= (4, 16)
    css = NAMED_COLORS_CSS + (VARIABLES_CSS if variables else "") + RULES
    return string.Template(css).substitute(active_tokens())


def _install_css(display: Gdk.Display) -> None:
    global _css_provider
    if _css_provider is not None:
        return
    provider = _css_provider = Gtk.CssProvider()
    manager = Adw.StyleManager.get_default()

    def load(*_args: Any) -> None:
        provider.load_from_string(_font_css() + _theme_css())

    def switch() -> None:
        dark = manager.get_dark()
        _follow_palette(manager)
        # A flip of light and dark has reloaded it through notify::dark.
        if manager.get_dark() == dark:
            load()
        for listener in list(_theme_listeners):
            listener()

    _follow_palette(manager)
    load()
    manager.connect("notify::dark", load)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )
    _watch_theme(switch)


def _follow_palette(manager: Adw.StyleManager) -> None:
    """Read the desktop theme and take its mode while one is active; back
    to the system's setting once there is none."""
    global _palette, _theme_forced_scheme
    _palette = theme.desktop_palette()
    if _palette is not None:
        _theme_forced_scheme = True
        manager.set_color_scheme(
            Adw.ColorScheme.FORCE_DARK if _palette.dark
            else Adw.ColorScheme.FORCE_LIGHT,
        )
    elif _theme_forced_scheme:
        _theme_forced_scheme = False
        manager.set_color_scheme(Adw.ColorScheme.DEFAULT)


def _watch_theme(switch: Callable[[], None]) -> None:
    """Call `switch` shortly after the picker flips the theme folder."""
    global _theme_monitor
    folder = theme.current_dir()
    watched = Gio.File.new_for_path(str(folder.parent))
    try:
        _theme_monitor = watched.monitor_directory(
            Gio.FileMonitorFlags.WATCH_MOVES, None,
        )
    except GLib.Error as error:
        log.info("Not watching the desktop theme: %s", error.message)
        return
    pending = [0]

    def fire() -> bool:
        pending[0] = 0
        switch()
        return GLib.SOURCE_REMOVE

    def on_changed(_monitor: Any, file: Gio.File, other: Gio.File | None, _event: Any) -> None:
        names = {file.get_basename(), other.get_basename() if other else None}
        # A folder missing at launch reports only itself when it appears,
        # with the theme maybe already in it.
        if folder.name not in names and not file.equal(watched):
            return
        # The picker writes in several steps; act once they settle.
        if pending[0]:
            GLib.source_remove(pending[0])
        pending[0] = GLib.timeout_add(theme.SETTLE_MS, fire)

    _theme_monitor.connect("changed", on_changed)


def _close_dialogs_first(window: Gtk.Window) -> bool:
    """Close-request hook: drop a main window's dialogs so it can close.

    libadwaita connects a close-request handler of its own before any of
    ours, and that handler closes an open dialog and keeps the window, so
    closing the window with Progress open would not quit. Emission hooks
    run before every handler.
    """
    if isinstance(window, SeitoWindow):
        for _ in range(_MAX_DIALOGS):
            dialog = window.get_visible_dialog()
            if dialog is None:
                break
            dialog.force_close()
    return True


def _install_close_hook() -> None:
    global _close_hook_installed
    if not _close_hook_installed:
        GObject.add_emission_hook(
            Gtk.Window, "close-request", _close_dialogs_first,
        )
        _close_hook_installed = True


def _add_close_keys(widget: Gtk.Widget, window: Gtk.Window) -> None:
    """Ctrl+W runs window.close from `widget`, Ctrl+Q closes `window`.

    On the widget rather than as application accels, which newer
    libadwaita doesn't fire while a dialog is open and 1.5 sends to the
    window behind the dialog.
    """

    def quit_window(*_args: Any) -> bool:
        window.close()
        return True

    keys = Gtk.ShortcutController()
    keys.add_shortcut(Gtk.Shortcut(
        trigger=Gtk.ShortcutTrigger.parse_string("<Control>w"),
        action=Gtk.NamedAction.new("window.close"),
    ))
    keys.add_shortcut(Gtk.Shortcut(
        trigger=Gtk.ShortcutTrigger.parse_string("<Control>q"),
        action=Gtk.CallbackAction.new(quit_window),
    ))
    widget.add_controller(keys)


def _close_like_a_window(dialog: Adw.Dialog, window: Gtk.Window) -> None:
    """Make window.close inside a dialog close the dialog.

    libadwaita 1.5 wires the close button of a dialog's header bar to
    window.close, which with the close hook above would close the main
    window. Ctrl+W in the dialog goes the same way, Ctrl+Q still closes
    the window.
    """
    close = Gio.SimpleAction.new("close", None)
    close.connect("activate", lambda *_args: dialog.close())
    actions = Gio.SimpleActionGroup()
    actions.add_action(close)
    dialog.insert_action_group("window", actions)
    _add_close_keys(dialog, window)


def _unix_signal_add(
    priority: int, number: int, handler: Callable[[], bool],
) -> int:
    """GLibUnix.signal_add where it exists, else GLib.unix_signal_add.

    Newer PyGObject deprecates the GLib name. Older releases, such as
    Ubuntu 24.04's, have only that one, even where GLib already ships the
    GLibUnix namespace without signal_add in it.
    """
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
    except (ImportError, ValueError):
        GLibUnix = None
    if GLibUnix is not None and hasattr(GLibUnix, "signal_add"):
        return GLibUnix.signal_add(priority, number, handler)
    return GLib.unix_signal_add(priority, number, handler)


def _surface_hex() -> str:
    """The theme's card surface as #rrggbb, read through a probe label."""
    rgba = Gtk.Label(css_classes=["seito-surface-probe"]).get_color()
    return "#" + "".join(
        f"{round(channel * 255):02x}"
        for channel in (rgba.red, rgba.green, rgba.blue)
    )


def _eyebrow(text: str, **props: Any) -> Gtk.Label:
    """A small heading over a block, in capitals only on screen."""
    capitals = Pango.AttrList()
    capitals.insert(Pango.attr_text_transform_new(Pango.TextTransform.UPPERCASE))
    return Gtk.Label(
        label=text, xalign=0, attributes=capitals,
        css_classes=["seito-eyebrow"], **props,
    )


def _vbox(spacing: int = 0, *classes: str, **props: Any) -> Gtk.Box:
    return Gtk.Box(
        orientation=Gtk.Orientation.VERTICAL, spacing=spacing,
        css_classes=list(classes), **props,
    )


def _clear(container: Gtk.Widget) -> None:
    child = container.get_first_child()
    while child is not None:
        following = child.get_next_sibling()
        container.remove(child)
        child = following


def _result_scroller(content: Gtk.Widget) -> Gtk.ScrolledWindow:
    """Keep short lists at their natural height and let Tab reach long ones."""
    scroller = Gtk.ScrolledWindow(
        child=content, hscrollbar_policy=Gtk.PolicyType.NEVER,
        propagate_natural_height=True, overlay_scrolling=False,
        focusable=False, can_focus=False, vexpand=False,
        css_classes=["seito-review"],
    )

    def on_changed(position: Gtk.Adjustment) -> None:
        # A scroller that can't scroll would swallow Tab without can_focus
        # off: it claims the focus move and then takes no focus.
        scrolls = position.get_upper() > position.get_page_size()
        scroller.set_focusable(scrolls)
        scroller.set_can_focus(scrolls)

    scroller.get_vadjustment().connect("changed", on_changed)
    return scroller


def _stat_tile(
    caption: str, beside: Gtk.Widget | None = None,
) -> tuple[Gtk.Box, Gtk.Label]:
    """A number over a small caption in a tile, `beside` on the number's
    baseline. Returns the tile and the number."""
    value = Gtk.Label(
        label="-", xalign=0, valign=Gtk.Align.BASELINE_CENTER,
        css_classes=["seito-tile-number", "numeric"],
    )
    name = Gtk.Label(
        label=caption, xalign=0, ellipsize=Pango.EllipsizeMode.END,
        css_classes=["seito-tile-caption"],
    )
    tile = _vbox(2, "seito-tile")
    if beside is None:
        tile.append(value)
    else:
        line = Gtk.Box(spacing=6)
        line.append(value)
        beside.set_valign(Gtk.Align.BASELINE_CENTER)
        line.append(beside)
        tile.append(line)
    tile.append(name)
    return tile, value


def _stat_row(
    captions: dict[str, str],
) -> tuple[Gtk.FlowBox, dict[str, Gtk.Label]]:
    """Tiles side by side that wrap onto a second line in a narrow window.

    The tiles only show numbers, so focus skips the whole box: a flow box
    with no focusable child would otherwise keep Tab from leaving it. The
    pointer passes through them too, so they don't light up on hover as if
    they could be clicked.
    """
    row = Gtk.FlowBox(
        homogeneous=True,
        min_children_per_line=2,
        max_children_per_line=len(captions),
        column_spacing=12,
        row_spacing=12,
        selection_mode=Gtk.SelectionMode.NONE,
        can_focus=False,
        valign=Gtk.Align.START,
        css_classes=["seito-tiles"],
    )
    values = {}
    for key, caption in captions.items():
        tile, values[key] = _stat_tile(caption)
        row.append(Gtk.FlowBoxChild(child=tile, can_target=False))
    return row, values


def _segmented(
    choices: dict[Any, str], tooltips: dict[Any, str] | None = None,
) -> tuple[Gtk.Box, dict[Any, Gtk.ToggleButton]]:
    """Linked toggle buttons drawn as one pill strip, one of them active."""
    strip = Gtk.Box(homogeneous=True, css_classes=["seito-segmented"])
    buttons: dict[Any, Gtk.ToggleButton] = {}
    leader: Gtk.ToggleButton | None = None
    for key, title in choices.items():
        button = Gtk.ToggleButton(label=title)
        # Shortened rather than widening a narrow window.
        button.get_child().set_ellipsize(Pango.EllipsizeMode.END)
        if tooltips:
            button.set_tooltip_text(tooltips[key])
        if leader is None:
            leader = button
            button.set_active(True)
        else:
            button.set_group(leader)
        strip.append(button)
        buttons[key] = button
    return strip, buttons


def _dropdown(
    caption: str, choices: dict[Any, str],
) -> tuple[Gtk.Box, Gtk.DropDown]:
    """A caption beside a drop-down of `choices`, the first one picked."""
    dropdown = Gtk.DropDown.new_from_strings(list(choices.values()))
    box = Gtk.Box(spacing=8)
    box.append(Gtk.Label(label=caption, mnemonic_widget=dropdown))
    box.append(dropdown)
    return box, dropdown


class HistoryItem(GObject.Object):
    """One finished session, as an item of the history table's model."""

    __gtype_name__ = "SeitoHistoryItem"

    def __init__(self, record: SessionRecord) -> None:
        super().__init__()
        self.record = record


# Which of labels.HISTORY_COLUMNS hold numbers.
HISTORY_NUMERIC = (False, False, True, True, True, True)
# The Progress dialog asks for more than any window has, so libadwaita
# gives it all the room it allows.
PROGRESS_SIZE = (1400, 1100)
CHART_MIN_HEIGHT = 230
# The history's header and four rows.
HISTORY_MIN_HEIGHT = 150


class WordItem(GObject.Object):
    """One word, as an item of the word table's model."""

    __gtype_name__ = "SeitoWordItem"

    def __init__(self, row: WordRow) -> None:
        super().__init__()
        self.row = row
        self.keys = labels.word_sort_keys(row)


STATUS_COLUMN = labels.WORD_COLUMNS.index("Status")
ENGLISH_COLUMN = labels.WORD_COLUMNS.index("English")
# The English column gives up width so the table's right edge falls
# between two columns, never through one.
ENGLISH_MIN_WIDTH = 150
# Beyond this the longest meanings are cut short rather than hiding columns.
ENGLISH_MAX_WIDTH = 240
# A cell's padding on both sides, around its text.
CELL_PADDING = 16
# Word and Kana, drawn in the Japanese font.
JAPANESE_COLUMNS = (
    labels.WORD_COLUMNS.index("Word"), labels.WORD_COLUMNS.index("Kana"),
)


def _set_classes(
    widget: Gtk.Widget, names: Iterable[str], name: str | None,
) -> None:
    """Give `widget` the style class `name` and none of the other `names`."""
    for other in names:
        widget.remove_css_class(other)
    if name is not None:
        widget.add_css_class(name)


def _set_status_chip(label: Gtk.Label, status: Status) -> None:
    _set_classes(label, (item.value for item in Status), status.value)


def _set_state_class(widget: Gtk.Widget, state: str | None) -> None:
    """Style `widget` by a labels.answer_state, or by none."""
    _set_classes(widget, theme.STATE_COLORS, state)


def _full_answer(
    label: Gtk.Label, _x: int, _y: int, _keyboard: bool, tooltip: Gtk.Tooltip,
) -> bool:
    """Show the whole answer on hover if it ran out of lines."""
    if not label.get_layout().is_ellipsized():
        return False
    tooltip.set_text(label.get_text())
    return True


class FeedbackLayout(Gtk.LayoutManager):
    """Reserve room for the longest word at the card's current width."""

    def do_get_request_mode(self, widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(
        self, widget: Adw.Bin, orientation: Gtk.Orientation, for_size: int,
    ) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            return widget.get_child().measure(orientation, -1)
        # Six full-size characters fit beside the captions from 510px.
        # A narrower card fits five, four or three, so the word wraps:
        # reserve those lines before anything is typed.
        if for_size < 0 or for_size >= 510:
            height = 172
        elif for_size >= 448:
            height = 196
        elif for_size >= 380:
            height = 232
        else:
            height = 280
        return height, height, -1, -1

    def do_allocate(
        self, widget: Adw.Bin, width: int, height: int, baseline: int,
    ) -> None:
        widget.get_child().allocate(width, height, baseline, None)


class SeitoWindow(Adw.ApplicationWindow):
    """The main window with its start, study and results pages."""

    def __init__(self, application: Adw.Application, ctx: AppContext) -> None:
        super().__init__(
            application=application, title=ctx.title,
            width_request=MIN_SIZE[0], height_request=MIN_SIZE[1],
        )
        self.ctx = ctx
        self.session: Session | None = None
        self.overview: Overview | None = None
        self._error_dialog: Adw.AlertDialog | None = None
        self._counts_day: date | None = None
        self._midnight_timer = 0
        self._scope_timer = 0
        self._word_rows: list[WordRow] | None = None
        # Every answer of the running session, oldest first.
        self.trail: list[AnswerResult] = []
        # Time left for the word on screen, in a timed session.
        self.countdown: Countdown | None = None
        self._timer_source = 0
        self.set_default_size(*DEFAULT_SIZE)
        # Each page's two panes stack in a narrow window.
        self.narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse(NARROW),
        )

        self.title_widget = Adw.WindowTitle(title=ctx.title)
        header = Adw.HeaderBar(title_widget=self.title_widget)
        self.progress_button = Gtk.Button(
            label="Progress", tooltip_text="Chart and session history",
            css_classes=["flat"],
        )
        self.progress_button.connect("clicked", self.on_progress_clicked)
        self.words_button = Gtk.Button(
            label=labels.WORDS_TITLE, tooltip_text=labels.WORDS_TOOLTIP,
            css_classes=["flat"],
        )
        self.words_button.connect("clicked", self.on_words_clicked)
        # pack_end fills from the right, so Words lands left of Progress.
        header.pack_end(self.progress_button)
        header.pack_end(self.words_button)

        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=120,
        )
        self.stack.add_named(self._build_start_page(), "start")
        self.stack.add_named(self._build_study_page(), "study")
        self.stack.add_named(self._build_results_page(), "results")
        self.add_breakpoint(self.narrow)

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_content(view)
        self._apply_settings(ctx.settings)
        self._show_page("start")
        self.start_button.grab_focus()
        self.connect("notify::is-active", self.on_active_changed)
        self.connect("notify::visible-dialog", self.on_visible_dialog_changed)
        self.connect("close-request", self.on_close_request)
        # Not "destroy": the pending timer keeps the window alive, so that
        # would never come.
        self.connect("unrealize", self.on_unrealize)
        _add_close_keys(self, self)
        _install_css(self.get_display())
        _install_close_hook()

    # ------------------------------------------------------------------
    # Building the pages
    # ------------------------------------------------------------------

    def _page(self, content: Gtk.Widget, tightening: int) -> Gtk.Widget:
        """A scrolling page that keeps `content` to 1120x720 in the middle
        of a large window."""
        centered = content.get_valign() == Gtk.Align.CENTER
        # Centering keeps the content clear of the edges. Its margin only
        # shows in a window too short for it, before the page scrolls.
        content.set_margin_top(8 if centered else 16)
        content.set_margin_bottom(8 if centered else 24)
        for side in ("margin-start", "margin-end"):
            content.set_property(side, 24)
            self.narrow.add_setter(content, side, GObject.Value(int, 12))
        tall = Adw.Clamp(
            child=content, orientation=Gtk.Orientation.VERTICAL,
            maximum_size=720, tightening_threshold=720,
        )
        # A clamp sizes its child for the clamped height, and stacked panes
        # squeezed into that would ask for a far wider window.
        self.narrow.add_setter(
            tall, "maximum-size", GObject.Value(int, 1 << 20),
        )
        return Gtk.ScrolledWindow(
            child=Adw.Clamp(
                child=tall, maximum_size=1120,
                tightening_threshold=tightening,
            ),
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )

    def _two_pane(
        self, side: Gtk.Widget, main: Gtk.Widget, side_width: int,
        *, valign: Gtk.Align = Gtk.Align.FILL,
    ) -> Gtk.Widget:
        """`side` and `main` side by side in a page, stacked in a narrow
        window."""
        box = Gtk.Box(spacing=24, valign=valign)
        box.append(self._side_clamp(side, side_width))
        main.set_hexpand(True)
        box.append(main)
        self.narrow.add_setter(
            box, "orientation",
            GObject.Value(Gtk.Orientation, Gtk.Orientation.VERTICAL),
        )
        if valign == Gtk.Align.CENTER:
            # Stacked panes change height with the mode, and a centered
            # column would move Start under the pointer.
            self.narrow.add_setter(
                box, "valign", GObject.Value(Gtk.Align, Gtk.Align.START),
            )
        return self._page(box, tightening=1000)

    def _side_clamp(self, side: Gtk.Widget, width: int) -> Gtk.Widget:
        """`side` at exactly `width`, or full width once panes stack."""
        side.set_size_request(width, -1)
        side.set_hexpand(False)
        clamp = Adw.Clamp(
            child=side, maximum_size=width, tightening_threshold=width,
            hexpand=False,
        )
        self.narrow.add_setter(side, "width-request", GObject.Value(int, -1))
        self.narrow.add_setter(
            clamp, "maximum-size", GObject.Value(int, 10000),
        )
        return clamp

    def _build_start_page(self) -> Gtk.Widget:
        self.start_side = _vbox(12)
        self.date_label = _eyebrow("", margin_start=4)
        self.start_side.append(self.date_label)
        self.start_stats: dict[str, Gtk.Label] = {}
        self.start_side.append(self._build_hero())
        self.start_side.append(self._build_start_tiles())
        self.start_side.append(self._build_recent())
        self.start_button = Gtk.Button(
            label="Start", margin_top=4,
            css_classes=["suggested-action", "pill", "seito-start"],
        )
        self.start_button.connect("clicked", self.on_start_clicked)
        self.start_side.append(self.start_button)

        self.start_scroller = Gtk.ScrolledWindow(
            child=self._build_options(), propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        # Stacked, the options take their full height in the page scroller.
        self.narrow.add_setter(
            self.start_scroller, "vscrollbar-policy",
            GObject.Value(Gtk.PolicyType, Gtk.PolicyType.NEVER),
        )
        return self._two_pane(
            self.start_side, self.start_scroller, SIDE_WIDTH,
            valign=Gtk.Align.CENTER,
        )

    def _build_hero(self) -> Gtk.Widget:
        """Words due and new today, over what the next session holds."""
        hero = _vbox(0, "seito-hero")
        numbers = Gtk.Box(homogeneous=True, spacing=12)
        for key in ("due", "new"):
            cell = _vbox(0)
            value = Gtk.Label(
                label="-", xalign=0,
                css_classes=["seito-hero-number", "numeric"],
            )
            cell.append(value)
            cell.append(Gtk.Label(
                label=labels.START_STATS[key], xalign=0,
                css_classes=["seito-caption"],
            ))
            numbers.append(cell)
            self.start_stats[key] = value
        hero.append(numbers)
        hero.append(Gtk.Separator(css_classes=["seito-hero-divider"]))
        self.next_label = Gtk.Label(
            xalign=0, wrap=True, css_classes=["seito-next"],
        )
        hero.append(self.next_label)
        return hero

    def _build_start_tiles(self) -> Gtk.Widget:
        """Words studied of the whole list, and accuracy with mastered."""
        tiles = Gtk.Grid(column_spacing=12, column_homogeneous=True)
        self.studied_total = Gtk.Label(
            css_classes=["seito-tile-total", "numeric"],
        )
        studied, self.start_stats["studied"] = _stat_tile(
            labels.START_STATS["studied"], beside=self.studied_total,
        )
        self.studied_bar = Gtk.ProgressBar(
            margin_top=8, css_classes=["seito-thin", "seito-meter"],
        )
        studied.append(self.studied_bar)
        accuracy, self.start_stats["accuracy"] = _stat_tile(
            labels.START_STATS["accuracy"],
        )
        self.mastered_label = Gtk.Label(
            xalign=0, margin_top=2, css_classes=["seito-caption"],
        )
        accuracy.append(self.mastered_label)
        tiles.attach(studied, 0, 0, 1, 1)
        tiles.attach(accuracy, 1, 0, 1, 1)
        return tiles

    def _build_recent(self) -> Gtk.Widget:
        card = _vbox(6, "seito-card-pad")
        card.append(_eyebrow(labels.RECENT_TITLE))
        self.recent_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, can_target=False,
            can_focus=False, css_classes=["seito-recent"],
        )
        self.connect("notify::current-breakpoint", self._fit_recent)
        card.append(self.recent_list)
        return card

    def _build_options(self) -> Gtk.Widget:
        """The mode, the session's settings, and the groups or the scope."""
        options = _vbox(12, margin_end=4)
        options.append(_eyebrow(labels.MODE_HEADING, margin_start=4))
        strip, self.mode_checks = _segmented(
            labels.MODE_TITLES, labels.MODE_CHOICES,
        )
        for button in self.mode_checks.values():
            button.connect("toggled", self.on_mode_toggled)
        options.append(strip)
        self.mode_hint = Gtk.Label(
            xalign=0, wrap=True, margin_start=4, margin_bottom=4,
            css_classes=["seito-caption"],
        )
        options.append(self.mode_hint)
        options.append(self._build_session_group())

        self.scope_stack = Gtk.Stack(vhomogeneous=False)
        self.scope_stack.add_named(self._build_groups(), "groups")
        self.scope_stack.add_named(self._build_scope(), "scope")
        options.append(self.scope_stack)
        return options

    def _build_session_group(self) -> Gtk.Widget:
        """Length, word range and timer rows."""
        group = Adw.PreferencesGroup(css_classes=["seito-session-group"])
        # Text that isn't a length in range puts the last value back, as in
        # the Qt version, instead of becoming 1. A number above the maximum
        # is lowered to it as it is typed.
        self.length_row = Adw.SpinRow(
            title=labels.LENGTH,
            adjustment=Gtk.Adjustment(
                lower=MIN_LENGTH, upper=MAX_LENGTH,
                step_increment=1, page_increment=5,
            ),
            update_policy=Gtk.SpinButtonUpdatePolicy.IF_VALID,
        )
        self.length_row.connect("changed", self.on_length_changed)
        group.add(self.length_row)

        # Not a focus stop of its own: Tab goes straight to the fields.
        self.range_row = Adw.ActionRow(
            title=labels.RANGE_TITLE, subtitle=labels.range_hint(self.ctx.words),
            focusable=False,
        )
        self.from_entry = self._range_entry("From")
        self.to_entry = self._range_entry("To")
        for widget in (
            Gtk.Label(label=labels.RANGE_FROM), self.from_entry,
            Gtk.Label(label=labels.RANGE_TO), self.to_entry,
        ):
            self.range_row.add_suffix(widget)
        group.add(self.range_row)
        group.add(self._build_timer_row())
        return group

    def _build_groups(self) -> Gtk.Widget:
        """The word groups new words come from."""
        self.category_group = _vbox(8, valign=Gtk.Align.END)
        self.category_group.append(
            _eyebrow(labels.NEW_WORDS_FROM, margin_start=4, margin_top=4),
        )
        group_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE,
            css_classes=["boxed-list", "seito-groups"],
        )
        group_list.connect("row-activated", self.on_group_activated)
        self.category_checks: dict[int, Gtk.CheckButton] = {}
        self.category_counts: dict[int, Gtk.Label] = {}
        self.category_ranks: dict[int, Gtk.Label] = {}
        self.category_meters: dict[int, Gtk.ProgressBar] = {}
        for number in self.ctx.words.categories:
            group_list.append(self._group_row(number))
        self.category_group.append(group_list)
        return self.category_group

    def _group_row(self, number: int) -> Gtk.ListBoxRow:
        """A word group: its check, ranks, new count and a started meter.

        The row takes the focus and Space toggles the check, so each group
        is one Tab stop. A click on the check is handled by the check.
        """
        check = Gtk.CheckButton(
            label=CATEGORY_NAMES.get(number, f"Group {number}"),
            can_focus=False, hexpand=True,
        )
        check.connect("toggled", self.on_group_toggled)
        ranks = Gtk.Label(css_classes=["seito-caption", "numeric"])
        count = Gtk.Label(
            width_chars=7, xalign=1,
            css_classes=["seito-count", "numeric"],
        )
        meter = Gtk.ProgressBar(
            css_classes=["seito-thin", "seito-meter", "seito-group-meter"],
        )
        grid = Gtk.Grid(column_spacing=16)
        grid.attach(check, 0, 0, 1, 1)
        grid.attach(ranks, 1, 0, 1, 1)
        grid.attach(count, 2, 0, 1, 1)
        grid.attach(meter, 0, 1, 3, 1)
        self.category_checks[number] = check
        self.category_counts[number] = count
        self.category_ranks[number] = ranks
        self.category_meters[number] = meter
        row = Gtk.ListBoxRow(child=grid)
        row.number = number
        return row

    def _build_scope(self) -> Gtk.Widget:
        """What Word range or Difficult words would cover."""
        card = _vbox(12, "seito-scope")
        self.scope_title = _eyebrow("")
        self.scope_body = _vbox(8, homogeneous=True, vexpand=True)
        card.append(self.scope_title)
        card.append(self.scope_body)
        return card

    def _build_timer_row(self) -> Adw.ActionRow:
        """The timer's switch, with the time per word beside it.

        As on the option rows, the row is the Tab stop and Space toggles
        the switch. The time is picked only while the timer is on.
        """
        self.timer_dropdown = Gtk.DropDown.new_from_strings(
            list(labels.TIMER_LEVELS.values()),
        )
        self.timer_dropdown.set_valign(Gtk.Align.CENTER)
        self.timer_dropdown.set_tooltip_text(labels.TIMER_LEVEL_TITLE)
        self.timer_dropdown.update_property(
            [Gtk.AccessibleProperty.LABEL], [labels.TIMER_LEVEL_TITLE],
        )
        self.timer_switch = Gtk.Switch(
            valign=Gtk.Align.CENTER, can_focus=False,
        )
        self.timer_switch.connect("notify::active", self.on_timer_toggled)
        self.timer_row = Adw.ActionRow(
            title=labels.TIMER_TITLE, subtitle=labels.TIMER_HINT,
            activatable_widget=self.timer_switch,
        )
        self.timer_row.add_suffix(self.timer_dropdown)
        self.timer_row.add_suffix(self.timer_switch)
        return self.timer_row

    def _range_entry(self, name: str) -> Gtk.Entry:
        entry = Gtk.Entry(
            width_chars=5, max_width_chars=5, xalign=0.5,
            valign=Gtk.Align.CENTER, tooltip_text=name,
            input_purpose=Gtk.InputPurpose.DIGITS,
        )
        entry.connect("activate", self.on_start_clicked)
        entry.connect("changed", self.on_range_changed)
        return entry

    def _build_study_page(self) -> Gtk.Widget:
        """The answer card on top; under it the previous word beside the
        session, stacked in a narrow window."""
        page = _vbox(12)
        page.append(self._build_progress_strip())
        page.append(self._build_stage())

        # Three fifths and two fifths, the two cards always level.
        band = Gtk.Grid(
            column_spacing=16, row_spacing=12, column_homogeneous=True,
            row_homogeneous=True,
        )
        feedback = self._build_feedback()
        session = self._build_session()
        band.attach(feedback, 0, 0, 3, 1)
        band.attach(session, 3, 0, 2, 1)
        layout = band.get_layout_manager()
        for child, span in ((feedback, 5), (session, 5)):
            self.narrow.add_setter(
                layout.get_layout_child(child), "column-span",
                GObject.Value(int, span),
            )
        placed = layout.get_layout_child(session)
        self.narrow.add_setter(placed, "column", GObject.Value(int, 0))
        self.narrow.add_setter(placed, "row", GObject.Value(int, 1))
        page.append(band)
        return self._page(page, tightening=1120)

    def _build_progress_strip(self) -> Gtk.Widget:
        """Words done, the session's bar and the mistakes, with the answer
        timer's bar under the session's."""
        strip = Gtk.Grid(column_spacing=16, row_spacing=6)
        self.done_label = Gtk.Label(css_classes=["seito-strip", "numeric"])
        self.progress_bar = Gtk.ProgressBar(
            hexpand=True, valign=Gtk.Align.CENTER, css_classes=["seito-thin"],
        )
        self.mistakes_label = Gtk.Label(
            css_classes=["seito-muted", "numeric"],
        )
        # Drains over each word's time in a timed session.
        self.timer_bar = Gtk.ProgressBar(
            visible=False, css_classes=["seito-thin", "seito-timer"],
        )
        strip.attach(self.done_label, 0, 0, 1, 1)
        strip.attach(self.progress_bar, 1, 0, 1, 1)
        strip.attach(self.mistakes_label, 2, 0, 1, 1)
        strip.attach(self.timer_bar, 1, 1, 1, 1)
        return strip

    def _build_stage(self) -> Gtk.Widget:
        """The prompt, the answer field and its buttons, centered in a card."""
        stage = _vbox(0, "seito-stage", vexpand=True)
        column = _vbox(10, valign=Gtk.Align.CENTER, vexpand=True)
        # WORD_CHAR breaks only a word too long for a narrow window.
        self.prompt_label = Gtk.Label(
            wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
            justify=Gtk.Justification.CENTER, css_classes=["seito-prompt"],
        )
        column.append(self.prompt_label)
        column.append(Gtk.Label(
            label=labels.PROMPT_HINT, wrap=True, margin_bottom=4,
            justify=Gtk.Justification.CENTER, css_classes=["seito-prompt-hint"],
        ))
        self.answer_entry = Gtk.Entry(
            xalign=0.5,
            max_length=labels.MAX_ANSWER_LENGTH,
            input_hints=Gtk.InputHints.NO_SPELLCHECK,
            css_classes=["seito-answer"],
        )
        self.answer_entry.connect("activate", self.on_answer_submitted)
        column.append(Adw.Clamp(child=self.answer_entry, maximum_size=540))

        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=2)
        self.stop_button = Gtk.Button(
            label="Stop", css_classes=["pill", "seito-stage-button"],
        )
        self.stop_button.connect("clicked", self.on_stop_clicked)
        self.submit_button = Gtk.Button(
            label="Submit",
            css_classes=["suggested-action", "pill", "seito-stage-button"],
        )
        self.submit_button.connect("clicked", self.on_answer_submitted)
        buttons.append(self.stop_button)
        buttons.append(self.submit_button)
        column.append(buttons)
        stage.append(column)
        return stage

    def _build_feedback(self) -> Gtk.Widget:
        """The previous word beside the answer, with room for wrapping."""
        # Not vexpand, so any spare height goes to the answer card.
        self.feedback = _vbox(6, "seito-feedback", vexpand=False)
        head = Gtk.Box(spacing=8, height_request=22)
        head.append(_eyebrow(
            labels.PREVIOUS_WORD, hexpand=True, valign=Gtk.Align.CENTER,
        ))
        self.feedback_status = Gtk.Label(
            visible=False, valign=Gtk.Align.CENTER,
            css_classes=["seito-verdict"],
        )
        head.append(self.feedback_status)
        self.feedback.append(head)

        self.side_stack = Gtk.Stack(vhomogeneous=False)
        self.side_stack.add_named(Gtk.Label(
            label=labels.SIDE_PLACEHOLDER, wrap=True,
            justify=Gtk.Justification.CENTER, max_width_chars=34,
            valign=Gtk.Align.CENTER, css_classes=["seito-muted"],
        ), "idle")

        # WORD_CHAR breaks a long answer typed without spaces, which would
        # otherwise widen the window for good.
        def value(*classes: str, **props: Any) -> Gtk.Label:
            return Gtk.Label(
                xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                css_classes=list(classes), **props,
            )

        self.feedback_values: dict[str, Gtk.Label] = {
            "prompt": value("seito-previous", hexpand=True, vexpand=True),
            "expected": value("seito-jp-display", vexpand=True),
            "kana": value("seito-kana", vexpand=True),
            "answer": value(
                "seito-jp", "seito-typed", ellipsize=Pango.EllipsizeMode.END,
            ),
            "also": value(
                "seito-jp", "seito-typed", ellipsize=Pango.EllipsizeMode.END,
                lines=2,
            ),
        }
        self.feedback_captions = {
            key: Gtk.Label(label=text, xalign=0, css_classes=["seito-caption"])
            for key, text in labels.FEEDBACK_ROWS
        }
        word = Gtk.Grid(column_spacing=12, row_spacing=6)
        for row, key in enumerate(("prompt", "expected", "kana")):
            word.attach(self.feedback_captions[key], 0, row, 1, 1)
            word.attach(self.feedback_values[key], 1, row, 1, 1)
        self.feedback_note = value("seito-muted", vexpand=True)
        word.attach(self.feedback_note, 0, 3, 2, 1)

        typed = _vbox(2, margin_top=6)
        self.feedback_captions["also"].set_margin_top(8)
        for key in ("answer", "also"):
            answer = self.feedback_values[key]
            answer.set_has_tooltip(True)
            answer.connect("query-tooltip", _full_answer)
            typed.append(self.feedback_captions[key])
            typed.append(answer)

        body = Gtk.Grid(column_spacing=16, column_homogeneous=True)
        body.attach(word, 0, 0, 2, 1)
        body.attach(typed, 2, 0, 1, 1)
        self.side_stack.add_named(body, "feedback")
        self.feedback.append(Adw.Bin(
            child=self.side_stack, layout_manager=FeedbackLayout(),
        ))
        return self.feedback

    def _build_session(self) -> Gtk.Widget:
        """The session's counts and a bubble for each word or run of words."""
        head = Gtk.Box(spacing=8, height_request=22)
        head.append(_eyebrow(labels.THIS_SESSION, hexpand=True))
        self.words_left = Gtk.Label(css_classes=["seito-caption", "numeric"])
        head.append(self.words_left)

        counts = Gtk.Box(homogeneous=True, spacing=8)
        self.session_counts: dict[str, Gtk.Label] = {}
        for key, caption in labels.SESSION_COUNTS:
            cell = Gtk.Box(spacing=6)
            value = Gtk.Label(
                label="0",
                css_classes=[
                    "seito-session-number", "numeric", COUNT_STATES[key],
                ],
            )
            cell.append(value)
            cell.append(Gtk.Label(
                label=caption, valign=Gtk.Align.BASELINE_CENTER,
                css_classes=["seito-caption"],
            ))
            counts.append(cell)
            self.session_counts[key] = value

        self.session_map = Gtk.Grid(
            row_spacing=10, column_homogeneous=True, valign=Gtk.Align.CENTER,
        )
        self.map_clamp = Adw.Clamp(child=self.session_map, vexpand=True)
        self.bubbles: list[tuple[Gtk.Box, str | None]] = []
        card = _vbox(10, "seito-session-card", vexpand=False)
        card.append(head)
        card.append(counts)
        card.append(self.map_clamp)
        return card

    def _build_results_page(self) -> Gtk.Widget:
        """The score and Continue beside two independently scrollable lists."""
        hero = _vbox(12, "seito-hero", vexpand=False)
        self.score_scroller = _result_scroller(self._build_results_score())
        self.score_scroller.set_vexpand(True)
        hero.append(self.score_scroller)
        self.continue_button = Gtk.Button(
            label="Continue",
            css_classes=["suggested-action", "pill", "seito-start"],
        )
        self.continue_button.connect("clicked", self.on_continue_clicked)
        hero.append(self.continue_button)

        review = _vbox(8, "seito-card-pad", vexpand=True)
        review.append(_eyebrow(labels.MISSED_TITLE, margin_top=2))
        self.missed_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, can_target=False,
            can_focus=False, valign=Gtk.Align.START, css_classes=["seito-missed"],
        )
        self.missed_scroller = _result_scroller(self.missed_list)
        review.append(self.missed_scroller)
        review.append(_eyebrow(labels.SESSION_WORDS_TITLE, margin_top=14))
        self.session_words = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE, can_target=False,
            can_focus=False, column_spacing=8, row_spacing=8,
            min_children_per_line=1, max_children_per_line=8,
            valign=Gtk.Align.START, css_classes=["seito-session-words"],
        )
        self.session_scroller = _result_scroller(self.session_words)
        review.append(self.session_scroller)
        return self._two_pane(hero, review, SIDE_WIDTH)

    def _build_results_score(self) -> Gtk.Widget:
        """The score above two rows of numbers, with Late beside Mistakes."""
        score = _vbox(4)
        self.results_title = _eyebrow("")
        score.append(self.results_title)
        self.results_percent = Gtk.Label(
            xalign=0, margin_top=12, css_classes=["seito-display", "numeric"],
        )
        score.append(self.results_percent)
        score.append(Gtk.Label(
            label=labels.PERCENT_CAPTION, xalign=0,
            css_classes=["seito-muted"],
        ))
        self.results_bar = Gtk.ProgressBar(
            margin_top=14, css_classes=["seito-thin", "seito-score"],
        )
        score.append(self.results_bar)
        self.results_text = Gtk.Label(
            xalign=0, wrap=True, margin_top=18,
        )
        score.append(self.results_text)
        self.results_mode = Gtk.Label(
            xalign=0, wrap=True, margin_top=4, css_classes=["seito-caption"],
        )
        score.append(self.results_mode)

        tiles = _vbox(
            10, "seito-result-tiles", vexpand=True, valign=Gtk.Align.CENTER,
            margin_top=12, margin_bottom=4,
        )
        words = Gtk.Box(homogeneous=True, spacing=10)
        answers = Gtk.Box(homogeneous=True, spacing=10)
        self.result_values: dict[str, Gtk.Label] = {}
        self.result_rows: dict[str, Gtk.Widget] = {}
        for key, title in labels.RESULT_ROWS:
            if key == "percent":
                self.result_values[key] = self.results_percent
                self.result_rows[key] = self.results_percent
                continue
            tile, self.result_values[key] = _stat_tile(title)
            self.result_rows[key] = tile
            row = words if key in ("words", "first_try") else answers
            row.append(tile)
        tiles.append(words)
        tiles.append(answers)
        score.append(tiles)
        return score

    # ------------------------------------------------------------------
    # Start page
    # ------------------------------------------------------------------

    def _apply_settings(self, settings: Settings) -> None:
        self.mode_checks[settings.mode].set_active(True)
        self.length_row.set_value(settings.length)
        self.from_entry.set_text(str(settings.range_start))
        self.to_entry.set_text(str(settings.range_end))
        for number, check in self.category_checks.items():
            check.set_active(number in settings.categories)
        self.timer_switch.set_active(settings.timer)
        self.timer_dropdown.set_selected(
            list(labels.TIMER_LEVELS).index(settings.timer_level),
        )
        self.timer_dropdown.set_sensitive(settings.timer)
        self._update_mode_rows()

    def selected_mode(self) -> Mode:
        for mode, check in self.mode_checks.items():
            if check.get_active():
                return mode
        return Mode.SRS

    def _update_mode_rows(self) -> None:
        mode = self.selected_mode()
        self.length_row.set_visible(mode is not Mode.RANGE)
        self.range_row.set_visible(mode is Mode.RANGE)
        self.scope_stack.set_visible_child_name(
            "groups" if mode is Mode.SRS else "scope",
        )
        self.mode_hint.set_label(labels.mode_hint(
            mode, self.overview, self.ctx.settings.new_per_day,
        ))
        self._update_next()
        self._update_scope()

    def _range_bounds(self) -> tuple[int, int] | None:
        words = self.ctx.words
        try:
            start = int(self.from_entry.get_text())
            end = int(self.to_entry.get_text())
        except ValueError:
            return None
        if not words.first_id <= start <= end <= words.last_id:
            return None
        return start, end

    def _show_recent(self) -> None:
        """The last few finished sessions, newest first."""
        _clear(self.recent_list)
        records = self.ctx.history()[-RECENT_ROWS:]
        if not records:
            self.recent_list.append(Gtk.Label(
                label=labels.NO_SESSIONS, xalign=0,
                css_classes=["seito-muted"],
            ))
        for record in reversed(records):
            line = Gtk.Box(spacing=12)
            line.append(Gtk.Label(
                label=record.finished.strftime("%b %-d"), xalign=0,
                width_chars=6, css_classes=["seito-caption", "numeric"],
            ))
            line.append(Gtk.Label(
                label=record.mode_label, xalign=0, hexpand=True,
                ellipsize=Pango.EllipsizeMode.END,
            ))
            line.append(Gtk.Label(
                label=labels.percent_text(record.percent),
                css_classes=["seito-count", "numeric"],
            ))
            self.recent_list.append(line)
        self._fit_recent()

    @guarded
    def _fit_recent(self, *_args: Any) -> None:
        """Level Start with the last option, or keep a short history on top."""
        last = self.recent_list.get_row_at_index(RECENT_ROWS - 1)
        full = last is not None and self.get_current_breakpoint() != self.narrow
        if last is not None:
            last.set_visible(full)
        self.start_side.set_valign(Gtk.Align.END if full else Gtk.Align.START)

    def _update_next(self) -> None:
        overview = self.overview
        new_left = 0
        if overview is not None:
            new_left = sum(
                info.new for info in overview.categories
                if self.category_checks.get(info.number)
                and self.category_checks[info.number].get_active()
            )
        bounds = self._range_bounds()
        self.next_label.set_label(labels.next_session_text(
            self.selected_mode(), overview,
            int(self.length_row.get_value()), new_left,
            None if bounds is None else bounds[1] - bounds[0] + 1,
        ))

    def _update_scope(self) -> None:
        """Fill the scope card for Word range or Difficult words; only its
        title while the words can't be read."""
        mode = self.selected_mode()
        # Full lists reach Start. Keep short lists and hints compact.
        self.scope_stack.set_vexpand(mode is Mode.SRS)
        if mode is Mode.SRS:
            return
        _clear(self.scope_body)
        rows = self._word_rows
        if rows is None:
            self.scope_title.set_label(
                labels.RANGE_TITLE if mode is Mode.RANGE
                else labels.MODE_TITLES[mode],
            )
            return
        if mode is Mode.RANGE:
            bounds = self._range_bounds()
            if bounds is None:
                self.scope_title.set_label(labels.RANGE_TITLE)
                self.scope_body.append(Gtk.Label(
                    label=labels.range_hint(self.ctx.words), xalign=0,
                    wrap=True, css_classes=["seito-muted"],
                ))
                return
            start, end = bounds
            chosen = [row for row in rows if start <= row.word.id <= end]
            self.scope_title.set_label(
                f"{labels.RANGE_TITLE} {start}-{end}  ·  "
                f"{labels.plural(len(chosen), 'word')}",
            )
            counts = {status: 0 for status in Status}
            for row in chosen:
                counts[row.status] += 1
            self.scope_stack.set_vexpand(True)
            for status in (
                Status.NEW, Status.LEARNING, Status.DUE,
                Status.DIFFICULT, Status.MASTERED,
            ):
                line = Gtk.Box(spacing=12, valign=Gtk.Align.CENTER)
                chip = Gtk.Label(
                    label=labels.STATUS_NAMES[status],
                    css_classes=["seito-chip", status.value],
                )
                line.append(chip)
                line.append(Gtk.Box(hexpand=True))
                line.append(Gtk.Label(
                    label=str(counts[status]),
                    css_classes=["seito-count", "numeric"],
                ))
                self.scope_body.append(line)
            return
        hard = difficult_rows(rows)
        self.scope_title.set_label(
            f"{labels.MODE_TITLES[Mode.DIFFICULT]}  ·  {len(hard)}",
        )
        if not hard:
            self.scope_body.append(Gtk.Label(
                label=labels.NO_DIFFICULT_WORDS, xalign=0,
                css_classes=["seito-muted"],
            ))
            return
        self.scope_stack.set_vexpand(len(hard) >= DIFFICULT_ROWS)
        for row in hard[:DIFFICULT_ROWS]:
            line = Gtk.Box(spacing=12, valign=Gtk.Align.CENTER)
            line.append(Gtk.Label(
                label=row.word.japanese, xalign=0, width_chars=6,
                css_classes=["seito-jp-cell"],
            ))
            line.append(Gtk.Label(
                label=row.word.english, xalign=0, hexpand=True,
                ellipsize=Pango.EllipsizeMode.END, css_classes=["seito-muted"],
            ))
            line.append(Gtk.Label(
                label=labels.percent_text(row.percent),
                css_classes=["seito-miss-count", "numeric"],
            ))
            self.scope_body.append(line)

    def settings_from_controls(self, *, strict: bool = True) -> Settings:
        """The start page's choices.

        Raises InvalidRange for bad ranks, or with `strict` off keeps the
        saved range.
        """
        self.length_row.update()
        return self.ctx.form_settings(
            self.selected_mode(),
            int(self.length_row.get_value()),
            (
                number for number, check in self.category_checks.items()
                if check.get_active()
            ),
            self.from_entry.get_text(),
            self.to_entry.get_text(),
            strict=strict,
            timer=self.timer_switch.get_active(),
            timer_level=list(labels.TIMER_LEVELS)[
                self.timer_dropdown.get_selected()
            ],
        )

    @guarded
    def refresh_start(self) -> None:
        """Reload the counts shown on the start page.

        If they can't be read, the numbers show "-" or go blank rather than
        zeros, which would look like lost progress, and the error goes to a
        dialog.
        """
        self._counts_day = today = self.ctx.today()
        self.date_label.set_label(today.strftime(labels.TODAY_FORMAT))
        self._wake_at_midnight()
        try:
            overview = self.ctx.overview()
            self._word_rows = self.ctx.word_rows()
        except Exception:
            self.overview = None
            self._word_rows = None
            self._blank_counts()
            self._update_mode_rows()
            raise
        self.overview = overview
        values = labels.overview_values(overview)
        for key, label in self.start_stats.items():
            label.set_label(values[key])
        total = len(self._word_rows)
        self.studied_total.set_label(f"/ {total}")
        self.studied_bar.set_fraction(overview.studied / total if total else 0)
        self.mastered_label.set_label(labels.mastered_text(overview.mastered))
        self._show_recent()
        for info in overview.categories:
            if info.number in self.category_checks:
                self.category_checks[info.number].set_label(info.name)
                self.category_ranks[info.number].set_label(
                    f"{info.first}-{info.last}",
                )
                self.category_counts[info.number].set_label(
                    labels.new_count(info),
                )
                size = info.last - info.first + 1
                self.category_meters[info.number].set_fraction(
                    (size - info.new) / size if size else 0,
                )
        self._update_mode_rows()

    def _blank_counts(self) -> None:
        """Clear every number on the start page, so none is left stale."""
        for label in (
            *self.start_stats.values(), *self.category_counts.values(),
        ):
            label.set_label("-")
        for label in (
            self.studied_total, self.mastered_label,
            *self.category_ranks.values(),
        ):
            label.set_label("")
        for meter in (self.studied_bar, *self.category_meters.values()):
            meter.set_fraction(0)
        _clear(self.recent_list)
        self._fit_recent()

    def _wake_at_midnight(self) -> None:
        """Read the counts again when the day ends, if Start still shows."""
        if self._midnight_timer:
            GLib.source_remove(self._midnight_timer)
        self._midnight_timer = GLib.timeout_add_seconds(
            self.ctx.next_day_delay(), self.on_midnight,
        )

    @guarded
    def on_midnight(self) -> bool:
        self._midnight_timer = 0
        if self.stack.get_visible_child_name() == "start":
            self.refresh_start()
        return GLib.SOURCE_REMOVE

    @guarded
    def on_active_changed(self, _window: Gtk.Window, _pspec: Any) -> None:
        """Bring the start page's counts up to date on a new day."""
        # The answer timer holds while another window is in front.
        self._update_timer_pause()
        if (
            self.is_active()
            and self.stack.get_visible_child_name() == "start"
            and self.ctx.is_new_day(self._counts_day)
        ):
            self.refresh_start()

    def on_close_request(self, _window: Gtk.Window) -> bool:
        """Keep the start page's choices for next time, then close.

        Not guarded: an error dialog can't be shown on a closing window.
        """
        try:
            self.ctx.remember_settings(
                self.settings_from_controls(strict=False),
            )
        except StoreError as error:
            log.warning("The settings were not saved: %s", error)
        return False

    def on_unrealize(self, _window: Gtk.Window) -> None:
        if self._midnight_timer:
            GLib.source_remove(self._midnight_timer)
            self._midnight_timer = 0
        self._stop_timer()

    @guarded
    def on_mode_toggled(self, button: Gtk.ToggleButton) -> None:
        # Both the button let go and the one picked report a toggle.
        if button.get_active():
            self._update_mode_rows()

    @guarded
    def on_group_activated(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        check = self.category_checks[row.number]
        check.set_active(not check.get_active())

    @guarded
    def on_group_toggled(self, _check: Gtk.CheckButton) -> None:
        self._update_next()

    @guarded
    def on_range_changed(self, _entry: Gtk.Entry) -> None:
        if self._scope_timer:
            GLib.source_remove(self._scope_timer)
        self._scope_timer = GLib.timeout_add(SCOPE_DELAY, self.on_scope_due)

    @guarded
    def on_scope_due(self) -> bool:
        self._scope_timer = 0
        self._update_next()
        self._update_scope()
        return GLib.SOURCE_REMOVE

    @guarded
    def on_timer_toggled(self, switch: Gtk.Switch, _pspec: Any) -> None:
        self.timer_dropdown.set_sensitive(switch.get_active())

    @guarded
    def on_length_changed(self, row: Adw.SpinRow) -> None:
        # The row's input signal can't hand a value back to GTK from
        # Python, and with IF_VALID the row would put the old length back
        # for 500. The text is replaced once the keystroke is done: GTK
        # refuses a new text in the middle of one.
        text = unicodedata.normalize("NFKC", row.get_text()).strip()
        if text.isascii() and text.isdigit() and int(text) > MAX_LENGTH:
            GLib.idle_add(row.set_text, str(MAX_LENGTH))
        self._update_next()

    @guarded
    def on_start_clicked(self, _widget: Gtk.Widget) -> None:
        session = self.ctx.start_session(self.settings_from_controls())
        self.session = session
        self.trail = []
        self._reset_side()
        self._build_session_map(session)
        self.answer_entry.set_text("")
        self._show_current(session)
        self.title_widget.set_subtitle(labels.session_title(session))
        self._show_page("study")
        self.answer_entry.grab_focus()
        self._start_timer(session)

    # ------------------------------------------------------------------
    # Study page
    # ------------------------------------------------------------------

    def _show_current(self, session: Session) -> None:
        word = session.current
        self.prompt_label.set_label(word.english if word else "")
        self.done_label.set_label(f"{session.done} / {session.total}")
        self.mistakes_label.set_label(
            labels.mistakes_text(session.mistakes, session.late),
        )
        self.progress_bar.set_fraction(
            session.done / session.total if session.total else 0.0
        )
        for key, count in labels.session_counts(session).items():
            self.session_counts[key].set_label(str(count))
        self.words_left.set_label(f"{session.total - session.done} left")
        self._show_session_map(session)

    def _build_session_map(self, session: Session) -> None:
        """Keep the bubbles together even in a short session."""
        _clear(self.session_map)
        count = len(labels.session_slots([], session.total))
        columns = min(count, BUBBLES_PER_ROW)
        self.map_clamp.set_maximum_size(columns * BUBBLE_PITCH)
        self.bubbles = []
        for index in range(count):
            bubble = Gtk.Box(
                hexpand=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                css_classes=["seito-bubble"],
            )
            self.session_map.attach(
                bubble, index % columns, index // columns, 1, 1,
            )
            self.bubbles.append((bubble, None))

    def _show_session_map(self, session: Session) -> None:
        """Fill each bubble on completion, in the worst state on the way."""
        states = labels.session_slots(self.trail, session.total)
        for index, state in enumerate(states):
            bubble, shown = self.bubbles[index]
            if state != shown:
                _set_state_class(bubble, state)
                self.bubbles[index] = (bubble, state)

    def _reset_side(self) -> None:
        self.feedback_status.set_visible(False)
        self.side_stack.set_visible_child_name("idle")

    def _show_feedback(self, result: AnswerResult) -> None:
        self.trail.append(result)
        state = labels.answer_state(result)
        status = self.feedback_status
        status.set_label(labels.VERDICT_CHIPS[state])
        _set_state_class(status, state)
        status.set_visible(True)

        values = self.feedback_values
        values["prompt"].set_label(result.word.english)
        shown, others = labels.feedback_words(self.ctx.words, result)
        # Another word with the same prompt shows nothing of the asked one,
        # which comes back; the verdict's sentence says so instead.
        spelling = shown.japanese if shown else ""
        reading = shown.kana if shown and shown.kana != spelling else ""
        for key, text in (("expected", spelling), ("kana", reading)):
            caption = self.feedback_captions[key]
            caption.set_label(labels.japanese_caption(text) if text else "")
            caption.set_visible(bool(text))
            values[key].set_label(text)
            values[key].set_visible(bool(text))
        self.feedback_note.set_label(labels.verdict(result))
        self.feedback_note.set_visible(shown is None)
        values["answer"].set_label(labels.answer_text(result))
        values["answer"].set_lines(2 if others else 5)
        _set_state_class(
            values["answer"], state if state in ("wrong", "late") else None,
        )
        values["also"].set_label(", ".join(others))
        for widget in (values["also"], self.feedback_captions["also"]):
            widget.set_visible(bool(others))
        self.side_stack.set_visible_child_name("feedback")

    @guarded
    def on_answer_submitted(self, _widget: Gtk.Widget) -> None:
        session = self.session
        if session is None or session.is_finished:
            return
        try:
            result = self.ctx.submit_answer(
                session, self.answer_entry.get_text(),
            )
        except HistoryNotSaved as error:
            # The last answer counted; only its history row is missing.
            # Any other StoreError keeps the word on screen and the text in
            # the field, so Enter after the dialog tries the save again.
            self.trail.append(error.result)
            if session.summary is not None:
                self._show_results(session.summary)
            raise
        if result is None:
            self.answer_entry.grab_focus()
            return
        self.answer_entry.set_text("")
        self._show_feedback(result)
        self._show_current(session)
        if result.finished and session.summary is not None:
            self._show_results(session.summary)
            return
        self._restart_countdown()
        self.answer_entry.grab_focus()

    # ------------------------------------------------------------------
    # Answer timer
    # ------------------------------------------------------------------

    def _start_timer(self, session: Session) -> None:
        """Count down every word of a timed session, from its first one."""
        self._stop_timer()
        self.countdown = self.ctx.countdown(session)
        self.timer_bar.set_visible(self.countdown is not None)
        if self.countdown is None:
            return
        self._update_timer_pause()
        self._restart_countdown()
        self._timer_source = GLib.timeout_add(TIMER_TICK, self.on_timer_tick)

    def _stop_timer(self) -> None:
        if self._timer_source:
            GLib.source_remove(self._timer_source)
            self._timer_source = 0
        self.countdown = None

    def _restart_countdown(self) -> None:
        """Give the word now on screen its full time."""
        if self.countdown is not None:
            self.countdown.start()
            self._show_countdown(self.countdown)

    def _show_countdown(self, countdown: Countdown) -> None:
        self.timer_bar.set_fraction(countdown.fraction())
        if countdown.warning():
            self.timer_bar.add_css_class("seito-timer-low")
        else:
            self.timer_bar.remove_css_class("seito-timer-low")

    def _update_timer_pause(self) -> None:
        """Hold the countdown in the background or under a dialog.

        It goes on with the time it had left once both are over.
        """
        countdown = self.countdown
        if countdown is None:
            return
        if self.is_active() and self.get_visible_dialog() is None:
            countdown.resume()
        else:
            countdown.pause()

    @guarded
    def on_visible_dialog_changed(
        self, _window: Gtk.Window, _pspec: Any,
    ) -> None:
        self._update_timer_pause()

    def on_timer_tick(self) -> bool:
        """Move the bar on, and time the word out once its time is up.

        Not guarded: a guarded handler returns None, which would remove
        the timeout. A word that can't be counted late gets its time again.
        """
        countdown = self.countdown
        if countdown is None:
            self._timer_source = 0
            return GLib.SOURCE_REMOVE
        try:
            # Nothing moves while paused. Time that ran out just before a
            # dialog opened or the window lost focus waits until it's back.
            if countdown.running:
                self._show_countdown(countdown)
                if countdown.expired():
                    self._time_out()
        except Exception as error:
            countdown.start()
            self.report_error(error)
        return GLib.SOURCE_CONTINUE

    def _time_out(self) -> None:
        """Count the word late, drop what was typed and ask it again later."""
        entry = self.answer_entry
        # The input method first, so text still being composed can't come
        # back once the field is cleared.
        entry.reset_im_context()
        entry.set_text("")
        session = self.session
        result = None if session is None else self.ctx.time_out(session)
        if result is None:
            self._stop_timer()
            return
        self._show_feedback(result)
        self._show_current(session)
        self._restart_countdown()
        entry.grab_focus()

    @guarded
    def on_stop_clicked(self, _button: Gtk.Button) -> None:
        session = self.session
        if session is None:
            return
        try:
            summary = session.stop()
        except StoreError:
            if session.summary is not None and session.summary.answers:
                self._show_results(session.summary)
            raise
        if summary.answers:
            self._show_results(summary)
        else:
            self._show_start()

    # ------------------------------------------------------------------
    # Results page
    # ------------------------------------------------------------------

    def _show_results(self, summary: SessionSummary) -> None:
        self._stop_timer()
        title, description = labels.results_text(summary)
        self.results_title.set_label(title)
        self.results_text.set_label(description)
        # A saved, finished session needs no sentence: the score says it.
        self.results_text.set_visible(
            not summary.completed
            or bool(summary.answers and summary.record is None),
        )
        values = labels.result_values(summary)
        for key, label in self.result_values.items():
            self.result_rows[key].set_visible(key in values)
            label.set_label(values.get(key, ""))
        if summary.percent is not None:
            self.results_bar.set_fraction(summary.percent / 100)
        self.results_mode.set_label(
            labels.session_title(self.session) if self.session else "",
        )
        _set_state_class(
            self.results_percent, labels.score_state(summary.percent),
        )
        self._show_missed()
        for scroller in (
            self.score_scroller, self.missed_scroller, self.session_scroller,
        ):
            scroller.get_vadjustment().set_value(0)
        self.title_widget.set_subtitle("")
        self._show_page("results")
        # The stack hands the focus on to the new page. Drop it, so a fast
        # second Enter after the last answer can't press anything here.
        self.set_focus(None)

    def _show_missed(self) -> None:
        """The words answered wrong or late this session, and every word."""
        _clear(self.session_words)
        for word, state in labels.session_words(self.trail):
            pill = Gtk.Box(
                spacing=6, halign=Gtk.Align.START,
                css_classes=["seito-word-pill"],
            )
            pill.append(Gtk.Box(
                valign=Gtk.Align.CENTER,
                css_classes=["seito-dot", state],
            ))
            spelling = _vbox(0, valign=Gtk.Align.CENTER)
            if word.kana != word.japanese:
                spelling.append(Gtk.Label(
                    label=word.kana, css_classes=["seito-jp", "seito-caption"],
                ))
            spelling.append(Gtk.Label(
                label=word.japanese, css_classes=["seito-jp-cell"],
            ))
            pill.append(spelling)
            self.session_words.append(pill)

        missed = labels.missed_words(self.trail)
        _clear(self.missed_list)
        if not missed:
            self.missed_list.append(Gtk.Label(
                label=labels.NOTHING_MISSED, xalign=0,
                css_classes=["seito-muted"],
            ))
            return
        for item in missed:
            line = Gtk.Grid(column_homogeneous=True, column_spacing=10)
            line.attach(Gtk.Label(
                label=item.word.display, xalign=0,
                wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                css_classes=["seito-jp-cell"],
            ), 0, 0, 2, 1)
            line.attach(Gtk.Label(
                label=item.word.english, xalign=0,
                wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
            ), 2, 0, 2, 1)
            count = Gtk.Label(
                label=labels.missed_count_text(item.misses, item.late),
                xalign=1, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                justify=Gtk.Justification.RIGHT,
                css_classes=["seito-miss-count", "numeric"],
            )
            if not item.misses:
                count.add_css_class("late")
            line.attach(count, 4, 0, 1, 1)
            self.missed_list.append(line)

    def _show_start(self) -> None:
        self._stop_timer()
        self.session = None
        self.refresh_start()
        self.title_widget.set_subtitle("")
        self._show_page("start")
        self.start_button.grab_focus()

    def _show_page(self, name: str) -> None:
        """Show a page. Start is the default only on the start page.

        Enter with nothing focused presses the default, and the results
        page must not react to a stray Enter.
        """
        self.stack.set_visible_child_name(name)
        default = self.start_button if name == "start" else None
        self.set_default_widget(default)

    @guarded
    def on_continue_clicked(self, _button: Gtk.Button) -> None:
        self._show_start()

    # ------------------------------------------------------------------
    # Dialogs
    # ------------------------------------------------------------------

    @guarded
    def on_progress_clicked(self, _button: Gtk.Button) -> None:
        self._open_dialog(ProgressDialog)

    @guarded
    def on_words_clicked(self, _button: Gtk.Button) -> None:
        self._open_dialog(WordsDialog)

    def _open_dialog(self, make: Callable[[SeitoWindow], Adw.Dialog]) -> None:
        # A quick second click lands on the button again while the new
        # dialog opens, and would stack a second dialog on the first.
        if self.get_visible_dialog() is not None:
            return
        # Progress can take a moment to build, which isn't the word's time.
        if self.countdown is not None:
            self.countdown.pause()
        try:
            dialog = make(self)
            dialog.connect("closed", self.on_header_dialog_closed)
            dialog.present(self)
        finally:
            self._update_timer_pause()

    def on_header_dialog_closed(self, _dialog: Adw.Dialog) -> None:
        """Put the focus back where the page has it when it opens.

        libadwaita returns it to the header button that opened the
        dialog, where Enter would only open it again.
        """
        page = self.stack.get_visible_child_name()
        if page == "start":
            self.start_button.grab_focus()
        elif page == "results":
            self.set_focus(None)
        else:
            self.answer_entry.grab_focus()

    def on_dialog_closed(self, _dialog: Adw.Dialog, *_args: Any) -> None:
        """Hand the focus back to the answer field during a session."""
        if self.stack.get_visible_child_name() == "study":
            self.answer_entry.grab_focus()

    def report_error(self, error: BaseException) -> None:
        """Show an error in a dialog.

        Errors the learner can act on (a session that can't start, a data
        folder that can't be used) get their own message. Anything else is
        a bug: it is shown with its traceback and passed on to
        sys.excepthook as well.
        """
        details = None
        if isinstance(error, SessionError):
            heading, body = labels.CANT_START, str(error)
        elif isinstance(error, StoreError):
            log.warning("%s", error)
            heading, body = labels.STORE_PROBLEM, str(error)
        else:
            heading = labels.UNEXPECTED
            body = labels.unexpected_text(error)
            details = "".join(traceback.format_exception(error))
            sys.excepthook(type(error), error, error.__traceback__)
        if self._error_dialog is not None:
            return
        self.show_message(heading, body, details)

    def show_message(
        self, heading: str, body: str, details: str | None = None,
    ) -> Adw.AlertDialog:
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("ok", "OK")
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        if details:
            text = Gtk.Label(
                label=details, xalign=0, selectable=True, wrap=True,
                css_classes=["monospace", "caption"],
            )
            dialog.set_extra_child(Gtk.Expander(
                label="Details",
                child=Gtk.ScrolledWindow(
                    child=text, min_content_height=160,
                    hscrollbar_policy=Gtk.PolicyType.NEVER,
                ),
            ))
        dialog.connect("response", self.on_message_closed)
        _close_like_a_window(dialog, self)
        self._error_dialog = dialog
        dialog.present(self)
        return dialog

    def on_message_closed(
        self, dialog: Adw.AlertDialog, _response: str,
    ) -> None:
        self._error_dialog = None
        self.on_dialog_closed(dialog)


class ProgressDialog(Adw.Dialog):
    """Counts, the success chart and the session history."""

    def __init__(self, window: SeitoWindow) -> None:
        # A dialog with a breakpoint needs a minimum size of its own; this
        # is the smallest phone screen libadwaita supports.
        super().__init__(
            title="Progress", content_width=PROGRESS_SIZE[0],
            content_height=PROGRESS_SIZE[1],
            width_request=360, height_request=294,
        )
        self.main_window = window
        self._style_handler = 0
        self._redraw_source = 0
        self.chart_box: Gtk.Box | None = None
        ctx = window.ctx
        overview = ctx.overview()
        history = ctx.history()

        content = _vbox(12, margin_top=4, margin_bottom=18,
                        margin_start=20, margin_end=20)
        self.stats, self.stat_values = _stat_row(labels.PROGRESS_STATS)
        self.stats.add_css_class("compact")
        # Six tiles that don't fit on one line go three and three rather
        # than five and one. The width is what six tiles need, in sp so it
        # follows the text size as the tiles do.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 510sp"),
        )
        three = GObject.Value(GObject.TYPE_UINT, 3)
        narrow.add_setter(self.stats, "max-children-per-line", three)
        self.add_breakpoint(narrow)
        numbers = labels.overview_values(overview)
        for key, label in self.stat_values.items():
            label.set_label(numbers[key])
        content.append(self.stats)

        if history:
            # The chart first and across, the history under it; both take
            # any height the dialog gains.
            chart_card = _vbox(2, "seito-card-pad", "seito-chart-card", vexpand=True)
            chart_card.append(_eyebrow(labels.CHART_TITLE, margin_top=2))
            self.chart_box = Gtk.Box(vexpand=True)
            chart_card.append(self.chart_box)
            content.append(chart_card)
            history_card = _vbox(0, "seito-card-pad", "seito-history-card", vexpand=True)
            history_card.append(self._build_table(history))
            content.append(history_card)
            self.show_chart()
        else:
            content.append(Adw.StatusPage(
                title=labels.NO_SESSIONS,
                description=labels.NO_SESSIONS_HINT,
                vexpand=True, css_classes=["compact"],
            ))

        # A quarter-screen window is too short for the chart and the
        # history, so the content scrolls. It stays at the top when the
        # dialog puts the focus on the first history row.
        self.scroller = Gtk.ScrolledWindow(
            child=Gtk.Viewport(child=content, scroll_to_focus=False),
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        view = Adw.ToolbarView(content=self.scroller)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        _close_like_a_window(self, window)
        self.connect("map", self.on_map)
        self.connect("unmap", self.on_unmap)

    def report_error(self, error: BaseException) -> None:
        self.main_window.report_error(error)

    def _build_table(self, history: list[SessionRecord]) -> Gtk.Widget:
        model = Gio.ListStore(item_type=HistoryItem)
        for record in reversed(history):
            model.append(HistoryItem(record))
        # Tab moves past the table in one step; the arrows move through it.
        self.table = Gtk.ColumnView(
            model=Gtk.NoSelection(model=model),
            reorderable=False,
            tab_behavior=Gtk.ListTabBehavior.ITEM,
            css_classes=["data-table"],
        )
        for column, (title, numeric) in enumerate(
            zip(labels.HISTORY_COLUMNS, HISTORY_NUMERIC, strict=True),
        ):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.on_cell_setup, numeric)
            factory.connect("bind", self.on_cell_bind, column)
            self.table.append_column(Gtk.ColumnViewColumn(
                title=title, factory=factory, expand=True,
            ))
        return Gtk.ScrolledWindow(
            child=self.table, vexpand=True,
            min_content_height=HISTORY_MIN_HEIGHT,
        )

    @guarded
    def on_cell_setup(
        self,
        _factory: Gtk.SignalListItemFactory,
        item: Gtk.ListItem,
        numeric: bool,
    ) -> None:
        # Left-aligned like the column titles, which GTK can't align right.
        label = Gtk.Label(xalign=0)
        if numeric:
            label.add_css_class("numeric")
        item.set_child(label)

    @guarded
    def on_cell_bind(
        self,
        _factory: Gtk.SignalListItemFactory,
        item: Gtk.ListItem,
        column: int,
    ) -> None:
        record = item.get_item().record
        item.get_child().set_label(labels.history_cells(record)[column])

    def _make_chart(self) -> Gtk.Widget:
        try:
            from matplotlib.backends.backend_gtk4agg import FigureCanvasGTK4Agg
        except ImportError as error:
            # Arch packages pycairo apart from PyGObject. The rest of the
            # dialog works without it.
            return Gtk.Label(
                label=f"The chart needs pycairo: {error}",
                wrap=True, hexpand=True, css_classes=["seito-muted"],
            )
        figure = self.main_window.ctx.build_chart(
            background=_surface_hex(),
            font=UI_FONT,
            colors=theme.chart_colors(
                Adw.StyleManager.get_default().get_dark(), _palette,
            ),
        )
        # The background color still rings the markers, but the figure
        # itself is see-through so it sits on whatever the dialog paints.
        figure.patch.set_alpha(0)
        for axes in figure.axes:
            axes.patch.set_alpha(0)
        canvas = FigureCanvasGTK4Agg(figure)
        # matplotlib paints its canvas white through this style class.
        canvas.remove_css_class("matplotlib-canvas")
        # A focused canvas swallows every key, Escape included.
        canvas.set_focusable(False)
        # It would also take every wheel turn over it, so the dialog only
        # scrolled with the pointer beside the chart. The chart has no zoom.
        for controller in list(canvas.observe_controllers()):
            if isinstance(controller, Gtk.EventControllerScroll):
                canvas.remove_controller(controller)
        canvas.set_size_request(-1, CHART_MIN_HEIGHT)
        canvas.set_hexpand(True)
        canvas.set_vexpand(True)
        return canvas

    def show_chart(self) -> None:
        """Draw the chart again with a new figure in the current theme."""
        box = self.chart_box
        if box is None:
            return
        old = box.get_first_child()
        if old is not None:
            box.remove(old)
        box.append(self._make_chart())

    @guarded
    def on_map(self, _widget: Gtk.Widget) -> None:
        if not self._style_handler:
            self._style_handler = Adw.StyleManager.get_default().connect(
                "notify::dark", self.on_dark_changed,
            )
        if self.on_theme_switched not in _theme_listeners:
            _theme_listeners.append(self.on_theme_switched)

    @guarded
    def on_unmap(self, _widget: Gtk.Widget) -> None:
        if self._style_handler:
            Adw.StyleManager.get_default().disconnect(self._style_handler)
            self._style_handler = 0
        if self.on_theme_switched in _theme_listeners:
            _theme_listeners.remove(self.on_theme_switched)

    @guarded
    def on_dark_changed(self, _manager: Adw.StyleManager, _pspec: Any) -> None:
        self._queue_redraw()

    @guarded
    def on_theme_switched(self) -> None:
        self._queue_redraw()

    def _queue_redraw(self) -> None:
        """Redraw the chart once, however many changes led here.

        The new theme's colors apply from the next turn of the main loop,
        and the markers are ringed in the window color.
        """
        if not self._redraw_source:
            self._redraw_source = GLib.idle_add(self._redraw_chart)

    @guarded
    def _redraw_chart(self) -> bool:
        self._redraw_source = 0
        self.show_chart()
        return GLib.SOURCE_REMOVE


class WordsDialog(Adw.Dialog):
    """Every word with its progress and schedule, to search and sort."""

    def __init__(self, window: SeitoWindow) -> None:
        # Wide enough for every column at a 12 pt font. The minimum size is
        # what a breakpoint needs, as in ProgressDialog.
        super().__init__(
            title=labels.WORDS_TITLE, content_width=960, content_height=600,
            width_request=360, height_request=294,
        )
        self.main_window = window
        ctx = window.ctx
        self.today = ctx.today()
        rows = ctx.word_rows()
        self.total = len(rows)

        self.search_entry = Gtk.SearchEntry(
            placeholder_text=labels.WORDS_SEARCH_HINT, hexpand=True,
        )
        self.search_entry.connect("search-changed", self.on_filters_changed)
        # The entry keeps Escape for itself, which would leave the dialog
        # open while the search has the focus.
        self.search_entry.connect("stop-search", self.on_stop_search)
        show_strip, self.show_toggles = _segmented(labels.SHOW_CHOICES)
        show_strip.set_homogeneous(False)
        show_strip.add_css_class("compact")
        show_strip.update_property(
            [Gtk.AccessibleProperty.LABEL], [labels.SHOW_TITLE],
        )
        for button in self.show_toggles.values():
            button.connect("toggled", self.on_show_toggled)
        group_box, self.group_dropdown = _dropdown(
            labels.GROUP_TITLE, labels.GROUP_CHOICES,
        )
        self.group_dropdown.connect("notify::selected", self.on_filters_changed)
        filters = Gtk.Box(spacing=12)
        filters.append(self.search_entry)
        filters.append(show_strip)
        # The search and the filters don't fit side by side on a phone, so
        # they stack there.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 560sp"),
        )
        vertical = GObject.Value(Gtk.Orientation, Gtk.Orientation.VERTICAL)
        narrow.add_setter(filters, "orientation", vertical)
        self.add_breakpoint(narrow)

        self.count_label = Gtk.Label(
            xalign=1, hexpand=True, css_classes=["seito-caption", "numeric"],
        )
        second = Gtk.Box(spacing=12)
        second.append(group_box)
        second.append(self.count_label)
        self.empty_page = Adw.StatusPage(css_classes=["compact"])
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(self._build_table(rows), "table")
        self.stack.add_named(self.empty_page, "empty")

        content = _vbox(
            12, margin_top=8, margin_bottom=22, margin_start=22, margin_end=22,
        )
        for widget in (filters, second, self.stack):
            content.append(widget)
        view = Adw.ToolbarView(content=content)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self.set_focus(self.search_entry)
        _close_like_a_window(self, window)
        self._show_matches()

    def report_error(self, error: BaseException) -> None:
        self.main_window.report_error(error)

    def _build_table(self, rows: list[WordRow]) -> Gtk.Widget:
        model = Gio.ListStore(item_type=WordItem)
        model.splice(0, 0, [WordItem(row) for row in rows])
        self.filter = Gtk.CustomFilter.new(self._is_shown)
        self.matches = Gtk.FilterListModel(model=model, filter=self.filter)
        # Tab moves past the table in one step; the arrows move through it.
        self.table = Gtk.ColumnView(
            reorderable=False,
            tab_behavior=Gtk.ListTabBehavior.ITEM,
            css_classes=["data-table"],
        )
        # The table's sorter follows the column header clicks.
        ordered = Gtk.SortListModel(
            model=self.matches, sorter=self.table.get_sorter(),
        )
        self.table.set_model(Gtk.NoSelection(model=ordered))
        for column, (title, numeric) in enumerate(
            zip(labels.WORD_COLUMNS, labels.WORD_NUMERIC, strict=True),
        ):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.on_cell_setup, numeric, column)
            factory.connect("bind", self.on_cell_bind, column)
            self.table.append_column(Gtk.ColumnViewColumn(
                title=title, factory=factory,
                sorter=Gtk.CustomSorter.new(self._compare_words, column),
            ))
        self.table.sort_by_column(
            self.table.get_columns().get_item(0), Gtk.SortType.ASCENDING,
        )
        # Connected after the model's own handler, so the rows are in their
        # new order by the time it runs.
        self.table.get_sorter().connect("changed", self.on_sort_changed)
        self.scroller = Gtk.ScrolledWindow(
            child=self.table, css_classes=["card"],
        )
        self._fit_pending = False
        # Wide enough for every meaning, so the table shows fewer columns
        # before it cuts one short.
        self._english_width = min(
            max(
                (self.table.create_pango_layout(row.word.english)
                 .get_pixel_size()[0] for row in rows),
                default=0,
            ) + CELL_PADDING,
            ENGLISH_MAX_WIDTH,
        )
        adjustment = self.scroller.get_hadjustment()
        adjustment.connect("notify::page-size", self.on_table_resized)
        adjustment.connect("changed", self.on_table_resized)
        return self.scroller

    def on_table_resized(self, *_args: Any) -> None:
        if not self._fit_pending:
            self._fit_pending = True
            GLib.idle_add(self._fit_english)

    def _fit_english(self) -> bool:
        """Size English so the view ends on the last column that fits."""
        self._fit_pending = False
        page = int(self.scroller.get_hadjustment().get_page_size())
        # Each column ends where the next one's title starts.
        header = self.table.get_first_child()
        starts = []
        title = header.get_first_child()
        while title is not None:
            found, point = title.compute_point(header, Graphene.Point())
            starts.append(point.x if found else 0)
            title = title.get_next_sibling()
        if page <= 0 or len(starts) != len(labels.WORD_COLUMNS):
            return GLib.SOURCE_REMOVE
        ends = [*starts[1:], header.get_width()]
        widths = [round(end - start) for start, end in zip(starts, ends)]
        # The most columns that leave English all it needs, else the most
        # that leave it its minimum.
        rooms = [
            page - (round(ends[last]) - widths[ENGLISH_COLUMN])
            for last in range(len(widths) - 1, ENGLISH_COLUMN, -1)
        ]
        target = next(
            (room for room in rooms if room >= self._english_width),
            next(
                (room for room in rooms if room >= ENGLISH_MIN_WIDTH),
                ENGLISH_MIN_WIDTH,
            ),
        )
        column = self.table.get_columns().get_item(ENGLISH_COLUMN)
        if abs(column.get_fixed_width() - target) > 1:
            column.set_fixed_width(target)
        return GLib.SOURCE_REMOVE

    def _compare_words(
        self, first: WordItem, second: WordItem, column: int,
    ) -> int:
        """Order two items by labels.WORD_COLUMNS[column].

        The table turns the result around for a descending sort. Equal
        keys go by rank either way, so a column sorted before has no say,
        as in the Qt version.
        """
        sorter = self.table.get_sorter()
        descending = (
            sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        )
        order = labels.compare_word_keys(
            first.keys[column], second.keys[column], descending,
        )
        if order:
            return order
        one, other = first.row.word.id, second.row.word.id
        rank = (one > other) - (one < other)
        return -rank if descending else rank

    def selected_show(self) -> Show:
        for show, button in self.show_toggles.items():
            if button.get_active():
                return show
        return Show.ALL

    @guarded
    def on_show_toggled(self, button: Gtk.ToggleButton) -> None:
        if button.get_active():
            self.on_filters_changed()

    def selected_group(self) -> int | None:
        return list(labels.GROUP_CHOICES)[self.group_dropdown.get_selected()]

    def _is_shown(self, item: WordItem) -> bool:
        return word_row_matches(
            item.row, self.search_entry.get_text(), self.selected_show(),
            self.selected_group(), self.today,
        )

    def _show_matches(self) -> None:
        """Count what the filters let through, or say why nothing is."""
        shown = self.matches.get_n_items()
        self.count_label.set_label(labels.words_count_text(shown, self.total))
        if shown:
            self.stack.set_visible_child_name("table")
            return
        title, hint = labels.words_empty_text(
            self.search_entry.get_text(), self.selected_show(),
            self.selected_group(),
        )
        self.empty_page.set_title(title)
        self.empty_page.set_description(hint)
        self.stack.set_visible_child_name("empty")

    def _scroll_to_top(self) -> None:
        # The list otherwise keeps the row it was on in view, with the
        # first rows of the new filter or order above it.
        if self.matches.get_n_items():
            self.table.scroll_to(0, None, Gtk.ListScrollFlags.NONE, None)

    @guarded
    def on_filters_changed(self, *_args: Any) -> None:
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._scroll_to_top()
        self._show_matches()

    @guarded
    def on_sort_changed(
        self, _sorter: Gtk.Sorter, _change: Gtk.SorterChange,
    ) -> None:
        self._scroll_to_top()

    @guarded
    def on_stop_search(self, _entry: Gtk.SearchEntry) -> None:
        self.close()

    @guarded
    def on_cell_setup(
        self,
        _factory: Gtk.SignalListItemFactory,
        item: Gtk.ListItem,
        numeric: bool,
        column: int,
    ) -> None:
        # Left-aligned like the column titles, which GTK can't align right.
        label = Gtk.Label(xalign=0)
        if numeric:
            label.add_css_class("numeric")
        if column in JAPANESE_COLUMNS:
            label.add_css_class("seito-jp-cell")
        if column == ENGLISH_COLUMN:
            label.set_ellipsize(Pango.EllipsizeMode.END)
        if column == STATUS_COLUMN:
            label.set_halign(Gtk.Align.START)
            label.set_valign(Gtk.Align.CENTER)
            label.add_css_class("seito-chip")
        item.set_child(label)

    @guarded
    def on_cell_bind(
        self,
        _factory: Gtk.SignalListItemFactory,
        item: Gtk.ListItem,
        column: int,
    ) -> None:
        row = item.get_item().row
        label = item.get_child()
        label.set_label(labels.word_cells(row, self.today)[column])
        if column == STATUS_COLUMN:
            _set_status_chip(label, row.status)


def open_window(app: Adw.Application, ctx: AppContext) -> SeitoWindow:
    """Show the main window, creating it the first time.

    A window already open has its counts read again, since it may have
    been open since yesterday.
    """
    window = app.get_active_window()
    if isinstance(window, SeitoWindow):
        window.present()
        window.refresh_start()
        return window
    window = SeitoWindow(app, ctx)
    window.present()
    window.refresh_start()
    return window


def run(ctx: AppContext) -> int:
    """Run the app until its window is closed and return the exit code.

    SIGTERM, as sent at logout or by kill, and SIGHUP, as sent when the
    terminal it was started from closes, quit the main loop like closing
    the window, so the running session is still saved. Ctrl+C is handled
    by PyGObject, which quits and then raises KeyboardInterrupt.
    """
    app = Adw.Application(application_id=ctx.app_id)
    failed: list[BaseException] = []
    signals: list[int] = []

    def on_activate(application: Adw.Application) -> None:
        try:
            open_window(application, ctx)
        except Exception as error:
            log.exception("Can't open the main window")
            failed.append(error)

    def quit_on(number: int) -> Callable[[], bool]:
        def handler() -> bool:
            signals.append(number)
            app.quit()
            return GLib.SOURCE_CONTINUE

        return handler

    app.connect("activate", on_activate)
    watches = [
        _unix_signal_add(GLib.PRIORITY_DEFAULT, number, quit_on(number))
        for number in (signal.SIGTERM, signal.SIGHUP)
    ]
    try:
        status = app.run(ctx.argv)
    finally:
        for watch in watches:
            GLib.source_remove(watch)
    if failed:
        return 1
    return 128 + signals[0] if signals else status

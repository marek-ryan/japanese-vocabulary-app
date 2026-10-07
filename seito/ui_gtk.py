"""GTK 4 and libadwaita interface.

One window holds the start, study and results pages in a Gtk.Stack under
a shared header bar. Progress opens in an Adw.Dialog with the chart and
the session history. Signal handlers go through `guarded`, so an error
ends up in a dialog instead of leaving a button that silently does
nothing.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import signal
import sys
import traceback
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import (  # noqa: E402
    Adw,
    Gdk,
    Gio,
    GLib,
    GObject,
    Gtk,
    Pango,
)

from seito import labels  # noqa: E402
from seito.labels import percent_text  # noqa: E402
from seito.session import (  # noqa: E402
    MAX_LENGTH,
    MIN_LENGTH,
    AnswerResult,
    Overview,
    Session,
    SessionError,
    SessionSummary,
    Settings,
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
# Longer than any word in the list, short enough to show in full.
MAX_ANSWER_LENGTH = 40
# Tall enough for the whole start page. On a shorter screen the window gets
# less and the page scrolls, with Start still in view below it.
PREFERRED_HEIGHT = 860

CSS = """
/* dim-label fades text to about 3.2:1 on the light window. Small print
   here keeps 4.5:1, as in the Qt version. */
.seito-muted { opacity: 0.7; }
/* Option rows as compact as plain list rows, so the whole start page
   fits a window of PREFERRED_HEIGHT. */
row.seito-option > box.header { min-height: 36px; }
.seito-answer { font-size: 1.6em; }
.seito-feedback { padding: 14px 18px; }
.seito-surface-probe { color: @window_bg_color; }
/* libadwaita fades column headers to about 2:1 contrast. */
columnview.data-table > header > button > box { color: currentColor; }
"""

HandlerT = TypeVar("HandlerT", bound=Callable[..., Any])

_css_provider: Gtk.CssProvider | None = None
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


def _font_family(settings: Gtk.Settings) -> str | None:
    name = settings.props.gtk_font_name or ""
    return Pango.FontDescription.from_string(name).get_family()


def _font_css(settings: Gtk.Settings) -> str:
    """The interface font, with a Japanese font before any other fallback."""
    family = _font_family(settings)
    families = [family, *JAPANESE_FONTS] if family else list(JAPANESE_FONTS)
    listed = ", ".join(f'"{item}"' for item in families)
    return f"window {{ font-family: {listed}, sans-serif; }}\n"


def _install_css(display: Gdk.Display) -> None:
    global _css_provider
    if _css_provider is not None:
        return
    provider = _css_provider = Gtk.CssProvider()
    settings = Gtk.Settings.get_for_display(display)

    def load(*_args: Any) -> None:
        provider.load_from_string(_font_css(settings) + CSS)

    load()
    settings.connect("notify::gtk-font-name", load)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )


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


def _unix_signal_add(
    priority: int, number: int, handler: Callable[[], bool],
) -> int:
    """GLibUnix.signal_add where it exists, else GLib.unix_signal_add.

    Newer PyGObject deprecates the GLib name, and older releases, such as
    Ubuntu 24.04's, have only that one.
    """
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
    except (ImportError, ValueError):
        return GLib.unix_signal_add(priority, number, handler)
    return GLibUnix.signal_add(priority, number, handler)


def _surface_hex() -> str:
    """The theme's window background as #rrggbb, read through a probe label."""
    rgba = Gtk.Label(css_classes=["seito-surface-probe"]).get_color()
    return "#" + "".join(
        f"{round(channel * 255):02x}"
        for channel in (rgba.red, rgba.green, rgba.blue)
    )


def _stat_tile(caption: str) -> tuple[Gtk.Box, Gtk.Label]:
    """A big number over a small caption. Returns the tile and the number."""
    value = Gtk.Label(label="-", css_classes=["title-1", "numeric"])
    name = Gtk.Label(label=caption, css_classes=["caption", "seito-muted"])
    tile = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    tile.append(value)
    tile.append(name)
    return tile, value


def _stat_row(
    captions: dict[str, str],
) -> tuple[Gtk.FlowBox, dict[str, Gtk.Label]]:
    """Tiles side by side that wrap onto a second line in a narrow window.

    The tiles only show numbers, so focus skips the whole box: a flow box
    with no focusable child would otherwise keep Tab from leaving it.
    """
    row = Gtk.FlowBox(
        homogeneous=True,
        min_children_per_line=2,
        max_children_per_line=len(captions),
        column_spacing=12,
        row_spacing=12,
        selection_mode=Gtk.SelectionMode.NONE,
        can_focus=False,
    )
    values = {}
    for key, caption in captions.items():
        tile, values[key] = _stat_tile(caption)
        row.append(tile)
    return row, values


def _option_row(
    check: Gtk.CheckButton, suffix: Gtk.Widget | None = None,
) -> Adw.ActionRow:
    """A boxed-list row for one check or radio button and its label.

    The row takes the focus and Space toggles the button, so each option
    is one Tab stop and the arrow keys move between them. A click on the
    button or its label is handled by the button and toggles it once.
    """
    # can-focus rather than focusable: a radio button that can't take the
    # focus still claims it, which would stop Tab on its row.
    check.set_can_focus(False)
    check.set_hexpand(True)
    row = Adw.ActionRow(activatable_widget=check)
    row.add_css_class("seito-option")
    row.add_prefix(check)
    if suffix is not None:
        row.add_suffix(suffix)
    return row


def _value_row(title: str) -> tuple[Adw.ActionRow, Gtk.Label]:
    row = Adw.ActionRow(title=title, focusable=False)
    value = Gtk.Label(css_classes=["numeric"])
    row.add_suffix(value)
    return row, value


class HistoryItem(GObject.Object):
    """One finished session, as an item of the history table's model."""

    __gtype_name__ = "SeitoHistoryItem"

    def __init__(self, record: SessionRecord) -> None:
        super().__init__()
        self.record = record


# For each of labels.HISTORY_COLUMNS: the cell text and whether it is a
# number.
HistoryCell = tuple[Callable[[SessionRecord], str], bool]
HISTORY_CELLS: tuple[HistoryCell, ...] = (
    (lambda record: record.finished.strftime("%Y-%m-%d %H:%M"), False),
    (lambda record: record.mode_label, False),
    (lambda record: str(record.words), True),
    (lambda record: str(record.mistakes), True),
    (lambda record: percent_text(record.percent), True),
)


class SeitoWindow(Adw.ApplicationWindow):
    """The main window with its start, study and results pages."""

    def __init__(self, application: Adw.Application, ctx: AppContext) -> None:
        super().__init__(application=application, title=ctx.title)
        self.ctx = ctx
        self.session: Session | None = None
        self.overview: Overview | None = None
        self._error_dialog: Adw.AlertDialog | None = None
        self.set_default_size(720, self._default_height())

        self.title_widget = Adw.WindowTitle(title=ctx.title)
        header = Adw.HeaderBar(title_widget=self.title_widget)
        self.progress_button = Gtk.Button(
            label="Progress", tooltip_text="Chart and session history",
        )
        self.progress_button.connect("clicked", self.on_progress_clicked)
        header.pack_end(self.progress_button)

        self.stack = Gtk.Stack(
            transition_type=Gtk.StackTransitionType.CROSSFADE,
            transition_duration=120,
        )
        self.stack.add_named(self._build_start_page(), "start")
        self.stack.add_named(self._build_study_page(), "study")
        self.stack.add_named(self._build_results_page(), "results")

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_content(view)
        self._apply_settings(ctx.settings)
        self._show_page("start")
        self.start_button.grab_focus()
        _install_css(self.get_display())
        _install_close_hook()

    @staticmethod
    def _default_height() -> int:
        """PREFERRED_HEIGHT, or less on a screen that is not that tall."""
        display = Gdk.Display.get_default()
        monitors = display.get_monitors() if display is not None else None
        if not monitors or monitors.get_n_items() == 0:
            return PREFERRED_HEIGHT
        heights = [
            monitors.get_item(index).get_geometry().height
            for index in range(monitors.get_n_items())
        ]
        return min(PREFERRED_HEIGHT, max(560, int(min(heights) * 0.85)))

    # ------------------------------------------------------------------
    # Building the pages
    # ------------------------------------------------------------------

    def _build_start_page(self) -> Gtk.Widget:
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        stats, self.start_stats = _stat_row(labels.START_STATS)
        column.append(stats)

        session_group = Adw.PreferencesGroup(title="Session")
        self.mode_checks: dict[Mode, Gtk.CheckButton] = {}
        leader: Gtk.CheckButton | None = None
        for mode, label in labels.MODE_CHOICES.items():
            check = Gtk.CheckButton(label=label)
            if leader is None:
                leader = check
            else:
                check.set_group(leader)
            check.connect("toggled", self.on_mode_toggled)
            session_group.add(_option_row(check))
            self.mode_checks[mode] = check

        self.length_row = Adw.SpinRow(
            title=labels.LENGTH,
            adjustment=Gtk.Adjustment(
                lower=MIN_LENGTH, upper=MAX_LENGTH,
                step_increment=1, page_increment=5,
            ),
        )
        session_group.add(self.length_row)

        words = self.ctx.words
        # Not a focus stop of its own: Tab goes straight to the fields.
        self.range_row = Adw.ActionRow(
            title=labels.RANGE_TITLE, subtitle=labels.range_hint(words),
            focusable=False,
        )
        self.from_entry = self._range_entry("From")
        self.to_entry = self._range_entry("To")
        for widget in (
            Gtk.Label(label=labels.RANGE_FROM), self.from_entry,
            Gtk.Label(label=labels.RANGE_TO), self.to_entry,
        ):
            self.range_row.add_suffix(widget)
        session_group.add(self.range_row)

        self.mode_hint = Gtk.Label(
            xalign=0, wrap=True, margin_top=8,
            css_classes=["seito-muted", "caption"],
        )
        session_group.add(self.mode_hint)
        column.append(session_group)

        self.category_group = Adw.PreferencesGroup(
            title=labels.NEW_WORDS_FROM,
        )
        self.category_checks: dict[int, Gtk.CheckButton] = {}
        self.category_counts: dict[int, Gtk.Label] = {}
        for number in words.categories:
            check = Gtk.CheckButton(
                label=CATEGORY_NAMES.get(number, f"Group {number}"),
            )
            count = Gtk.Label(css_classes=["seito-muted", "numeric"])
            self.category_group.add(_option_row(check, count))
            self.category_checks[number] = check
            self.category_counts[number] = count
        column.append(self.category_group)

        clamp = Adw.Clamp(
            child=column, maximum_size=560,
            margin_top=24, margin_bottom=24, margin_start=12, margin_end=12,
        )
        scroller = Gtk.ScrolledWindow(
            child=clamp, vexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )

        self.start_button = Gtk.Button(
            label="Start", css_classes=["suggested-action", "pill"],
        )
        self.start_button.connect("clicked", self.on_start_clicked)
        bar = Gtk.Box(
            halign=Gtk.Align.CENTER,
            margin_top=12, margin_bottom=12, margin_start=12, margin_end=12,
        )
        bar.append(self.start_button)

        # The Start button lives in a bar below the scrolled options so it
        # stays in view however small the window is.
        page = Adw.ToolbarView(content=scroller)
        page.add_bottom_bar(bar)
        return page

    def _range_entry(self, name: str) -> Gtk.Entry:
        entry = Gtk.Entry(
            width_chars=5, max_width_chars=5, xalign=0.5,
            valign=Gtk.Align.CENTER, tooltip_text=name,
            input_purpose=Gtk.InputPurpose.DIGITS,
        )
        entry.connect("activate", self.on_start_clicked)
        return entry

    def _build_study_page(self) -> Gtk.Widget:
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        counts = Gtk.Box(spacing=12)
        self.done_label = Gtk.Label(
            xalign=0, hexpand=True, css_classes=["seito-muted", "numeric"],
        )
        self.mistakes_label = Gtk.Label(
            xalign=1, css_classes=["seito-muted", "numeric"],
        )
        counts.append(self.done_label)
        counts.append(self.mistakes_label)
        column.append(counts)
        self.progress_bar = Gtk.ProgressBar()
        column.append(self.progress_bar)

        self.prompt_label = Gtk.Label(
            wrap=True, justify=Gtk.Justification.CENTER, margin_top=24,
            css_classes=["title-1"],
        )
        column.append(self.prompt_label)
        column.append(Gtk.Label(
            label=labels.PROMPT_HINT, wrap=True,
            justify=Gtk.Justification.CENTER, css_classes=["seito-muted"],
        ))

        self.answer_entry = Gtk.Entry(
            xalign=0.5,
            max_length=MAX_ANSWER_LENGTH,
            input_hints=Gtk.InputHints.NO_SPELLCHECK,
            css_classes=["seito-answer"],
        )
        self.answer_entry.connect("activate", self.on_answer_submitted)
        column.append(self.answer_entry)

        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        self.stop_button = Gtk.Button(label="Stop", css_classes=["pill"])
        self.stop_button.connect("clicked", self.on_stop_clicked)
        self.submit_button = Gtk.Button(
            label="Submit", css_classes=["suggested-action", "pill"],
        )
        self.submit_button.connect("clicked", self.on_answer_submitted)
        buttons.append(self.stop_button)
        buttons.append(self.submit_button)
        column.append(buttons)

        self.feedback = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12,
            visible=False, css_classes=["card", "seito-feedback"],
        )
        self.feedback_status = Gtk.Label(xalign=0, css_classes=["heading"])
        self.feedback.append(self.feedback_status)
        grid = Gtk.Grid(column_spacing=18, row_spacing=6)
        self.feedback_values: dict[str, Gtk.Label] = {}
        self.feedback_captions: dict[str, Gtk.Label] = {}
        for row, (key, caption) in enumerate(labels.FEEDBACK_ROWS):
            name = Gtk.Label(
                label=caption, xalign=0, valign=Gtk.Align.BASELINE_CENTER,
                css_classes=["seito-muted"],
            )
            grid.attach(name, 0, row, 1, 1)
            # WORD_CHAR breaks a long answer typed without spaces, which
            # would otherwise widen the window for good.
            value = Gtk.Label(
                xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                hexpand=True, valign=Gtk.Align.BASELINE_CENTER,
            )
            grid.attach(value, 1, row, 1, 1)
            self.feedback_values[key] = value
            self.feedback_captions[key] = name
        self.feedback.append(grid)
        column.append(self.feedback)

        clamp = Adw.Clamp(
            child=column, maximum_size=560,
            margin_top=24, margin_bottom=24, margin_start=12, margin_end=12,
        )
        return Gtk.ScrolledWindow(
            child=clamp, hscrollbar_policy=Gtk.PolicyType.NEVER,
        )

    def _build_results_page(self) -> Gtk.Widget:
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        rows = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"],
        )
        self.result_values: dict[str, Gtk.Label] = {}
        for key, title in labels.RESULT_ROWS:
            row, self.result_values[key] = _value_row(title)
            rows.append(row)
        column.append(rows)

        # Progress stays in the header bar, as on every other page.
        self.continue_button = Gtk.Button(
            label="Continue", css_classes=["suggested-action", "pill"],
            halign=Gtk.Align.CENTER,
        )
        self.continue_button.connect("clicked", self.on_continue_clicked)
        column.append(self.continue_button)

        self.results_page = Adw.StatusPage(
            child=Adw.Clamp(child=column, maximum_size=480),
        )
        return self.results_page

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
        self.category_group.set_visible(mode is Mode.SRS)
        self.mode_hint.set_label(labels.mode_hint(
            mode, self.overview, self.ctx.settings.new_per_day,
        ))

    def settings_from_controls(self) -> Settings:
        """The start page's choices. Raises InvalidRange for bad ranks."""
        mode = self.selected_mode()
        self.length_row.update()
        settings = dataclasses.replace(
            self.ctx.settings,
            mode=mode,
            length=int(self.length_row.get_value()),
            categories=frozenset(
                number for number, check in self.category_checks.items()
                if check.get_active()
            ),
        )
        if mode is Mode.RANGE:
            start, end = self.ctx.parse_range(
                self.from_entry.get_text(), self.to_entry.get_text(),
            )
            settings = dataclasses.replace(
                settings, range_start=start, range_end=end,
            )
        return settings

    @guarded
    def refresh_start(self) -> None:
        """Reload the counts shown on the start page.

        If they can't be read, the tiles show "-" rather than zeros, which
        would look like lost progress, and the error goes to a dialog.
        """
        try:
            overview = self.ctx.overview()
        except Exception:
            self.overview = None
            for label in (
                *self.start_stats.values(), *self.category_counts.values(),
            ):
                label.set_label("-")
            self._update_mode_rows()
            raise
        self.overview = overview
        stats = self.start_stats
        stats["due"].set_label(str(overview.due))
        stats["new"].set_label(str(overview.new_today))
        stats["studied"].set_label(str(overview.studied))
        stats["accuracy"].set_label(percent_text(overview.accuracy))
        for info in overview.categories:
            if info.number in self.category_checks:
                self.category_checks[info.number].set_label(info.label)
                self.category_counts[info.number].set_label(
                    labels.new_count(info),
                )
        self._update_mode_rows()

    @guarded
    def on_mode_toggled(self, _check: Gtk.CheckButton) -> None:
        self._update_mode_rows()

    @guarded
    def on_start_clicked(self, _widget: Gtk.Widget) -> None:
        session = self.ctx.start_session(self.settings_from_controls())
        self.session = session
        self.feedback.set_visible(False)
        self.answer_entry.set_text("")
        self._show_current(session)
        self.title_widget.set_subtitle(labels.session_title(session))
        self._show_page("study")
        self.answer_entry.grab_focus()

    # ------------------------------------------------------------------
    # Study page
    # ------------------------------------------------------------------

    def _show_current(self, session: Session) -> None:
        word = session.current
        self.prompt_label.set_label(word.english if word else "")
        self.done_label.set_label(f"{session.done} / {session.total}")
        self.mistakes_label.set_label(labels.mistakes_text(session.mistakes))
        self.progress_bar.set_fraction(
            session.done / session.total if session.total else 0.0
        )

    def _show_feedback(self, result: AnswerResult) -> None:
        status = self.feedback_status
        status.set_label("Correct" if result.correct else "Wrong")
        status.remove_css_class("error" if result.correct else "success")
        status.add_css_class("success" if result.correct else "error")

        shown, others = labels.feedback_words(self.ctx.words, result)
        values = self.feedback_values
        values["expected"].set_label(shown.display)
        if result.correct:
            values["expected"].remove_css_class("title-2")
        else:
            values["expected"].add_css_class("title-2")
        values["also"].set_label(", ".join(others))
        for widget in (values["also"], self.feedback_captions["also"]):
            widget.set_visible(bool(others))
        values["prompt"].set_label(result.word.english)
        values["answer"].set_label(result.answer)
        self.feedback.set_visible(True)

    @guarded
    def on_answer_submitted(self, _widget: Gtk.Widget) -> None:
        session = self.session
        if session is None or session.is_finished:
            return
        try:
            result = self.ctx.submit_answer(
                session, self.answer_entry.get_text(),
            )
        except StoreError:
            # The word is still the one on screen, and the text stays in
            # the field, so Enter after the dialog tries the save again.
            # Only the history row can fail once the last word is in.
            if session.summary is not None:
                self._show_results(session.summary)
            raise
        if result is None:
            self.answer_entry.grab_focus()
            return
        self.answer_entry.set_text("")
        self._show_feedback(result)
        if result.finished and session.summary is not None:
            self._show_results(session.summary)
            return
        self._show_current(session)
        self.answer_entry.grab_focus()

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
        title, description = labels.results_text(summary)
        self.results_page.set_title(title)
        self.results_page.set_description(description)
        values = self.result_values
        values["words"].set_label(
            str(summary.words) if summary.completed
            else f"{summary.words} of {summary.total}"
        )
        values["first_try"].set_label(str(summary.first_try))
        values["answers"].set_label(str(summary.answers))
        values["mistakes"].set_label(str(summary.mistakes))
        values["percent"].set_label(percent_text(summary.percent))
        self.title_widget.set_subtitle("")
        self._show_page("results")
        # The stack hands the focus on to the new page. Drop it, so a fast
        # second Enter after the last answer can't press anything here.
        self.set_focus(None)

    def _show_start(self) -> None:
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
        dialog = ProgressDialog(self)
        dialog.connect("closed", self.on_dialog_closed)
        dialog.present(self)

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
            title="Progress", content_width=880, content_height=720,
            width_request=360, height_request=294,
        )
        self.main_window = window
        self._style_handler = 0
        self.chart_box: Gtk.Box | None = None
        ctx = window.ctx
        overview = ctx.overview()
        history = ctx.history()

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_top=12, margin_bottom=18, margin_start=18, margin_end=18,
        )
        stats, values = _stat_row(labels.PROGRESS_STATS)
        # Five tiles that don't fit on one line go three and two rather
        # than four and one. The width is what five tiles need, in sp so
        # it follows the text size as the tiles do.
        narrow = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 430sp"),
        )
        three = GObject.Value(GObject.TYPE_UINT, 3)
        narrow.add_setter(stats, "max-children-per-line", three)
        self.add_breakpoint(narrow)
        values["studied"].set_label(str(overview.studied))
        values["mastered"].set_label(str(overview.mastered))
        values["due"].set_label(str(overview.due))
        values["difficult"].set_label(str(overview.difficult))
        values["accuracy"].set_label(percent_text(overview.accuracy))
        content.append(stats)

        if history:
            self.chart_box = Gtk.Box(vexpand=True)
            content.append(self.chart_box)
            content.append(self._build_table(history))
            self.show_chart()
        else:
            content.append(Adw.StatusPage(
                title=labels.NO_SESSIONS,
                description=labels.NO_SESSIONS_HINT,
                vexpand=True,
            ))

        view = Adw.ToolbarView(content=content)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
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
        for title, (text, numeric) in zip(
            labels.HISTORY_COLUMNS, HISTORY_CELLS, strict=True,
        ):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.on_cell_setup, numeric)
            factory.connect("bind", self.on_cell_bind, text)
            self.table.append_column(
                Gtk.ColumnViewColumn(title=title, factory=factory, expand=True)
            )
        return Gtk.ScrolledWindow(
            child=self.table, vexpand=True, min_content_height=140,
            css_classes=["card"],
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
        text: Callable[[SessionRecord], str],
    ) -> None:
        item.get_child().set_label(text(item.get_item().record))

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
            dark=Adw.StyleManager.get_default().get_dark(),
            background=_surface_hex(),
            font=_font_family(self.get_settings()),
        )
        # The background colour still rings the markers, but the figure
        # itself is see-through so it sits on whatever the dialog paints.
        figure.patch.set_alpha(0)
        for axes in figure.axes:
            axes.patch.set_alpha(0)
        canvas = FigureCanvasGTK4Agg(figure)
        # matplotlib paints its canvas white through this style class.
        canvas.remove_css_class("matplotlib-canvas")
        # A focused canvas swallows every key, Escape included.
        canvas.set_focusable(False)
        canvas.set_size_request(-1, 220)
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

    @guarded
    def on_unmap(self, _widget: Gtk.Widget) -> None:
        if self._style_handler:
            Adw.StyleManager.get_default().disconnect(self._style_handler)
            self._style_handler = 0

    @guarded
    def on_dark_changed(self, _manager: Adw.StyleManager, _pspec: Any) -> None:
        self.show_chart()


def open_window(app: Adw.Application, ctx: AppContext) -> SeitoWindow:
    """Show the main window, creating it the first time."""
    window = app.get_active_window()
    if isinstance(window, SeitoWindow):
        window.present()
        return window
    app.set_accels_for_action("window.close", ["<Control>w", "<Control>q"])
    window = SeitoWindow(app, ctx)
    window.present()
    window.refresh_start()
    return window


def run(ctx: AppContext) -> int:
    """Run the app until its window is closed and return the exit code.

    SIGTERM, as sent at logout or by kill, quits the main loop like closing
    the window, so the running session is still saved. Ctrl+C is handled by
    PyGObject, which quits and then raises KeyboardInterrupt.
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

    def on_sigterm() -> bool:
        signals.append(signal.SIGTERM)
        app.quit()
        return GLib.SOURCE_CONTINUE

    app.connect("activate", on_activate)
    watch = _unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, on_sigterm)
    try:
        status = app.run(ctx.argv)
    finally:
        GLib.source_remove(watch)
    if failed:
        return 1
    return 128 + signals[0] if signals else status

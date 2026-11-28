"""PySide6 interface, used on Windows and wherever GTK 4 is missing.

The start, study and results screens share one window through a
QStackedWidget. Every color is worked out from the system palette, so the
window and the progress chart follow light and dark mode.
"""

from __future__ import annotations

import logging
import math
import re
import signal
import sys
import traceback
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from functools import cache
from types import FrameType, TracebackType
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QObject,
    QPointF,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontDatabase,
    QGuiApplication,
    QIcon,
    QInputMethodEvent,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
    QValidator,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyleOption,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from seito import labels
from seito.session import (
    MAX_LENGTH,
    MIN_LENGTH,
    AnswerResult,
    Countdown,
    Overview,
    Session,
    SessionError,
    SessionSummary,
    Settings,
    Show,
    Status,
    WordRow,
    word_row_matches,
)
from seito.store import Mode, SessionRecord, StoreError
from seito.words import CATEGORY_NAMES

if TYPE_CHECKING:
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg

    from seito.app import AppContext

log = logging.getLogger(__name__)

CONTENT_WIDTH = 640
ICON_COLOR = "#e94560"
# Status colors per theme, picked to keep 4.5:1 contrast on the window
# and card colors of common light and dark palettes.
GOOD = {False: "#1a6e2e", True: "#7ad66d"}
BAD = {False: "#b42318", True: "#ffabb3"}
WARN = {False: "#8a5300", True: "#f5c451"}
MIN_CONTRAST = 4.5
# Without a Japanese font named first, the system fallback often picks a
# Chinese or Korean font for kanji, which draws many of them differently.
JAPANESE_FONTS = (
    "Noto Sans CJK JP",
    "Noto Sans JP",
    "Source Han Sans JP",
    "Yu Gothic UI",
    "Meiryo UI",
    "Meiryo",
    "IPAexGothic",
    "IPAGothic",
)
ZERO_WIDTH_SPACE = "\u200b"

ExceptHook = Callable[
    [type[BaseException], BaseException, TracebackType | None], object
]


# ----------------------------------------------------------------------
# Colors
# ----------------------------------------------------------------------


def _mix(first: QColor, second: QColor, amount: float) -> QColor:
    """Blend `amount` of `second` into `first`."""
    return QColor.fromRgbF(
        first.redF() + (second.redF() - first.redF()) * amount,
        first.greenF() + (second.greenF() - first.greenF()) * amount,
        first.blueF() + (second.blueF() - first.blueF()) * amount,
    )


def _luminance(color: QColor) -> float:
    def linear(value: float) -> float:
        if value <= 0.04045:
            return value / 12.92
        return ((value + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * linear(color.redF())
        + 0.7152 * linear(color.greenF())
        + 0.0722 * linear(color.blueF())
    )


def contrast(first: QColor | str, second: QColor | str) -> float:
    """WCAG contrast ratio between two colors, from 1 to 21."""
    high, low = sorted(
        (_luminance(QColor(first)), _luminance(QColor(second))),
        reverse=True,
    )
    return (high + 0.05) / (low + 0.05)


def _readable_behind(text: QColor, background: QColor) -> QColor:
    """Darken or lighten `background` until `text` reads well on it."""
    color = QColor(background)
    light_text = text.lightness() > 127
    for _ in range(20):
        if contrast(text, color) >= MIN_CONTRAST:
            break
        color = color.darker(108) if light_text else color.lighter(108)
    return color


@dataclass(frozen=True)
class Theme:
    """Stylesheet colors worked out from the system palette."""

    dark: bool
    window: str
    text: str
    muted: str
    base: str
    card: str
    border: str
    accent: str
    accent_hover: str
    on_accent: str
    good: str
    bad: str
    warn: str
    good_soft: str
    bad_soft: str
    warn_soft: str

    @classmethod
    def from_palette(cls, palette: QPalette) -> Theme:
        role = QPalette.ColorRole
        window = palette.color(role.Window)
        text = palette.color(role.WindowText)
        base = palette.color(role.Base)
        dark = window.lightness() < 128
        # Cards sit a little lighter than the window in both schemes, as in
        # libadwaita, whatever the palette says about its base color.
        card = _mix(window, QColor("white"), 0.06 if dark else 0.7)
        on_accent = palette.color(role.HighlightedText)
        accent = _readable_behind(on_accent, palette.color(role.Highlight))
        good = QColor(GOOD[dark])
        bad = QColor(BAD[dark])
        warn = QColor(WARN[dark])
        return cls(
            dark=dark,
            window=window.name(),
            text=text.name(),
            muted=_mix(text, window, 0.35).name(),
            base=base.name(),
            card=card.name(),
            border=_mix(window, text, 0.2).name(),
            accent=accent.name(),
            accent_hover=(
                accent.darker(112) if on_accent.lightness() > 127
                else accent.lighter(112)
            ).name(),
            on_accent=on_accent.name(),
            good=good.name(),
            bad=bad.name(),
            warn=warn.name(),
            good_soft=_mix(card, good, 0.12).name(),
            bad_soft=_mix(card, bad, 0.12).name(),
            warn_soft=_mix(card, warn, 0.12).name(),
        )

    @classmethod
    def current(cls) -> Theme:
        return cls.from_palette(QGuiApplication.palette())


def stylesheet(theme: Theme) -> str:
    """The window's stylesheet. Widgets opt in through a "role" property."""
    t = theme
    return f"""
QLabel[role="title"] {{ font-size: 20pt; font-weight: 600; }}
QLabel#qt_msgbox_label {{ font-size: 12pt; font-weight: 600; }}
QLabel#qt_msgbox_informativelabel {{ min-width: 280px; }}
QLabel[role="heading"] {{ font-size: 11pt; font-weight: 600; }}
QLabel[role="muted"] {{ color: {t.muted}; }}
QLabel[role="prompt"] {{ font-size: 26pt; font-weight: 700; }}
QLabel[role="stat-value"] {{ font-size: 18pt; font-weight: 700; }}
QLabel[role="stat-name"] {{ color: {t.muted}; }}
QLabel[role="verdict"] {{
    font-size: 13pt;
    font-weight: 700;
    color: {t.muted};
}}
QLabel[role="verdict"][state="correct"] {{ color: {t.good}; }}
QLabel[role="verdict"][state="again"] {{ color: {t.good}; }}
QLabel[role="verdict"][state="wrong"] {{ color: {t.bad}; }}
QLabel[role="verdict"][state="late"] {{ color: {t.warn}; }}
QLabel[role="expected"] {{ font-size: 16pt; }}
QLabel[role="expected"][state="wrong"],
QLabel[role="expected"][state="late"] {{
    font-size: 22pt;
    font-weight: 700;
}}
QFrame[role="card"] {{
    background-color: {t.card};
    border: 1px solid {t.border};
    border-radius: 12px;
}}
QFrame[role="card"][state="correct"], QFrame[role="card"][state="again"] {{
    background-color: {t.good_soft};
    border-color: {t.good};
}}
QFrame[role="card"][state="wrong"] {{
    background-color: {t.bad_soft};
    border-color: {t.bad};
}}
QFrame[role="card"][state="late"] {{
    background-color: {t.warn_soft};
    border-color: {t.warn};
}}
QPushButton {{
    background-color: {t.card};
    color: {t.text};
    border: 2px solid {t.border};
    border-radius: 8px;
    padding: 6px 18px;
}}
QPushButton:hover, QPushButton:focus {{ border-color: {t.accent}; }}
QPushButton:pressed {{ background-color: {t.border}; }}
QPushButton:disabled {{ color: {t.muted}; }}
QPushButton[role="primary"] {{
    background-color: {t.accent};
    color: {t.on_accent};
    border-color: {t.accent};
    font-weight: 600;
}}
QPushButton[role="primary"]:hover {{
    background-color: {t.accent_hover};
    border-color: {t.accent_hover};
}}
QPushButton[role="primary"]:focus {{ border-color: {t.text}; }}
QLineEdit {{
    background-color: {t.base};
    color: {t.text};
    border: 2px solid {t.border};
    border-radius: 8px;
    padding: 4px 8px;
    selection-background-color: {t.accent};
    selection-color: {t.on_accent};
}}
QLineEdit:focus {{ border-color: {t.accent}; }}
QLineEdit:disabled {{ color: {t.muted}; background-color: {t.window}; }}
QLineEdit#answer {{ font-size: 22pt; padding: 8px 12px; border-radius: 12px; }}
QProgressBar {{
    background-color: {t.border};
    border: none;
    border-radius: 3px;
    max-height: 6px;
}}
QProgressBar::chunk {{ background-color: {t.accent}; border-radius: 3px; }}
QProgressBar#timer[state="low"]::chunk {{ background-color: {t.bad}; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollArea {{ border: none; }}
"""


class IndicatorStyle(QProxyStyle):
    """Draws check boxes and radio buttons in the theme's colors.

    Fusion, which Qt uses on Linux, draws them dark on dark, so they all
    but vanish in dark mode. For the same reason dialog buttons get no
    icons. The rest is left to the wrapped style.
    """

    def styleHint(
        self,
        hint: QStyle.StyleHint,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
        data: object = None,
    ) -> int:
        if hint == QStyle.StyleHint.SH_DialogButtonBox_ButtonsHaveIcons:
            return 0
        return super().styleHint(hint, option, widget, data)

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        primitive = QStyle.PrimitiveElement
        radio = element == primitive.PE_IndicatorRadioButton
        if not radio and element != primitive.PE_IndicatorCheckBox:
            super().drawPrimitive(element, option, painter, widget)
            return
        theme = Theme.current()
        flag = QStyle.StateFlag
        checked = bool(option.state & flag.State_On)
        side = min(option.rect.width(), option.rect.height()) - 1.5
        box = QRectF(0, 0, side, side)
        box.moveCenter(QRectF(option.rect).center())
        mark = QColor(theme.on_accent)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not option.state & flag.State_Enabled:
            painter.setOpacity(0.45)
        outline = theme.accent if checked else theme.muted
        painter.setPen(QPen(QColor(outline), 1.5))
        painter.setBrush(QColor(theme.accent if checked else theme.base))
        if radio:
            painter.drawEllipse(box)
            if checked:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(mark)
                painter.drawEllipse(box.center(), side * 0.2, side * 0.2)
        else:
            painter.drawRoundedRect(box, side * 0.22, side * 0.22)
            if checked:
                pen = QPen(mark, max(1.5, side * 0.13))
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                painter.setPen(pen)
                painter.drawPolyline([
                    QPointF(box.left() + side * x, box.top() + side * y)
                    for x, y in ((0.26, 0.52), (0.43, 0.69), (0.75, 0.34))
                ])
        painter.restore()


# ----------------------------------------------------------------------
# Small building blocks
# ----------------------------------------------------------------------


@cache
def app_icon() -> QIcon:
    """The window icon: 生 on a rounded square, drawn at common sizes."""
    has_japanese = bool(
        QFontDatabase.families(QFontDatabase.WritingSystem.Japanese)
    )
    glyph = "生" if has_japanese else "S"
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ICON_COLOR))
        radius = size * 0.22
        painter.drawRoundedRect(QRectF(0, 0, size, size), radius, radius)
        font = QFont()
        font.setPixelSize(max(1, round(size * 0.62)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("white"))
        painter.drawText(
            QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, glyph,
        )
        painter.end()
        icon.addPixmap(pixmap)
    return icon


def restyle(widget: QWidget, name: str, value: str) -> None:
    """Set a property the stylesheet matches on and repaint to suit."""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def make_label(
    text: str = "",
    role: str | None = None,
    *,
    wrap: bool = False,
    center: bool = False,
) -> QLabel:
    label = QLabel(text)
    if role:
        label.setProperty("role", role)
    label.setWordWrap(wrap)
    if center:
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return label


def make_button(text: str, *, primary: bool = False) -> QPushButton:
    button = QPushButton(text)
    # Outside a dialog Qt presses a focused button on Space only. GTK
    # presses it on Enter too.
    button.setAutoDefault(True)
    if primary:
        button.setProperty("role", "primary")
    return button


def make_choice_box(
    items: Iterable[str], name: str, kind: type[QComboBox] = QComboBox,
) -> QComboBox:
    """A drop-down list of `items`, the first one picked."""
    box = kind()
    box.addItems(list(items))
    box.setAccessibleName(name)
    return box


def make_card(layout: QLayout) -> QFrame:
    card = QFrame()
    card.setProperty("role", "card")
    layout.setContentsMargins(16, 14, 16, 14)
    card.setLayout(layout)
    return card


def add_shortcut(
    widget: QWidget,
    keys: str,
    slot: Callable[[], object],
    context: Qt.ShortcutContext = Qt.ShortcutContext.WindowShortcut,
) -> QShortcut:
    shortcut = QShortcut(QKeySequence(keys), widget)
    shortcut.setContext(context)
    shortcut.activated.connect(slot)
    return shortcut


def clamp(
    content: QWidget | QLayout, maximum: int = CONTENT_WIDTH,
) -> QHBoxLayout:
    """Center `content` and cap its width, as Adw.Clamp does in GTK."""
    if isinstance(content, QLayout):
        holder = QWidget()
        holder.setLayout(content)
        content = holder
    content.setMaximumWidth(maximum)
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    # The large stretch lets the content take every pixel up to `maximum`
    # before the side spacers get any.
    row.addStretch(1)
    row.addWidget(content, 1000)
    row.addStretch(1)
    return row


def scroll_area(content: QLayout) -> QScrollArea:
    """A frameless area that scrolls `content` up and down only."""
    holder = QWidget()
    holder.setLayout(content)
    scroll = QScrollArea()
    # The area itself would be an invisible stop between the controls.
    scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    scroll.setWidget(holder)
    return scroll


def fit_to_screen(widget: QWidget, preferred: QSize) -> None:
    """Resize to `preferred`, shrunk to fit the screen the widget is on."""
    screen = widget.screen() or QGuiApplication.primaryScreen()
    if screen is None:
        widget.resize(preferred)
        return
    available = screen.availableGeometry()
    widget.resize(
        min(preferred.width(), int(available.width() * 0.92)),
        min(preferred.height(), int(available.height() * 0.9)),
    )


def is_palette_change(event: QEvent) -> bool:
    # A new application palette reaches changeEvent() as a PaletteChange;
    # ApplicationPaletteChange only shows up in event().
    return event.type() in (
        QEvent.Type.PaletteChange, QEvent.Type.ApplicationPaletteChange,
    )


def breakable(text: str) -> str:
    """Let a label wrap a long run of Latin letters, such as romaji.

    QLabel only wraps at spaces and between kana or kanji, so an answer
    typed without the input method would otherwise run off the card.
    """
    return re.sub(r"(?<=[!-~])(?=[!-~])", ZERO_WIDTH_SPACE, text)


class StatTile(QFrame):
    """A big number over a small name, as on the GTK start screen."""

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "card")
        self.value_label = make_label("-", "stat-value", center=True)
        self.name_label = make_label(name, "stat-name", center=True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(2)
        layout.addWidget(self.value_label)
        layout.addWidget(self.name_label)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


class StatGrid(QWidget):
    """Stat tiles side by side, wrapping onto more rows when narrow.

    Qt has no flow layout, so the grid is laid out again on each resize,
    like the FlowBox the GTK version uses.
    """

    SPACING = 10

    def __init__(
        self, names: dict[str, str], parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.tiles = {key: StatTile(name) for key, name in names.items()}
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(self.SPACING)
        # The widget sets its own minimum below, so the grid may be given
        # less room than a single row needs and wrap.
        self._grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._columns = 0
        self._arrange(len(self.tiles))

    def _tile_width(self) -> int:
        tiles = self.tiles.values()
        return max(tile.minimumSizeHint().width() for tile in tiles)

    def _fitting_columns(self, width: int) -> int:
        """As few rows as fit, filled evenly: four tiles go 2 by 2."""
        count = len(self.tiles)
        tile = self._tile_width()
        fits = (width + self.SPACING) // (tile + self.SPACING)
        fits = max(min(2, count), min(count, fits))
        rows = math.ceil(count / fits)
        return math.ceil(count / rows)

    def _arrange(self, columns: int) -> None:
        if columns == self._columns:
            return
        self._columns = columns
        for tile in self.tiles.values():
            self._grid.removeWidget(tile)
        for index, tile in enumerate(self.tiles.values()):
            self._grid.addWidget(tile, index // columns, index % columns)
        for column in range(len(self.tiles)):
            self._grid.setColumnStretch(column, int(column < columns))
        self.updateGeometry()

    def minimumSizeHint(self) -> QSize:
        columns = min(2, len(self.tiles))
        width = columns * self._tile_width() + (columns - 1) * self.SPACING
        return QSize(width, self._grid.minimumSize().height())

    def sizeHint(self) -> QSize:
        return QSize(
            self._grid.sizeHint().width(), self._grid.minimumSize().height(),
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._arrange(self._fitting_columns(event.size().width()))


class QuietSpinBox(QSpinBox):
    """A spin box that the mouse wheel only changes once it has the focus.

    Scrolling the start page would otherwise change the session length
    whenever the pointer passed over it, and the page would not scroll.
    Full-width digits, as typed with a Japanese input method left on,
    count as digits.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def validate(
        self, text: str, pos: int,
    ) -> tuple[QValidator.State, str, int]:
        return super().validate(unicodedata.normalize("NFKC", text), pos)

    def valueFromText(self, text: str) -> int:
        return super().valueFromText(unicodedata.normalize("NFKC", text))

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            # Ignored, the event goes on to the scroll area around it.
            event.ignore()


class QuietComboBox(QComboBox):
    """A drop-down that the mouse wheel only changes once it has the focus.

    For the same reason as QuietSpinBox.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()


# ----------------------------------------------------------------------
# Start screen
# ----------------------------------------------------------------------


class StartPage(QWidget):
    """Mode, groups, length and range, with the overview on top."""

    start_requested = Signal()
    progress_requested = Signal()
    words_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._overview: Overview | None = None
        settings = ctx.settings

        self.stat_grid = StatGrid(labels.START_STATS)
        self.stats = self.stat_grid.tiles

        self.mode_buttons = {
            mode: QRadioButton(name)
            for mode, name in labels.MODE_CHOICES.items()
        }
        self._mode_group = QButtonGroup(self)
        for button in self.mode_buttons.values():
            self._mode_group.addButton(button)
            button.toggled.connect(self._update_mode)
        self.mode_hint = make_label("", "muted", wrap=True)

        self.length_spin = QuietSpinBox()
        self.length_spin.setRange(MIN_LENGTH, MAX_LENGTH)
        self.length_spin.setValue(settings.length)
        self.length_spin.setAccessibleName(labels.LENGTH)
        self.length_label = QLabel(labels.LENGTH)
        self.length_label.setBuddy(self.length_spin)
        self.length_row = QWidget()
        length_layout = QHBoxLayout(self.length_row)
        length_layout.setContentsMargins(0, 0, 0, 0)
        length_layout.setSpacing(10)
        length_layout.addWidget(self.length_label)
        length_layout.addStretch(1)
        length_layout.addWidget(self.length_spin)

        self.from_edit = self._range_edit(str(settings.range_start), "From")
        self.to_edit = self._range_edit(str(settings.range_end), "To")
        self.from_label = QLabel(labels.RANGE_FROM)
        self.from_label.setBuddy(self.from_edit)
        self.to_label = QLabel(labels.RANGE_TO)
        self.to_label.setBuddy(self.to_edit)
        self.range_row = QWidget()
        range_layout = QHBoxLayout(self.range_row)
        range_layout.setContentsMargins(0, 0, 0, 0)
        range_layout.setSpacing(10)
        range_layout.addWidget(QLabel(labels.RANGE_TITLE))
        range_layout.addStretch(1)
        for widget in (
            self.from_label, self.from_edit, self.to_label, self.to_edit,
        ):
            range_layout.addWidget(widget)
        words = ctx.words
        self.range_hint = make_label(
            labels.range_hint(words), "muted", wrap=True,
        )

        self._timer_levels = tuple(labels.TIMER_LEVELS)
        self.timer_check = QCheckBox(labels.TIMER_TITLE)
        self.timer_check.setToolTip(labels.TIMER_HINT)
        self.timer_box = make_choice_box(
            labels.TIMER_LEVELS.values(), labels.TIMER_LEVEL_TITLE,
            QuietComboBox,
        )
        self.timer_box.setToolTip(labels.TIMER_LEVEL_TITLE)
        self.timer_box.setCurrentIndex(
            self._timer_levels.index(settings.timer_level),
        )
        self.timer_check.toggled.connect(self.timer_box.setEnabled)
        self.timer_check.setChecked(settings.timer)
        self.timer_box.setEnabled(settings.timer)
        self.timer_row = QWidget()
        timer_layout = QHBoxLayout(self.timer_row)
        timer_layout.setContentsMargins(0, 0, 0, 0)
        timer_layout.setSpacing(10)
        timer_layout.addWidget(self.timer_check)
        timer_layout.addStretch(1)
        timer_layout.addWidget(self.timer_box)

        session_layout = QVBoxLayout()
        session_layout.setSpacing(6)
        session_layout.addWidget(make_label("Session", "heading"))
        for button in self.mode_buttons.values():
            session_layout.addWidget(button)
        session_layout.addSpacing(6)
        session_layout.addWidget(self.length_row)
        session_layout.addWidget(self.range_row)
        session_layout.addWidget(self.range_hint)
        session_layout.addWidget(self.timer_row)
        # Below the controls, where GTK puts it too.
        session_layout.addSpacing(6)
        session_layout.addWidget(self.mode_hint)

        self.category_boxes: dict[int, QCheckBox] = {}
        self.category_counts: dict[int, QLabel] = {}
        categories_layout = QVBoxLayout()
        categories_layout.setSpacing(4)
        categories_layout.addWidget(
            make_label(labels.NEW_WORDS_FROM, "heading"),
        )
        for number in words.categories:
            box = QCheckBox(CATEGORY_NAMES.get(number, f"Group {number}"))
            box.setChecked(number in settings.categories)
            count = make_label("", "muted")
            line = QHBoxLayout()
            line.addWidget(box, 1)
            line.addWidget(count)
            self.category_boxes[number] = box
            self.category_counts[number] = count
            categories_layout.addLayout(line)
        self.categories_card = make_card(categories_layout)

        column = QVBoxLayout()
        column.setContentsMargins(0, 18, 0, 12)
        column.setSpacing(12)
        column.addWidget(self.stat_grid)
        column.addWidget(make_card(session_layout))
        column.addWidget(self.categories_card)
        column.addStretch(1)

        row = clamp(column)
        row.setContentsMargins(16, 0, 16, 0)
        self.scroller = scroller = scroll_area(row)

        self.words_button = make_button(labels.WORDS_TITLE)
        self.words_button.setToolTip(labels.WORDS_TOOLTIP)
        self.progress_button = make_button("Progress")
        self.start_button = make_button("Start", primary=True)
        self.words_button.clicked.connect(self.words_requested)
        self.progress_button.clicked.connect(self.progress_requested)
        self.start_button.clicked.connect(self.start_requested)
        actions = QHBoxLayout()
        # The bar lines up with the cards above it.
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self.words_button)
        actions.addWidget(self.progress_button)
        actions.addStretch(1)
        actions.addWidget(self.start_button)
        bar = clamp(actions)
        bar.setContentsMargins(16, 10, 16, 16)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(scroller, 1)
        layout.addLayout(bar)

        self.mode_buttons[settings.mode].setChecked(True)
        self._update_mode()

    def _range_edit(self, text: str, name: str) -> QLineEdit:
        edit = QLineEdit(text)
        edit.setAccessibleName(name)
        edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        edit.setMaxLength(8)
        digit = edit.fontMetrics().horizontalAdvance("0")
        edit.setMaximumWidth(digit * 8 + 30)
        edit.returnPressed.connect(self.start_requested)
        return edit

    @property
    def mode(self) -> Mode:
        for mode, button in self.mode_buttons.items():
            if button.isChecked():
                return mode
        return Mode.SRS

    def _update_mode(self) -> None:
        """Show the controls the chosen mode uses and hide the rest."""
        mode = self.mode
        self.mode_hint.setText(labels.mode_hint(
            mode, self._overview, self._ctx.settings.new_per_day,
        ))
        self.length_row.setVisible(mode is not Mode.RANGE)
        for widget in (self.range_row, self.range_hint):
            widget.setVisible(mode is Mode.RANGE)
        self.categories_card.setVisible(mode is Mode.SRS)

    def refresh(self) -> None:
        """Reload the numbers. The form keeps whatever the learner chose.

        Raises StoreError if they can't be read; the tiles then show "-"
        rather than zeros, which would look like lost progress.
        """
        try:
            overview = self._ctx.overview()
        except Exception:
            self._overview = None
            for tile in self.stats.values():
                tile.set_value("-")
            for count in self.category_counts.values():
                count.setText("-")
            self._update_mode()
            raise
        self._overview = overview
        values = labels.overview_values(overview)
        for key, tile in self.stats.items():
            tile.set_value(values[key])
        for info in overview.categories:
            if info.number in self.category_boxes:
                self.category_boxes[info.number].setText(info.label)
                self.category_counts[info.number].setText(
                    labels.new_count(info),
                )
        self._update_mode()

    def settings(self, *, strict: bool = True) -> Settings:
        """The form as Settings.

        Raises InvalidRange for a bad range, or with `strict` off keeps the
        saved range.
        """
        return self._ctx.form_settings(
            self.mode,
            self.length_spin.value(),
            (
                number for number, box in self.category_boxes.items()
                if box.isChecked()
            ),
            self.from_edit.text(),
            self.to_edit.text(),
            strict=strict,
            timer=self.timer_check.isChecked(),
            timer_level=self._timer_levels[self.timer_box.currentIndex()],
        )


# ----------------------------------------------------------------------
# Study screen
# ----------------------------------------------------------------------


class StudyPage(QWidget):
    """Asks one word at a time and shows how the previous answer went."""

    answered = Signal()
    finished = Signal(object)
    stopped_empty = Signal()
    failed = Signal(object)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self.session: Session | None = None
        self.countdown: Countdown | None = None
        self._paused = False

        # GTK shows the session in the header bar; Qt has none.
        self.mode_label = make_label("", "heading")
        self.count_label = make_label("", "muted")
        self.mistakes_label = make_label("", "muted")
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        counts = QHBoxLayout()
        counts.addWidget(self.count_label, 1)
        counts.addWidget(self.mistakes_label)

        self.prompt_label = make_label("", "prompt", wrap=True, center=True)
        self.timer_bar = QProgressBar()
        self.timer_bar.setObjectName("timer")
        self.timer_bar.setAccessibleName(labels.TIMER_TITLE)
        self.timer_bar.setRange(0, 1000)
        self.timer_bar.setTextVisible(False)
        self.timer_bar.hide()
        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(50)
        self._tick_timer.timeout.connect(self.tick)
        self.finished.connect(self.stop_timer)
        self.stopped_empty.connect(self.stop_timer)
        # A centered QLineEdit hides its placeholder while focused, so the
        # hint lives in its own label.
        self.hint_label = make_label(
            labels.PROMPT_HINT, "muted", wrap=True, center=True,
        )
        self.answer_edit = QLineEdit()
        self.answer_edit.setObjectName("answer")
        self.answer_edit.setAccessibleName("Answer")
        self.answer_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.answer_edit.setMaxLength(labels.MAX_ANSWER_LENGTH)
        self.answer_edit.returnPressed.connect(self.submit)

        self.stop_button = make_button("Stop")
        self.submit_button = make_button("Submit", primary=True)
        self.stop_button.clicked.connect(self.stop)
        self.submit_button.clicked.connect(self.submit)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.submit_button)
        buttons.addStretch(1)

        self.verdict_label = make_label("", "verdict", wrap=True)
        self.previous_label = make_label("", wrap=True)
        self.expected_label = make_label("", "expected", wrap=True)
        self.expected_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.also_label = make_label("", wrap=True)
        self.answer_label = make_label("", wrap=True)
        self.feedback_values = {
            "prompt": self.previous_label,
            "expected": self.expected_label,
            "also": self.also_label,
            "answer": self.answer_label,
        }
        details = QGridLayout()
        details.setHorizontalSpacing(14)
        details.setVerticalSpacing(6)
        self.feedback_captions: dict[str, QLabel] = {}
        for index, (key, caption) in enumerate(labels.FEEDBACK_ROWS):
            name = make_label(caption, "muted")
            details.addWidget(name, index, 0, Qt.AlignmentFlag.AlignVCenter)
            details.addWidget(self.feedback_values[key], index, 1)
            self.feedback_captions[key] = name
        details.setColumnStretch(1, 1)
        feedback_layout = QVBoxLayout()
        feedback_layout.setSpacing(10)
        feedback_layout.addWidget(self.verdict_label)
        feedback_layout.addLayout(details)
        self.feedback_card = make_card(feedback_layout)

        # Everything hangs from the top with fixed gaps, so the answer
        # field stays put however tall the feedback below it gets.
        column = QVBoxLayout()
        column.setContentsMargins(0, 20, 0, 20)
        column.setSpacing(12)
        column.addWidget(self.mode_label)
        column.addLayout(counts)
        column.addWidget(self.progress_bar)
        column.addSpacing(24)
        column.addWidget(self.prompt_label)
        column.addWidget(self.timer_bar)
        column.addWidget(self.hint_label)
        column.addSpacing(6)
        column.addWidget(self.answer_edit)
        column.addLayout(buttons)
        column.addSpacing(12)
        column.addWidget(self.feedback_card)
        column.addStretch(1)

        row = clamp(column)
        row.setContentsMargins(16, 0, 16, 0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # Scrolls rather than squeezing the feedback in a short window.
        layout.addWidget(scroll_area(row))

    def begin(self, session: Session) -> None:
        self.session = session
        self.mode_label.setText(labels.session_title(session))
        self.progress_bar.setRange(0, session.total)
        self.answer_edit.clear()
        self._clear_feedback()
        self._show_current()
        self.countdown = self._ctx.countdown(session)
        self.timer_bar.setVisible(self.countdown is not None)
        if self.countdown is not None:
            if self._paused:
                self.countdown.pause()
            self.countdown.start()
        self._show_time()

    def set_paused(self, paused: bool) -> None:
        """Stop the clock on the word, or let it run on from where it was."""
        self._paused = paused
        if self.countdown is not None:
            if paused:
                self.countdown.pause()
            else:
                self.countdown.resume()
        self._show_time()

    def stop_timer(self) -> None:
        self.countdown = None
        self._tick_timer.stop()

    def _restart_timer(self) -> None:
        """Give the word now on screen the full time."""
        if self.countdown is not None:
            self.countdown.start()
        self._show_time()

    def _show_time(self) -> None:
        """Draw the time left, and tick only while it is running out."""
        countdown = self.countdown
        if countdown is None or not countdown.running:
            self._tick_timer.stop()
        elif not self._tick_timer.isActive():
            self._tick_timer.start()
        if countdown is not None:
            self.timer_bar.setValue(round(countdown.fraction() * 1000))
            state = "low" if countdown.warning() else "normal"
            restyle(self.timer_bar, "state", state)

    def tick(self) -> None:
        countdown = self.countdown
        if countdown is not None and countdown.running and countdown.expired():
            try:
                self._time_out()
            except Exception:
                # A full turn, or the word on screen would run out again
                # the moment the error message closes.
                countdown.start()
                raise
        self._show_time()

    def _time_out(self) -> None:
        """Count the word late, as the time for it ran out."""
        session, countdown = self.session, self.countdown
        if session is None or countdown is None:
            return
        # Whatever was typed goes, the input method's unfinished text too.
        # The empty event drops that text from the field when the input
        # method doesn't send one after the reset.
        QGuiApplication.inputMethod().reset()
        QApplication.sendEvent(self.answer_edit, QInputMethodEvent())
        self.answer_edit.clear()
        try:
            result = self._ctx.time_out(session)
        except StoreError as error:
            # Another full turn, so the save isn't tried again every tick.
            countdown.start()
            self.failed.emit(error)
            return
        if result is None:
            self.stop_timer()
            return
        self._show_feedback(result)
        self.answered.emit()
        self._show_current()
        self._restart_timer()

    def _set_state(self, state: str) -> None:
        """Color the feedback card: "idle" or a labels.answer_state()."""
        for widget in (
            self.feedback_card, self.verdict_label, self.expected_label,
        ):
            restyle(widget, "state", state)

    def _clear_feedback(self) -> None:
        self._set_state("idle")
        self.verdict_label.setText(labels.NO_ANSWERS_YET)
        self.previous_label.setText("-")
        self.expected_label.setText("-")
        self.answer_label.setText("-")
        self._show_row("expected", True)
        self._show_row("also", False)

    def _show_row(self, key: str, shown: bool) -> None:
        self.feedback_values[key].setVisible(shown)
        self.feedback_captions[key].setVisible(shown)

    def _show_current(self) -> None:
        session = self.session
        if session is None:
            return
        word = session.current
        self.prompt_label.setText(word.english if word else "")
        self.count_label.setText(f"{session.done} / {session.total}")
        self.mistakes_label.setText(
            labels.mistakes_text(session.mistakes, session.late),
        )
        self.progress_bar.setValue(session.done)
        self.answer_edit.setFocus()

    def submit(self) -> None:
        session = self.session
        if session is None or session.is_finished:
            return
        try:
            result = self._ctx.submit_answer(session, self.answer_edit.text())
        except StoreError as error:
            # The word on screen is still the one asked and the answer stays
            # in the field, so Enter after the message tries again. Only the
            # history row can fail once the last word is in.
            self._show_current()
            self.failed.emit(error)
            if session.summary is not None:
                self.finished.emit(session.summary)
            return
        self.answer_edit.clear()
        if result is not None:
            self._show_feedback(result)
            self.answered.emit()
            if not session.is_finished:
                self._restart_timer()
        self._show_current()
        if session.summary is not None:
            self.finished.emit(session.summary)

    def _show_feedback(self, result: AnswerResult) -> None:
        self._set_state(labels.answer_state(result))
        shown, others = labels.feedback_words(self._ctx.words, result)
        self.verdict_label.setText(labels.verdict(result))
        self.expected_label.setText(shown.display if shown else "")
        self._show_row("expected", shown is not None)
        self.also_label.setText(", ".join(others))
        self._show_row("also", bool(others))
        self.previous_label.setText(result.word.english)
        answer = labels.answer_text(result)
        # Only a typed answer needs help to wrap.
        self.answer_label.setText(answer if result.late else breakable(answer))

    def stop(self) -> None:
        session = self.session
        if session is None:
            return
        try:
            summary = session.stop()
        except StoreError as error:
            self.failed.emit(error)
            if session.summary is not None and session.summary.answers:
                self.finished.emit(session.summary)
            return
        if summary.answers:
            self.finished.emit(summary)
        else:
            self.stopped_empty.emit()


# ----------------------------------------------------------------------
# Results screen
# ----------------------------------------------------------------------


class ResultsPage(QWidget):
    continue_requested = Signal()
    progress_requested = Signal()
    words_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Takes the focus when shown, so the Enter that finished the session
        # can't press Continue a moment later.
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.title_label = make_label("", "title", center=True)
        self.subtitle_label = make_label("", "muted", wrap=True, center=True)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(10)
        self.names: dict[str, QLabel] = {}
        self.values: dict[str, QLabel] = {}
        for row, (key, name) in enumerate(labels.RESULT_ROWS):
            value = make_label("", "stat-value")
            value.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.names[key] = QLabel(name)
            grid.addWidget(self.names[key], row, 0)
            grid.addWidget(value, row, 1)
            self.values[key] = value
        grid.setColumnStretch(0, 1)

        self.words_button = make_button(labels.WORDS_TITLE)
        self.words_button.setToolTip(labels.WORDS_TOOLTIP)
        self.progress_button = make_button("Progress")
        self.continue_button = make_button("Continue", primary=True)
        self.words_button.clicked.connect(self.words_requested)
        self.progress_button.clicked.connect(self.progress_requested)
        self.continue_button.clicked.connect(self.continue_requested)
        buttons = QHBoxLayout()
        buttons.addWidget(self.words_button)
        buttons.addWidget(self.progress_button)
        buttons.addStretch(1)
        buttons.addWidget(self.continue_button)

        column = QVBoxLayout()
        column.setContentsMargins(0, 24, 0, 24)
        column.setSpacing(14)
        column.addStretch(1)
        column.addWidget(self.title_label)
        column.addWidget(self.subtitle_label)
        column.addWidget(make_card(grid))
        column.addLayout(buttons)
        column.addStretch(2)

        layout = clamp(column, 460)
        layout.setContentsMargins(16, 0, 16, 0)
        self.setLayout(layout)

    def show_summary(self, summary: SessionSummary) -> None:
        title, text = labels.results_text(summary)
        self.title_label.setText(title)
        self.subtitle_label.setText(text)
        values = labels.result_values(summary)
        for key, label in self.values.items():
            shown = key in values
            self.names[key].setVisible(shown)
            label.setVisible(shown)
            label.setText(values.get(key, ""))


# ----------------------------------------------------------------------
# Progress dialog
# ----------------------------------------------------------------------


class ProgressDialog(QDialog):
    """Overview numbers, the success chart and the session history.

    It is not modal, so a session can finish while it is open; reload()
    then reads everything again.
    """

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self.canvas: FigureCanvasQTAgg | None = None
        self.table: QTableWidget | None = None
        self.empty_label: QLabel | None = None
        self.setWindowTitle("Progress")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        add_shortcut(self, "Ctrl+W", self.reject)
        self.close_button = self.buttons.button(
            QDialogButtonBox.StandardButton.Close
        )

        self._body = QWidget()
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(20, 20, 20, 16)
        self._layout.setSpacing(12)
        self._layout.addWidget(self._body, 1)
        self._layout.addWidget(self.buttons)
        self.reload()
        self.close_button.setFocus()
        fit_to_screen(self, self._preferred_size())

    def _preferred_size(self) -> QSize:
        return QSize(900, 720) if self.table is not None else QSize(640, 420)

    def reload(self) -> None:
        """Read the numbers and the history again and show them."""
        overview = self._ctx.overview()
        records = list(reversed(self._ctx.history()))
        had_table = self.table is not None

        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.stats = StatGrid(labels.PROGRESS_STATS)
        self._show_counts(overview)
        layout.addWidget(self.stats)
        if records:
            self.canvas = self._make_canvas()
            self.table = self._make_table(records)
            self.empty_label = None
            layout.addWidget(self.canvas, 3)
            layout.addWidget(self.table, 2)
        else:
            # The same empty state as the GTK version: no chart, no table.
            self.canvas = self.table = None
            self.empty_label = make_label(
                labels.NO_SESSIONS, "title", center=True,
            )
            hint = make_label(
                labels.NO_SESSIONS_HINT, "muted", wrap=True, center=True,
            )
            layout.addStretch(1)
            layout.addWidget(self.empty_label)
            layout.addWidget(hint)
            layout.addStretch(1)

        old, self._body = self._body, body
        self._layout.replaceWidget(old, body)
        old.deleteLater()
        if self.table is not None and not had_table and self.isVisible():
            fit_to_screen(self, self._preferred_size())

    def update_counts(self) -> None:
        """Read the numbers again and leave the chart and history as they are.

        Those only change when a session ends, the numbers with each answer.
        """
        self._show_counts(self._ctx.overview())

    def _show_counts(self, overview: Overview) -> None:
        values = labels.overview_values(overview)
        for key, tile in self.stats.tiles.items():
            tile.set_value(values[key])

    def _make_canvas(self) -> FigureCanvasQTAgg:
        # matplotlib uses whichever Qt binding is already imported, else the
        # first it finds, which may be PyQt. Importing it here, after
        # PySide6, keeps the canvas on the same binding as the window.
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg

        # A fresh Figure each time, never pyplot, so nothing outlives the
        # dialog and closing the window ends the process.
        theme = self.chart_theme = Theme.current()
        figure = self._ctx.build_chart(
            dark=theme.dark, background=theme.window,
            font=self.font().family(),
        )
        canvas = FigureCanvasQTAgg(figure)
        canvas.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding,
        )
        canvas.setMinimumHeight(200)
        return canvas

    def _make_table(self, records: list[SessionRecord]) -> QTableWidget:
        columns = labels.HISTORY_COLUMNS
        table = QTableWidget(len(records), len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        table.setAlternatingRowColors(True)
        table.verticalHeader().setVisible(False)
        table.setMinimumHeight(120)
        # Equal columns, everything left-aligned under its title, as in
        # the GTK version.
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        header.setDefaultAlignment(left)
        for row, record in enumerate(records):
            for column, text in enumerate(labels.history_cells(record)):
                item = QTableWidgetItem(text)
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                )
                item.setTextAlignment(left)
                table.setItem(row, column, item)
        return table

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            self.canvas is not None
            and is_palette_change(event)
            and Theme.current() != self.chart_theme
        ):
            canvas = self._make_canvas()
            self._body.layout().replaceWidget(self.canvas, canvas)
            self.canvas.deleteLater()
            self.canvas = canvas


# ----------------------------------------------------------------------
# Words dialog
# ----------------------------------------------------------------------


STATUS_COLUMN = labels.WORD_COLUMNS.index("Status")
ENGLISH_COLUMN = labels.WORD_COLUMNS.index("English")
# Room around a cell's text, so a column fitted to it doesn't elide.
CELL_PADDING = 20


class WordTableModel(QAbstractTableModel):
    """The word list as read-only cells, one row per word in rank order.

    SORT_ROLE gives what labels.word_sort_keys() sorts a cell by.
    """

    SORT_ROLE = Qt.ItemDataRole.UserRole

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.rows: list[WordRow] = []
        self.cells: list[tuple[str, ...]] = []
        self.today = date.min
        self._keys: list[tuple[float | str, ...]] = []
        self._colors: dict[Status, QColor] = {}

    def set_rows(self, rows: list[WordRow], today: date) -> None:
        """Show `rows`, changed in place when there are as many as before.

        Unlike a reset, that keeps the view's selection and scroll position,
        and the view sorts and filters again only the rows that changed:
        one after an answer.
        """
        cells = [labels.word_cells(row, today) for row in rows]
        keys = [labels.word_sort_keys(row) for row in rows]
        if not rows or len(rows) != len(self.rows):
            self.beginResetModel()
            self.rows, self.cells, self.today = rows, cells, today
            self._keys = keys
            self.endResetModel()
            return
        # A row's cells also change with the day, as "tomorrow" turns into
        # "today".
        changed = [
            index for index, row in enumerate(rows)
            if row != self.rows[index] or cells[index] != self.cells[index]
        ]
        self.rows, self.cells, self.today = rows, cells, today
        self._keys = keys
        if changed:
            self.dataChanged.emit(
                self.index(changed[0], 0),
                self.index(changed[-1], len(labels.WORD_COLUMNS) - 1),
            )

    def set_theme(self, theme: Theme) -> None:
        """Color the status of difficult and mastered words for `theme`."""
        colors = {
            Status.DIFFICULT: QColor(theme.bad),
            Status.MASTERED: QColor(theme.good),
        }
        if colors == self._colors:
            return
        self._colors = colors
        if self.rows:
            self.dataChanged.emit(
                self.index(0, STATUS_COLUMN),
                self.index(len(self.rows) - 1, STATUS_COLUMN),
                [Qt.ItemDataRole.ForegroundRole],
            )

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        # A flat table: only the invisible root has rows and columns.
        if parent is not None and parent.isValid():
            return 0
        return len(self.rows)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        if parent is not None and parent.isValid():
            return 0
        return len(labels.WORD_COLUMNS)

    def data(
        self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        row, column = index.row(), index.column()
        if role == Qt.ItemDataRole.DisplayRole:
            return self.cells[row][column]
        if role == self.SORT_ROLE:
            return self._keys[row][column]
        if role == Qt.ItemDataRole.ForegroundRole and column == STATUS_COLUMN:
            return self._colors.get(self.rows[row].status)
        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
        ):
            return labels.WORD_COLUMNS[section]
        return None


class WordFilter(QSortFilterProxyModel):
    """The rows the Words window shows, in the order it shows them."""

    def __init__(
        self, model: WordTableModel, parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._model = model
        self._query = ""
        self._show = Show.ALL
        self._group: int | None = None
        self.setSourceModel(model)
        self.setSortRole(WordTableModel.SORT_ROLE)

    def set_filter(self, query: str, show: Show, group: int | None) -> None:
        # From Qt 6.10 a filter change goes between these two calls, and
        # invalidateRowsFilter() warns as deprecated.
        wrapped = hasattr(self, "endFilterChange")
        if wrapped:
            self.beginFilterChange()
        self._query, self._show, self._group = query, show, group
        if wrapped:
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self.invalidateRowsFilter()

    def filterAcceptsRow(
        self, source_row: int, source_parent: QModelIndex,
    ) -> bool:
        model = self._model
        return word_row_matches(
            model.rows[source_row], self._query, self._show, self._group,
            model.today,
        )

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        role = self.sortRole()
        descending = self.sortOrder() == Qt.SortOrder.DescendingOrder
        order = labels.compare_word_keys(
            left.data(role), right.data(role), descending,
        )
        if order:
            return order < 0
        # Equal keys stay in rank order either way. Qt's stable sort alone
        # would leave them in the order of the sort before.
        if descending:
            return left.row() > right.row()
        return left.row() < right.row()


class WordsDialog(QDialog):
    """Every word with its progress and schedule.

    Not modal, like Progress. reload() reads the rows again and keeps the
    search, the filters and the sort.
    """

    # Activated on a later day than its rows were read.
    reload_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._shows = tuple(labels.SHOW_CHOICES)
        self._groups = tuple(labels.GROUP_CHOICES)
        self._widths = [0] * len(labels.WORD_COLUMNS)
        self.setWindowTitle(labels.WORDS_TITLE)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(labels.WORDS_SEARCH_HINT)
        self.search_edit.setAccessibleName("Search")
        self.search_edit.setClearButtonEnabled(True)
        self.show_box = make_choice_box(
            labels.SHOW_CHOICES.values(), labels.SHOW_TITLE,
        )
        self.group_box = make_choice_box(
            labels.GROUP_CHOICES.values(), labels.GROUP_TITLE,
        )
        filters = QHBoxLayout()
        filters.setSpacing(8)
        filters.addWidget(self.search_edit, 1)
        for title, box in (
            (labels.SHOW_TITLE, self.show_box),
            (labels.GROUP_TITLE, self.group_box),
        ):
            caption = QLabel(title)
            caption.setBuddy(box)
            filters.addSpacing(8)
            filters.addWidget(caption)
            filters.addWidget(box)
        self.count_label = make_label("", "muted")

        self.model = WordTableModel(self)
        self.model.set_theme(Theme.current())
        self.proxy = WordFilter(self.model, self)
        self.table = self._make_table()
        self.empty_label = make_label("", "title", center=True)
        self.empty_hint = make_label("", "muted", wrap=True, center=True)
        self.empty_state = QWidget()
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.addStretch(1)
        empty_layout.addWidget(self.empty_label)
        empty_layout.addWidget(self.empty_hint)
        empty_layout.addStretch(1)
        self.views = QStackedWidget()
        self.views.addWidget(self.table)
        self.views.addWidget(self.empty_state)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        add_shortcut(self, "Ctrl+W", self.reject)
        self.close_button = self.buttons.button(
            QDialogButtonBox.StandardButton.Close
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(12)
        layout.addLayout(filters)
        layout.addWidget(self.count_label)
        layout.addWidget(self.views, 1)
        layout.addWidget(self.buttons)

        self.search_edit.textChanged.connect(self._filter_changed)
        self.show_box.currentIndexChanged.connect(self._filter_changed)
        self.group_box.currentIndexChanged.connect(self._filter_changed)
        self.proxy.set_filter(*self._chosen_filter())
        self.reload()
        self.search_edit.setFocus()
        # Wide enough for every column without scrolling sideways.
        fit_to_screen(self, QSize(1280, 960))

    def _make_table(self) -> QTableView:
        table = QTableView()
        table.setModel(self.proxy)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows,
        )
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().setVisible(False)
        table.setMinimumHeight(120)
        header = table.horizontalHeader()
        header.setSectionResizeMode(
            ENGLISH_COLUMN, QHeaderView.ResizeMode.Stretch,
        )
        # Titles left-aligned like the cells under them, as in the GTK
        # version.
        header.setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
        )
        table.setSortingEnabled(True)
        table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        return table

    def reload(self) -> None:
        """Read the rows again. Raises StoreError."""
        self.model.set_rows(self._ctx.word_rows(), self._ctx.today())
        self._fit_columns()
        self._show_count()

    def _chosen_filter(self) -> tuple[str, Show, int | None]:
        return (
            self.search_edit.text(),
            self._shows[self.show_box.currentIndex()],
            self._groups[self.group_box.currentIndex()],
        )

    def _filter_changed(self) -> None:
        self.proxy.set_filter(*self._chosen_filter())
        self._show_count()

    def _show_count(self) -> None:
        """The line under the filters, or the empty state for no rows."""
        shown = self.proxy.rowCount()
        self.count_label.setText(
            labels.words_count_text(shown, self.model.rowCount()),
        )
        if shown:
            self.views.setCurrentWidget(self.table)
            return
        title, hint = labels.words_empty_text(*self._chosen_filter())
        self.empty_label.setText(title)
        self.empty_hint.setText(hint)
        self.views.setCurrentWidget(self.empty_state)

    def _fit_columns(self) -> None:
        """Widen each column to its longest text.

        resizeColumnsToContents() asks the model for every role of every
        cell, which takes half a second through Python. Columns only grow,
        so a width set by hand stays until longer text comes in.
        """
        header = self.table.horizontalHeader()
        metrics = self.table.fontMetrics()
        for column, fitted in enumerate(self._widths):
            if column == ENGLISH_COLUMN:
                continue
            texts = {cells[column] for cells in self.model.cells}
            longest = max(map(metrics.horizontalAdvance, texts), default=0)
            width = max(longest + CELL_PADDING, header.sectionSizeHint(column))
            if width > fitted:
                self._widths[column] = width
                header.resizeSection(column, width)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # QDialog would press Close, its default button, on an Enter in the
        # search box or the table. A focused button takes Enter itself.
        if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if is_palette_change(event):
            self.model.set_theme(Theme.current())
        elif (
            event.type() == QEvent.Type.ActivationChange
            and self.isActiveWindow()
            and self._ctx.is_new_day(self.model.today)
        ):
            # The midnight timer may not count the time the computer slept.
            self.reload_requested.emit()


# ----------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------


class ErrorReporter:
    """Shows exceptions that escape a slot or event handler in a dialog.

    Qt hands those to sys.excepthook and carries on, so a broken button
    would otherwise just do nothing. The previous hook still runs first,
    which keeps the traceback on the terminal and visible to tests.
    """

    def __init__(self, window: MainWindow) -> None:
        self._window = window
        self._previous: ExceptHook | None = None

    def install(self) -> None:
        if self._previous is None:
            self._previous = sys.excepthook
            sys.excepthook = self._hook

    def uninstall(self) -> None:
        if self._previous is not None and sys.excepthook == self._hook:
            sys.excepthook = self._previous
        self._previous = None

    def _hook(
        self,
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if self._previous is not None:
            self._previous(exc_type, exc, tb)
        if isinstance(exc, Exception):
            self._window.show_unexpected_error(exc)


class MainWindow(QMainWindow):
    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.theme: Theme | None = None
        self.progress_dialog: ProgressDialog | None = None
        self.words_dialog: WordsDialog | None = None
        self.message: QMessageBox | None = None
        self._pending_error: StoreError | None = None
        self._counts_day: date | None = None
        self.setWindowTitle(ctx.title)
        self.setWindowIcon(app_icon())
        # As in the GTK version: Ctrl+Q quits from any Seito window, Ctrl+W
        # closes the window it is pressed in.
        add_shortcut(
            self, "Ctrl+Q", self.close, Qt.ShortcutContext.ApplicationShortcut,
        )
        add_shortcut(self, "Ctrl+W", self.close)
        self._midnight = QTimer(self)
        self._midnight.setSingleShot(True)
        self._midnight.setTimerType(Qt.TimerType.PreciseTimer)
        self._midnight.timeout.connect(self._day_ended)

        self.start_page = StartPage(ctx)
        self.study_page = StudyPage(ctx)
        self.results_page = ResultsPage()
        self.stack = QStackedWidget()
        for page in (self.start_page, self.study_page, self.results_page):
            self.stack.addWidget(page)
        self.setCentralWidget(self.stack)

        self.start_page.start_requested.connect(self.start_session)
        self.start_page.progress_requested.connect(self.open_progress)
        self.start_page.words_requested.connect(self.open_words)
        self.study_page.answered.connect(self._answer_saved)
        self.study_page.finished.connect(self.show_results)
        self.study_page.stopped_empty.connect(self.show_start)
        self.study_page.failed.connect(self.show_store_error)
        self.results_page.continue_requested.connect(self.show_start)
        self.results_page.progress_requested.connect(self.open_progress)
        self.results_page.words_requested.connect(self.open_words)

        self.apply_theme()
        fit_to_screen(self, QSize(820, 800))
        self._reporter = ErrorReporter(self)
        self._reporter.install()
        self.refresh_start()
        # Enter at launch starts a session with the last settings.
        self.start_page.start_button.setFocus()

    def apply_theme(self) -> None:
        theme = Theme.current()
        if theme != self.theme:
            self.theme = theme
            self.setStyleSheet(stylesheet(theme))

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if is_palette_change(event):
            self.apply_theme()
        elif event.type() == QEvent.Type.ActivationChange:
            self._update_timer_pause()
            if (
                self.isActiveWindow()
                and self.stack.currentWidget() is self.start_page
                and self.ctx.is_new_day(self._counts_day)
            ):
                # Open since yesterday: today's reviews and new words differ.
                self.refresh_start()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        error, self._pending_error = self._pending_error, None
        if error is not None:
            # Opened from the event loop, so the message sits over the
            # window instead of coming up before it.
            QTimer.singleShot(0, lambda: self.show_store_error(error))

    def closeEvent(self, event: QCloseEvent) -> None:
        self.study_page.stop_timer()
        for window in (self.progress_dialog, self.words_dialog, self.message):
            if window is not None:
                window.close()
        # The start page's choices are kept for next time. There is no
        # window left to show an error in.
        try:
            self.ctx.remember_settings(self.start_page.settings(strict=False))
        except StoreError as error:
            log.warning("The settings were not saved: %s", error)
        self._reporter.uninstall()
        super().closeEvent(event)

    # Screens

    def refresh_start(self) -> None:
        """Reload the start page's numbers, or say why they can't be read."""
        self._counts_day = self.ctx.today()
        self._wake_at_midnight()
        try:
            self.start_page.refresh()
        except StoreError as error:
            if self.isVisible():
                self.show_store_error(error)
            else:
                self._pending_error = error

    def _wake_at_midnight(self) -> None:
        """Bring Start, if it shows, and Words up to date when the day ends."""
        self._midnight.start(self.ctx.next_day_delay() * 1000)

    def _day_ended(self) -> None:
        if self.stack.currentWidget() is self.start_page:
            self.refresh_start()
        else:
            # Start reads its counts again when it shows. Words can stay
            # open beside any page.
            self._wake_at_midnight()
        # Words that were due tomorrow are due now, whatever page shows.
        self.reload_words()

    def start_session(self) -> None:
        try:
            settings = self.start_page.settings()
            session = self.ctx.start_session(settings)
        except SessionError as error:
            self.show_message(labels.CANT_START, str(error))
            return
        except StoreError as error:
            self.show_store_error(error)
            return
        self.study_page.begin(session)
        self.stack.setCurrentWidget(self.study_page)
        self.study_page.answer_edit.setFocus()
        self._update_timer_pause()

    def _update_timer_pause(self) -> None:
        """Hold the timer while Seito is inactive or a dialog is open."""
        others = (self.progress_dialog, self.words_dialog, self.message)
        self.study_page.set_paused(
            not self.isActiveWindow()
            or any(window is not None for window in others)
        )

    def show_results(self, summary: SessionSummary) -> None:
        self.results_page.show_summary(summary)
        self.stack.setCurrentWidget(self.results_page)
        self.results_page.setFocus()
        self.reload_progress()
        self.reload_words()

    def show_start(self) -> None:
        self.refresh_start()
        self.stack.setCurrentWidget(self.start_page)
        self.start_page.start_button.setFocus()

    def open_progress(self) -> None:
        if self.progress_dialog is not None:
            self.reload_progress()
            self.progress_dialog.raise_()
            self.progress_dialog.activateWindow()
            return
        try:
            dialog = ProgressDialog(self.ctx, self)
        except StoreError as error:
            self.show_store_error(error)
            return
        dialog.finished.connect(self._progress_closed)
        self.progress_dialog = dialog
        # Not modal: Qt ignores a close request to a window that a modal
        # dialog blocks.
        dialog.show()
        self._update_timer_pause()

    def reload_progress(self, *, counts_only: bool = False) -> None:
        """Bring an open Progress window up to date with the history."""
        dialog = self.progress_dialog
        if dialog is None:
            return
        try:
            if counts_only:
                dialog.update_counts()
            else:
                dialog.reload()
        except StoreError as error:
            self.show_store_error(error)

    def _answer_saved(self) -> None:
        # Progress and Words can stay open beside a session.
        self.reload_progress(counts_only=True)
        self.reload_words()

    def _progress_closed(self) -> None:
        self.progress_dialog = None
        self._restore_focus()
        self._update_timer_pause()

    def open_words(self) -> None:
        if self.words_dialog is not None:
            self.reload_words()
            self.words_dialog.raise_()
            self.words_dialog.activateWindow()
            return
        try:
            dialog = WordsDialog(self.ctx, self)
        except StoreError as error:
            self.show_store_error(error)
            return
        dialog.finished.connect(self._words_closed)
        dialog.reload_requested.connect(self.reload_words)
        self.words_dialog = dialog
        # Not modal, for the same reason as Progress.
        dialog.show()
        self._update_timer_pause()

    def reload_words(self) -> None:
        """Bring an open Words window up to date with the schedule."""
        dialog = self.words_dialog
        if dialog is None:
            return
        try:
            dialog.reload()
        except StoreError as error:
            self.show_store_error(error)

    def _words_closed(self) -> None:
        self.words_dialog = None
        self._restore_focus()
        self._update_timer_pause()

    def _restore_focus(self) -> None:
        # The focus would go back to the button that opened the closed
        # window, where Enter only opens it again.
        page = self.stack.currentWidget()
        if page is self.start_page:
            self.start_page.start_button.setFocus()
        elif page is self.results_page:
            self.results_page.setFocus()

    # Messages

    def show_message(
        self, heading: str, body: str, *, critical: bool = False,
    ) -> QMessageBox:
        """A message with its heading in the box, as GTK shows it.

        The heading is the window title too, but not every window manager
        draws one.
        """
        if self.message is not None:
            self.message.close()
        icon = QMessageBox.Icon.Warning
        if critical:
            icon = QMessageBox.Icon.Critical
        box = QMessageBox(
            icon, heading, heading, QMessageBox.StandardButton.Ok, self,
        )
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.setInformativeText(body)
        box.finished.connect(self._message_closed)
        add_shortcut(box, "Ctrl+W", box.close)
        self.message = box
        # Not modal, like Progress, so closing the window still quits.
        box.setWindowModality(Qt.WindowModality.NonModal)
        box.show()
        self._update_timer_pause()
        return box

    def _message_closed(self) -> None:
        self.message = None
        self._update_timer_pause()

    def show_store_error(self, error: StoreError) -> None:
        self.show_message(labels.STORE_PROBLEM, str(error))

    def show_unexpected_error(self, error: Exception) -> None:
        box = self.show_message(
            labels.UNEXPECTED, labels.unexpected_text(error), critical=True,
        )
        box.setDetailedText(
            "".join(traceback.format_exception(error)).rstrip()
        )


def _use_own_taskbar_icon(app_id: str) -> None:
    """On Windows, group the window under Seito instead of python.exe."""
    if sys.platform != "win32":
        return
    import ctypes

    with suppress(AttributeError, OSError):
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)


def prepare_application(app: QApplication, app_id: str) -> None:
    """Name, icon, fonts and style for the whole application."""
    app.setApplicationName("seito")
    # On Wayland this becomes the window's app id.
    app.setDesktopFileName(app_id)
    font = app.font()
    if JAPANESE_FONTS[0] not in font.families():
        font.setFamilies([font.family(), *JAPANESE_FONTS])
        app.setFont(font)
    app.setWindowIcon(app_icon())
    if not isinstance(app.style(), IndicatorStyle):
        # Wrap by name: wrapping the style object itself would hand it to
        # the proxy, and setStyle() deletes the old style.
        app.setStyle(IndicatorStyle(app.style().name()))


@contextmanager
def quit_on_signals(app: QApplication) -> Iterator[list[int]]:
    """Quit the event loop on SIGINT, SIGTERM or SIGHUP, saving the session.

    SIGHUP is what closing the terminal the app was started from sends.
    Yields the list the signals that arrived are added to.
    """
    received: list[int] = []

    def handler(number: int, _frame: FrameType | None) -> None:
        received.append(number)
        app.quit()

    numbers = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        numbers.append(signal.SIGHUP)
    previous = {number: signal.signal(number, handler) for number in numbers}
    # Python runs signal handlers between bytecodes only, and the event
    # loop is C++, so a timer gives Python a turn now and then.
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(200)
    try:
        yield received
    finally:
        timer.stop()
        for number, handler_before in previous.items():
            signal.signal(number, handler_before)


def run(ctx: AppContext) -> int:
    """Open the main window and run until it is closed.

    A SIGINT, SIGTERM or SIGHUP closes the app the same way, and the exit
    code is then 128 plus the signal number, as a shell reports it.
    """
    _use_own_taskbar_icon(ctx.app_id)
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(ctx.argv)
    prepare_application(app, ctx.app_id)
    window = MainWindow(ctx)
    window.show()
    with quit_on_signals(app) as received:
        status = app.exec()
    return 128 + received[0] if received else status

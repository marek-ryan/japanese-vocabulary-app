"""PySide6 interface, used on Windows and wherever GTK 4 is missing.

The start, study and results screens share one window through a
QStackedWidget, under a top row with the Words and Progress buttons. The
colors are Seito's own light or dark set from seito.theme, picked by the
system's color scheme; on Linux they follow the desktop theme picker too.
"""

from __future__ import annotations

import itertools
import logging
import math
import signal
import sys
import traceback
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, fields
from datetime import date
from functools import cache
from types import FrameType, TracebackType
from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QFileSystemWatcher,
    QModelIndex,
    QObject,
    QPointF,
    QRect,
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
    QFontInfo,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QInputMethodEvent,
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
    QTextLayout,
    QTextOption,
    QValidator,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QBoxLayout,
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
    QLayoutItem,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QProxyStyle,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOption,
    QStyleOptionHeader,
    QStyleOptionViewItem,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from seito import labels
from seito import theme as colors
from seito.session import (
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
from seito.store import Mode, SessionRecord, StoreError
from seito.words import CATEGORY_NAMES

if TYPE_CHECKING:
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg

    from seito.app import AppContext

log = logging.getLogger(__name__)

PLATFORM = "linux" if sys.platform.startswith("linux") else sys.platform
# The desktop theme picker exists on Linux only. Elsewhere Seito keeps its
# own light and dark looks.
FOLLOWS_DESKTOP_THEME = PLATFORM == "linux"
# The interface font, first one installed, so the type scale looks the
# same as in the GTK version. Other platforms keep the system font.
UI_FONTS = {
    "linux": ("Adwaita Sans", "Cantarell", "Noto Sans"),
    "win32": ("Segoe UI Variable Text", "Segoe UI"),
}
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
# The previous word's large kanji.
JAPANESE_SERIF_FONTS = (
    "Noto Serif CJK JP",
    "Noto Serif JP",
    "Source Han Serif JP",
    "Yu Mincho",
    "MS Mincho",
    "IPAexMincho",
)
# The body text's least point size, as libadwaita's default font has it.
BASE_POINT_SIZE = 11
# Point size and weight for each label role; None keeps the base size.
TYPE_SCALE: dict[str, tuple[float | None, QFont.Weight]] = {
    "title": (20, QFont.Weight.DemiBold),
    "stat-value": (18, QFont.Weight.DemiBold),
    "eyebrow": (9, QFont.Weight.DemiBold),
    "caption": (9.5, QFont.Weight.Normal),
    "muted": (None, QFont.Weight.Normal),
    "hero-number": (30, QFont.Weight.Bold),
    "strong": (None, QFont.Weight.DemiBold),
    "count": (None, QFont.Weight.DemiBold),
    "miss": (None, QFont.Weight.DemiBold),
    "session-number": (15, QFont.Weight.Bold),
    "chip": (9.5, QFont.Weight.DemiBold),
    "prompt": (36, QFont.Weight.Bold),
    "prompt-hint": (11.5, QFont.Weight.Normal),
    "previous": (14, QFont.Weight.DemiBold),
    "fraction": (11, QFont.Weight.Bold),
    "jp-display": (33, QFont.Weight.Bold),
    "kana": (14, QFont.Weight.Normal),
    "typed": (14, QFont.Weight.Medium),
    "jp": (None, QFont.Weight.Normal),
    "jp-cell": (12, QFont.Weight.Normal),
    "reading": (9.5, QFont.Weight.Normal),
    "score": (54, QFont.Weight.ExtraBold),
}
# Text roles that show Japanese, which get a Japanese font first.
JAPANESE_ROLES = ("jp-display", "kana", "typed", "jp", "jp-cell", "reading")
WINDOW_SIZE = QSize(1000, 640)
# Under this width the start page goes to one column and the study page's
# band stacks, as the GTK version's breakpoint does.
NARROW_WIDTH = 760
# The start page's left column.
SIDE_WIDTH = 340
# A large window keeps its pages to this size, centered.
PAGE_WIDTH = 1120
PAGE_HEIGHT = 720
ANSWER_WIDTH = 540
BUBBLES_PER_ROW = 10
# A bubble's column: its 22px circle and the gap to the next one.
BUBBLE_PITCH = 38
PILL_HEIGHT = 40
# A settings row, as tall as libadwaita's.
ROW_HEIGHT = 56
GROUP_ROW_HEIGHT = 52
START_HEIGHT = 48
# Finished sessions listed on the start page.
RECENT_ROWS = 4
# What a dialog leaves of the main window around it, as libadwaita's do.
DIALOG_MARGINS = QSize(128, 40)
# A dialog's least size, libadwaita's smallest supported screen.
DIALOG_MINIMUM = QSize(360, 294)
PROGRESS_SIZE = QSize(1400, 1100)
WORDS_SIZE = QSize(960, 600)
# Under this width the Words search and its Show strip stack.
WORDS_NARROW_WIDTH = 640
CHART_MIN_HEIGHT = 200
HISTORY_MIN_HEIGHT = 140
TABLE_ROW_HEIGHT = 34
HISTORY_ROW_HEIGHT = 29
# Difficult words listed in the start page's scope card.
SCOPE_ROWS = 5
# Wait after a keystroke in the range fields before counting the range.
SCOPE_DELAY = 300
# The table's sort chevron, its gap after the column's title, and the
# room left of the title.
SORT_ARROW_WIDTH = 8
SORT_ARROW_GAP = 6
HEADER_INSET = 9
WIDGET_SIZE_MAX = (1 << 24) - 1
MINUS_SIGN = "\u2212"

ExceptHook = Callable[
    [type[BaseException], BaseException, TracebackType | None], object
]


# ----------------------------------------------------------------------
# Colors
# ----------------------------------------------------------------------


def system_dark() -> bool:
    """Whether the system asks for dark mode: its color scheme, or the
    palette where the platform reports none."""
    scheme = QGuiApplication.styleHints().colorScheme()
    if scheme != Qt.ColorScheme.Unknown:
        return scheme == Qt.ColorScheme.Dark
    window = QGuiApplication.palette().color(QPalette.ColorRole.Window)
    return window.lightness() < 128


@dataclass(frozen=True)
class Theme:
    """The colors to draw with, one field per seito.theme token."""

    dark: bool
    # The desktop theme the tokens are matched to, None for Seito's own.
    desktop: colors.Palette | None
    window: str
    surface: str
    raised: str
    text: str
    muted: str
    border: str
    divider: str
    accent_bg: str
    on_accent: str
    accent: str
    accent_tint: str
    right: str
    right_tint: str
    wrong: str
    wrong_tint: str
    late: str
    late_tint: str
    toggle_on: str
    toggle_text: str
    shade: str
    slot: str

    @classmethod
    def from_tokens(
        cls, dark: bool, desktop: colors.Palette | None = None,
    ) -> Theme:
        """Seito's own set for `dark`, or matched to `desktop`, whose own
        mode then wins."""
        tokens = colors.tokens(dark, desktop)
        names = {field.name for field in fields(cls)} - {"dark", "desktop"}
        return cls(
            dark=desktop.dark if desktop is not None else dark,
            desktop=desktop,
            **{name: tokens[name] for name in names},
        )

    @classmethod
    def current(cls) -> Theme:
        desktop = colors.desktop_palette() if FOLLOWS_DESKTOP_THEME else None
        return cls.from_tokens(system_dark(), desktop)

    def state_color(self, state: str) -> str:
        """The color of a labels.answer_state()."""
        return getattr(self, colors.STATE_COLORS[state])

    def chart_colors(self) -> colors.ChartColors:
        return colors.chart_colors(self.dark, self.desktop)

    def status_colors(self, status: Status) -> tuple[str, str]:
        """A word status chip's background and text color."""
        back, fore = STATUS_CHIPS[status]
        return getattr(self, back), getattr(self, fore)


# Each word status's chip, as background and text token.
STATUS_CHIPS = {
    Status.NEW: ("raised", "muted"),
    Status.LEARNING: ("accent_tint", "accent"),
    Status.DUE: ("late_tint", "late"),
    Status.DIFFICULT: ("wrong_tint", "wrong"),
    Status.MASTERED: ("right_tint", "right"),
}


_active_theme: Theme | None = None


def active_theme() -> Theme:
    """The theme the windows are drawn with now."""
    global _active_theme
    if _active_theme is None:
        _active_theme = Theme.current()
    return _active_theme


def theme_palette(theme: Theme) -> QPalette:
    """A QPalette from the tokens, for what the stylesheet doesn't reach:
    selections, placeholders, pop-up lists and message boxes."""
    role = QPalette.ColorRole
    palette = QPalette()
    for target, color in (
        (role.Window, theme.window),
        (role.WindowText, theme.text),
        (role.Base, theme.surface),
        (role.AlternateBase, theme.raised),
        (role.Text, theme.text),
        (role.Button, theme.raised),
        (role.ButtonText, theme.text),
        (role.BrightText, theme.on_accent),
        (role.Highlight, theme.accent_bg),
        (role.HighlightedText, theme.on_accent),
        (role.Link, theme.accent),
        (role.PlaceholderText, theme.muted),
        (role.ToolTipBase, theme.surface),
        (role.ToolTipText, theme.text),
        (role.Light, theme.surface),
        (role.Midlight, theme.raised),
        (role.Mid, theme.divider),
        (role.Dark, theme.divider),
        (role.Shadow, theme.border),
    ):
        palette.setColor(target, QColor(color))
    disabled = QPalette.ColorGroup.Disabled
    for target in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(disabled, target, QColor(theme.muted))
    return palette


_interface_font: QFont | None = None


def interface_font() -> QFont:
    """The application font as prepare_application() set it up.

    A platform theme plugin, such as qt6ct, may replace the application
    font once the event loop runs, which would drop Seito's families.
    """
    if _interface_font is None:
        return QApplication.font()
    return QFont(_interface_font)


def font_list(families: Iterable[str]) -> str:
    return ", ".join(f'"{family}"' for family in dict.fromkeys(families))


def stylesheet(theme: Theme) -> str:
    """The window's stylesheet. Widgets opt in through a "role" property,
    and a "state" property for an answer or word status."""
    t = theme
    blend = colors.blend
    # Families and weights go in the stylesheet: a font set in code loses
    # them to the one the platform theme gives each widget class.
    font = interface_font()
    interface = font.families()
    japanese = font_list([*JAPANESE_FONTS, *interface])
    japanese_roles = ", ".join(
        f'QLabel[role="{role}"]' for role in JAPANESE_ROLES
    )
    base = max(font.pointSizeF(), BASE_POINT_SIZE)
    type_rules = "\n".join(
        f'QLabel[role="{role}"] {{ font-size: {size or base}pt; '
        f"font-weight: {weight.value}; }}"
        for role, (size, weight) in TYPE_SCALE.items()
    )
    focus = blend(t.accent_bg, t.surface, 0.45)
    field_focus = blend(t.raised, t.accent, 0.65)
    raised_hover = blend(t.raised, t.text, 0.06)
    raised_pressed = blend(t.raised, t.text, 0.12)
    accent_hover = blend(t.accent_bg, t.on_accent, 0.12)
    accent_pressed = blend(t.accent_bg, t.on_accent, 0.22)
    chips = {
        "correct": (t.right_tint, t.right),
        "wrong": (t.wrong_tint, t.wrong),
        "late": (t.late_tint, t.late),
        "again": (t.accent_tint, t.accent),
        **{status.value: t.status_colors(status) for status in Status},
    }
    chip_rules = "\n".join(
        f'QLabel[role="chip"][state="{state}"] '
        f"{{ background-color: {back}; color: {fore}; }}"
        for state, (back, fore) in chips.items()
    )
    state_rules = "\n".join(
        f'QLabel[role="session-number"][state="{state}"], '
        f'QLabel[role="score"][state="{state}"] '
        f'{{ color: {t.state_color(state)}; }}\n'
        f'QFrame[role="dot"][state="{state}"], '
        f'QFrame[role="bubble"][state="{state}"] '
        f'{{ background-color: {t.state_color(state)}; }}'
        for state in colors.STATE_COLORS
    )
    return f"""
QWidget {{
    color: {t.text};
    font-family: {font_list(interface)};
    font-size: {base}pt;
    font-weight: {QFont.Weight.Normal.value};
}}
{type_rules}
{japanese_roles}, QLineEdit#answer {{ font-family: {japanese}; }}
QLineEdit#answer {{ font-size: 21pt; font-weight: 500; }}
QLabel[role="jp-display"] {{
    font-family: {font_list([*JAPANESE_SERIF_FONTS, *JAPANESE_FONTS])};
}}
QLabel[role="fraction"] {{ color: {t.muted}; }}
QMainWindow, QDialog, QMessageBox {{ background-color: {t.window}; }}
QToolTip {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    padding: 4px 6px;
}}
QLabel#qt_msgbox_label {{ font-size: 12pt; font-weight: 600; }}
QLabel#qt_msgbox_informativelabel {{ min-width: 280px; }}
QLabel[role="muted"], QLabel[role="caption"], QLabel[role="eyebrow"],
QLabel[role="prompt-hint"], QLabel[role="reading"] {{ color: {t.muted}; }}
QLabel[role="hero-number"] {{ color: {t.accent}; }}
QLabel[role="miss"] {{ color: {t.wrong}; }}
QLabel[role="miss"][state="late"] {{ color: {t.late}; }}
QLabel[role="typed"][state="wrong"] {{ color: {t.wrong}; }}
QLabel[role="typed"][state="late"] {{ color: {t.muted}; }}
QLabel[role="chip"] {{
    border-radius: 11px;
    padding: 0 10px;
    background-color: {t.raised};
    color: {t.muted};
}}
QLabel#verdict {{ font-weight: 700; }}
{chip_rules}
{state_rules}

QFrame[role="card"], QFrame[role="list"] {{
    background-color: {t.surface};
    border: 1px solid {t.border};
    border-radius: 18px;
}}
QFrame[role="list"], QFrame[role="tile"] {{ border-radius: 14px; }}
QFrame[role="tile"] {{
    background-color: {t.surface};
    border: 1px solid {t.border};
}}
QFrame[role="tile"][density="compact"] {{ border-radius: 12px; }}
QFrame[role="tile"][density="compact"] QLabel[role="stat-value"] {{ font-size: 15pt; }}
QFrame[role="result-tile"] {{
    background-color: {t.raised};
    border: none;
    border-radius: 12px;
}}
QFrame[role="row"] {{ background: transparent; border: none; }}
QFrame[role="row"][first="false"] {{ border-top: 1px solid {t.border}; }}
QFrame[role="divider"] {{
    border: none;
    border-top: 1px dashed {t.divider};
    max-height: 1px;
}}
QFrame[role="dot"] {{ border-radius: 4px; background-color: {t.muted}; }}
QFrame[role="bubble"] {{ border-radius: 11px; background-color: {t.slot}; }}
QFrame[role="pill"] {{
    background-color: {t.raised};
    min-height: 48px;
    border-radius: 24px;
}}
QFrame[role="segmented"] {{ background-color: {t.raised}; border-radius: 18px; }}
QFrame[role="segmented"] > QPushButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 15px;
    color: {t.muted};
    font-weight: 600;
    padding: 0 8px;
    min-height: 28px;
}}
QFrame#mode > QPushButton {{ padding: 0 1px; }}
QFrame[role="segmented"] > QPushButton:hover {{ color: {t.text}; }}
QFrame[role="segmented"] > QPushButton:checked {{
    background-color: {t.toggle_on};
    border-color: {t.shade};
    color: {t.toggle_text};
}}
QFrame[role="segmented"] > QPushButton:focus {{ border-color: {focus}; }}

QPushButton {{
    background-color: {t.raised};
    color: {t.text};
    border: 2px solid transparent;
    border-radius: 8px;
    font-weight: 600;
    padding: 5px 18px;
}}
QPushButton[shape="pill"] {{
    border-radius: {PILL_HEIGHT // 2}px;
    padding: 0 30px;
}}
QPushButton:hover {{ background-color: {raised_hover}; }}
QPushButton:pressed {{ background-color: {raised_pressed}; }}
QPushButton:focus {{ border-color: {focus}; }}
QPushButton:disabled {{ color: {t.muted}; }}
QPushButton[role="primary"] {{
    background-color: {t.accent_bg};
    color: {t.on_accent};
}}
QPushButton[role="primary"]:hover {{ background-color: {accent_hover}; }}
QPushButton[role="primary"]:pressed {{ background-color: {accent_pressed}; }}
QPushButton[role="primary"]:focus {{ border-color: {t.text}; }}
QPushButton[role="primary"][large="true"] {{
    border-radius: {START_HEIGHT // 2}px;
    font-size: 12pt;
}}
QPushButton[role="flat"] {{
    background: transparent;
    border-radius: 8px;
    padding: 0 12px;
}}
QPushButton[role="flat"]:hover {{ background-color: {t.raised}; }}
QPushButton[role="flat"]:pressed {{ background-color: {raised_hover}; }}
QToolButton[role="round"] {{
    background-color: {t.raised};
    border: 2px solid transparent;
    border-radius: 15px;
    font-size: 14pt;
    font-weight: 700;
}}
QToolButton[role="round"]:hover {{ background-color: {raised_hover}; }}
QToolButton[role="round"]:pressed {{ background-color: {raised_pressed}; }}
QToolButton[role="round"]:focus {{ border-color: {focus}; }}
QToolButton[role="round"]:disabled {{ color: {t.muted}; }}

QLineEdit {{
    background-color: {t.raised};
    color: {t.text};
    border: 2px solid {t.divider};
    border-radius: 8px;
    padding: 4px 8px;
    selection-background-color: {t.accent_bg};
    selection-color: {t.on_accent};
}}
QLineEdit:focus {{ border-color: {field_focus}; }}
QLineEdit:disabled {{ color: {t.muted}; }}
QLineEdit#answer {{ border-radius: 14px; padding: 6px 12px; }}
QSpinBox {{
    background: transparent;
    border: none;
    selection-background-color: {t.accent_bg};
    selection-color: {t.on_accent};
}}
QComboBox {{
    background-color: {t.raised};
    border: 2px solid transparent;
    border-radius: 8px;
    padding: 4px 10px;
    font-weight: 600;
}}
QComboBox:focus {{ border-color: {focus}; }}
QComboBox:disabled {{
    background-color: {blend(t.raised, t.surface, 0.5)};
    color: {blend(t.muted, t.surface, 0.35)};
}}
QComboBox::drop-down {{ border: none; width: 28px; }}
QMenu {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    padding: 4px;
}}
QMenu::item {{ padding: 5px 20px 5px 12px; border-radius: 6px; }}
QMenu::item:selected {{ background-color: {t.accent_tint}; }}
QMenu::item:disabled {{ color: {t.muted}; }}
QMenu::separator {{ height: 1px; background-color: {t.border}; margin: 4px 6px; }}
QComboBox QAbstractItemView {{
    background-color: {t.surface};
    color: {t.text};
    border: 1px solid {t.border};
    selection-background-color: {t.accent_tint};
    selection-color: {t.text};
    outline: none;
}}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 20px; height: 20px; }}

QTableView {{
    background-color: {t.surface};
    border: none;
    selection-background-color: {t.accent_tint};
    selection-color: {t.text};
}}
QTableView::item {{ padding: 0 6px; }}
QHeaderView {{ background-color: {t.surface}; }}
QHeaderView::section {{
    background-color: {t.surface};
    color: {t.muted};
    border: none;
    font-size: 9.5pt;
    font-weight: 600;
    padding: 6px 6px 6px {HEADER_INSET}px;
}}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollArea {{ border: none; }}
QScrollArea[role="review"] {{
    border: 2px solid transparent;
    border-radius: 6px;
}}
QScrollArea[role="review"]:focus {{ border-color: {t.accent}; }}
QAbstractScrollArea::corner {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle {{ background-color: {t.divider}; border-radius: 3px; }}
QScrollBar::handle:vertical {{ min-height: 32px; }}
QScrollBar::handle:horizontal {{ min-width: 32px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
"""


class IndicatorStyle(QProxyStyle):
    """Draws check boxes in the theme's colors.

    Fusion, which Seito uses everywhere for one look, draws them dark on
    dark. Dialog buttons get no icons, as in the GTK version. The rest is
    left to the wrapped style.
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

    def pixelMetric(
        self,
        metric: QStyle.PixelMetric,
        option: QStyleOption | None = None,
        widget: QWidget | None = None,
    ) -> int:
        # Each column title keeps room for the sort chevron; no more.
        if metric == QStyle.PixelMetric.PM_HeaderMarkSize:
            return SORT_ARROW_WIDTH
        return super().pixelMetric(metric, option, widget)

    def subElementRect(
        self,
        element: QStyle.SubElement,
        option: QStyleOption,
        widget: QWidget | None = None,
    ) -> QRect:
        if element == QStyle.SubElement.SE_HeaderArrow:
            # Just after the title, as GTK has it, not at the column's end
            # where it reads as the next column's.
            left = (
                option.rect.left() + HEADER_INSET
                + option.fontMetrics.horizontalAdvance(option.text)
                + SORT_ARROW_GAP
            )
            return QRect(
                left, option.rect.top(), SORT_ARROW_WIDTH, option.rect.height(),
            )
        return super().subElementRect(element, option, widget)

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if element == QStyle.PrimitiveElement.PE_IndicatorHeaderArrow:
            self._draw_sort_arrow(option, painter)
            return
        if element != QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            super().drawPrimitive(element, option, painter, widget)
            return
        theme = active_theme()
        flag = QStyle.StateFlag
        checked = bool(option.state & flag.State_On)
        side = min(option.rect.width(), option.rect.height()) - 1.5
        box = QRectF(0, 0, side, side)
        box.moveCenter(QRectF(option.rect).center())

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not option.state & flag.State_Enabled:
            painter.setOpacity(0.45)
        outline = (
            theme.accent_bg if checked
            else colors.blend(theme.surface, theme.muted, 0.7)
        )
        painter.setPen(QPen(QColor(outline), 1.5))
        painter.setBrush(QColor(theme.accent_bg if checked else theme.surface))
        painter.drawRoundedRect(box, side * 0.22, side * 0.22)
        if checked:
            pen = QPen(QColor(theme.on_accent), max(1.5, side * 0.13))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.drawPolyline([
                QPointF(box.left() + side * x, box.top() + side * y)
                for x, y in ((0.26, 0.52), (0.43, 0.69), (0.75, 0.34))
            ])
        painter.restore()

    @staticmethod
    def _draw_sort_arrow(option: QStyleOption, painter: QPainter) -> None:
        """A thin chevron, up for an ascending sort as in GTK. Qt calls an
        ascending sort SortDown, after the arrow Windows draws for it."""
        up = option.sortIndicator == QStyleOptionHeader.SortIndicator.SortDown
        rise = -SORT_ARROW_WIDTH / 2 if up else SORT_ARROW_WIDTH / 2
        half = SORT_ARROW_WIDTH / 2
        center = QRectF(option.rect).center()
        pen = QPen(QColor(active_theme().muted), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(pen)
        painter.drawPolyline([
            center + QPointF(-half, -rise / 2), center + QPointF(0, rise / 2),
            center + QPointF(half, -rise / 2),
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
        painter.setBrush(QColor(colors.ICON_BG))
        radius = size * 0.22
        painter.drawRoundedRect(QRectF(0, 0, size, size), radius, radius)
        font = QFont()
        font.setPixelSize(max(1, round(size * 0.62)))
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor(colors.ICON_FG))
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


def make_eyebrow(text: str) -> QLabel:
    """A small-caps heading over a block."""
    label = make_label(text.upper(), "eyebrow")
    # The stylesheet has no letter spacing.
    font = label.font()
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1)
    label.setFont(font)
    return label


def make_chip(state: str = "") -> QLabel:
    """A small rounded label colored by its "state" property."""
    chip = make_label("", "chip")
    chip.setProperty("state", state)
    # QLabel would add half an "x" each side to the stylesheet's padding.
    chip.setIndent(0)
    chip.setMinimumHeight(22)
    chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return chip


def make_dot(state: str = "") -> QFrame:
    """A small round mark in an answer state's color."""
    dot = QFrame()
    dot.setProperty("role", "dot")
    dot.setProperty("state", state)
    dot.setFixedSize(8, 8)
    return dot


def make_button(
    text: str,
    *,
    primary: bool = False,
    flat: bool = False,
    height: int = PILL_HEIGHT,
) -> QPushButton:
    button = QPushButton(text)
    # Outside a dialog Qt presses a focused button on Space only. GTK
    # presses it on Enter too.
    button.setAutoDefault(True)
    if primary:
        button.setProperty("role", "primary")
    if flat:
        button.setProperty("role", "flat")
        button.setFixedHeight(34)
        return button
    button.setProperty("shape", "pill")
    if height == START_HEIGHT:
        button.setProperty("large", "true")
    button.setFixedHeight(height)
    return button


def make_choice_box(
    items: Iterable[str], name: str, kind: type[QComboBox] | None = None,
) -> QComboBox:
    """A drop-down list of `items`, the first one picked."""
    box = (kind or ComboBox)()
    box.addItems(list(items))
    box.setAccessibleName(name)
    return box


def make_card(
    layout: QLayout,
    role: str = "card",
    margins: tuple[int, int, int, int] = (16, 14, 16, 14),
) -> QFrame:
    """A rounded surface around `layout`; role "tile" for a smaller one."""
    card = QFrame()
    card.setProperty("role", role)
    layout.setContentsMargins(*margins)
    card.setLayout(layout)
    return card


def make_bar(role: str = "thin") -> ThinBar:
    """A thin progress line: "thin", or "meter" for a lower one."""
    bar = ThinBar()
    bar.setProperty("role", role)
    bar.setFixedHeight(4 if role == "meter" else 6)
    return bar


def vbox(spacing: int = 0) -> QVBoxLayout:
    layout = QVBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    return layout


def hbox(spacing: int = 0) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    return layout


def clear_layout(layout: QLayout) -> None:
    """Remove and delete everything in `layout`."""
    while (item := layout.takeAt(0)) is not None:
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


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
    content: QWidget | QLayout,
    maximum: int,
    height: int | None = None,
) -> QBoxLayout:
    """Center `content` and cap its width, and its height when given, as
    Adw.Clamp does in GTK."""
    if isinstance(content, QLayout):
        holder = QWidget()
        holder.setLayout(content)
        content = holder
    content.setMaximumWidth(maximum)
    row = hbox()
    # The large stretch lets the content take every pixel up to `maximum`
    # before the side spacers get any.
    row.addStretch(1)
    row.addWidget(content, 1000)
    row.addStretch(1)
    if height is None:
        return row
    content.setMaximumHeight(height)
    column = vbox()
    column.addStretch(1)
    column.addLayout(row, 1000)
    column.addStretch(1)
    return column


class ScrollArea(QScrollArea):
    """A frameless area that scrolls its content up and down only."""

    def __init__(self, content: QLayout) -> None:
        super().__init__()
        # The area itself would be an invisible stop between the controls.
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        holder.setLayout(content)
        self.setWidget(holder)


def style_table(table: QTableView) -> None:
    """A read-only table drawn as libadwaita's data tables: no grid, no
    row numbers, roomy rows, titles left-aligned like the cells."""
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setShowGrid(False)
    table.setFrameShape(QFrame.Shape.NoFrame)
    rows = table.verticalHeader()
    rows.setVisible(False)
    rows.setDefaultSectionSize(TABLE_ROW_HEIGHT)
    header = table.horizontalHeader()
    header.setHighlightSections(False)
    header.setDefaultAlignment(
        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
    )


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


def fit_to_window(dialog: QDialog, preferred: QSize) -> None:
    """Size a dialog to `preferred`, kept inside the window it belongs to
    with DIALOG_MARGINS to spare, and never under DIALOG_MINIMUM."""
    parent = dialog.parentWidget()
    if parent is not None:
        preferred = preferred.boundedTo(parent.size() - DIALOG_MARGINS)
    fit_to_screen(dialog, preferred.expandedTo(DIALOG_MINIMUM))


def search_icon(color: str) -> QIcon:
    """A magnifying glass for a search field, in `color`."""
    scale = 2
    pixmap = QPixmap(16 * scale, 16 * scale)
    pixmap.setDevicePixelRatio(scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.drawEllipse(QPointF(6.5, 6.5), 4.5, 4.5)
    painter.drawLine(QPointF(10, 10), QPointF(13.5, 13.5))
    painter.end()
    return QIcon(pixmap)


def short_date(day: date) -> str:
    """"Oct 5". strftime's %-d is glibc only."""
    return f"{day:%b} {day.day}"


def long_date(day: date) -> str:
    """"Tuesday 6 October", as labels.TODAY_FORMAT spells it on Linux."""
    return f"{day:%A} {day.day} {day:%B}"


class ThinBar(QProgressBar):
    """A rounded progress line, painted here since the stylesheet can't
    round a chunk narrower than its radius.

    The fill is the accent, the late color in the "low" state and the right
    color for the role "score".
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextVisible(False)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed,
        )

    def paintEvent(self, event: QPaintEvent) -> None:
        theme = active_theme()
        rect = QRectF(self.rect())
        radius = rect.height() / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(theme.raised))
        painter.drawRoundedRect(rect, radius, radius)
        span = self.maximum() - self.minimum()
        share = (self.value() - self.minimum()) / span if span > 0 else 0.0
        if share > 0:
            fill = theme.accent_bg
            if self.property("state") == "low":
                fill = theme.late
            elif self.property("role") == "score":
                fill = theme.right
            done = QRectF(rect)
            done.setWidth(max(rect.height(), rect.width() * share))
            painter.setBrush(QColor(fill))
            painter.drawRoundedRect(done, radius, radius)
        painter.end()


class Switch(QAbstractButton):
    """An on/off switch, as Gtk.Switch draws it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(48, 28)

    def paintEvent(self, event: QPaintEvent) -> None:
        theme = active_theme()
        on = self.isChecked()
        track = QRectF(1, 1, self.width() - 2, self.height() - 2)
        radius = track.height() / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        painter.setPen(
            QPen(QColor(colors.blend(theme.accent_bg, theme.surface, 0.45)), 2)
            if self.hasFocus() else Qt.PenStyle.NoPen
        )
        painter.setBrush(QColor(theme.accent_bg if on else theme.divider))
        painter.drawRoundedRect(track, radius, radius)
        knob = track.height() - 6
        left = track.right() - 3 - knob if on else track.left() + 3
        painter.setPen(Qt.PenStyle.NoPen)
        thumb = theme.on_accent if on else theme.surface
        if not on and theme.dark:
            # The dark surface would vanish into the dark track.
            thumb = theme.text
        painter.setBrush(QColor(thumb))
        painter.drawEllipse(QRectF(left, track.top() + 3, knob, knob))
        painter.end()


class Segmented(QFrame):
    """Checkable buttons drawn as one pill strip, one of them checked."""

    def __init__(
        self,
        titles: dict[object, str],
        tooltips: dict[object, str] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "segmented")
        self.group = QButtonGroup(self)
        self.buttons: dict[object, QPushButton] = {}
        layout = hbox(0)
        layout.setContentsMargins(3, 3, 3, 3)
        for key, title in titles.items():
            button = QPushButton(title)
            button.setCheckable(True)
            if tooltips:
                button.setToolTip(tooltips[key])
            self.group.addButton(button)
            layout.addWidget(button, 1)
            self.buttons[key] = button
        self.setLayout(layout)
        self.setFixedHeight(36)

    @property
    def checked(self) -> object:
        for key, button in self.buttons.items():
            if button.isChecked():
                return key
        return next(iter(self.buttons))


class FlowLayout(QLayout):
    """Items left to right, wrapping onto more lines, like Gtk.FlowBox."""

    def __init__(self, spacing: int = 8, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int) -> QLayoutItem | None:
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._arrange(QRect(0, 0, width, 0), place=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._arrange(rect, place=True)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(
            margins.left() + margins.right(), margins.top() + margins.bottom(),
        )

    def _arrange(self, rect: QRect, *, place: bool) -> int:
        """Lay the items out in `rect`, or only measure; returns the height."""
        margins = self.contentsMargins()
        area = rect.adjusted(
            margins.left(), margins.top(), -margins.right(), -margins.bottom(),
        )
        hints = [item.sizeHint() for item in self._items]
        if not hints:
            return 0
        # Align the words down each column, up to eight across.
        for columns in range(min(8, len(hints)), 0, -1):
            widths = [
                max(size.width() for size in hints[i::columns])
                for i in range(columns)
            ]
            spare = area.width() - sum(widths) - self._gap * (columns - 1)
            if spare >= 0:
                break
        gap = self._gap + spare // columns
        y = area.y()
        for start in range(0, len(hints), columns):
            row = hints[start:start + columns]
            height = max(size.height() for size in row)
            if place:
                x = area.x()
                for column, hint in enumerate(row):
                    item = self._items[start + column]
                    item.setGeometry(QRect(x, y, hint.width(), height))
                    x += widths[column] + gap
            y += height + self._gap
        return y - self._gap - rect.y() + margins.bottom()


class ListCard(QFrame):
    """Rows in one rounded card with a line between each two, like a
    boxed list. Call update_lines() after showing or hiding a row."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", "list")
        self.rows: list[QFrame] = []
        self.setLayout(vbox())

    def add_row(
        self,
        layout: QLayout,
        margins: tuple[int, int, int, int] = (14, 8, 12, 8),
        row: QFrame | None = None,
    ) -> QFrame:
        row = row or QFrame()
        row.setProperty("role", "row")
        layout.setContentsMargins(*margins)
        row.setLayout(layout)
        self.layout().addWidget(row)
        self.rows.append(row)
        self.update_lines()
        return row

    def update_lines(self) -> None:
        first = True
        for row in self.rows:
            restyle(row, "first", "true" if first else "false")
            if not row.isHidden():
                first = False


class StatTile(QFrame):
    """A big number over a small name, in a tile; a smaller one when
    `compact`, which leaves Progress's chart the room."""

    def __init__(
        self, name: str, parent: QWidget | None = None, *,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setProperty("role", "tile")
        # Not "size": QWidget has a property of that name.
        self.setProperty("density", "compact" if compact else "")
        self.value_label = make_label("-", "stat-value")
        self.name_label = make_label(name, "caption")
        self.number_row = hbox(6)
        self.number_row.addWidget(self.value_label)
        self.number_row.addStretch(1)
        self.body = QVBoxLayout(self)
        padding = 8 if compact else 12
        self.body.setContentsMargins(14, padding, 14, padding)
        self.body.setSpacing(2)
        self.body.addLayout(self.number_row)
        self.body.addWidget(self.name_label)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


class StatGrid(QWidget):
    """Stat tiles side by side, wrapping onto more rows when narrow.

    Laid out again on each resize into as few, evenly filled rows as fit,
    like the FlowBox the GTK version uses.
    """

    SPACING = 12

    def __init__(
        self,
        names: dict[str, str],
        parent: QWidget | None = None,
        *,
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.tiles = {
            key: StatTile(name, compact=compact) for key, name in names.items()
        }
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


class ComboBox(QComboBox):
    """A drop-down with libadwaita's thin chevron, which the stylesheet
    can only draw from an image file."""

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        theme = active_theme()
        rect = QRectF(self.rect())
        center = QPointF(rect.right() - 16, rect.center().y() + 0.5)
        color = theme.text
        if not self.isEnabled():
            color = colors.blend(theme.muted, theme.surface, 0.35)
        pen = QPen(QColor(color), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(pen)
        painter.drawPolyline([
            center + QPointF(-4, -2), center + QPointF(0, 2),
            center + QPointF(4, -2),
        ])
        painter.end()


class FittedComboBox(ComboBox):
    """A drop-down as wide as the item picked, as Gtk.DropDown is. Its
    list still shows every item in full."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.currentIndexChanged.connect(self.updateGeometry)

    def sizeHint(self) -> QSize:
        # Qt sizes the box to its longest item.
        hint = super().sizeHint()
        metrics = self.fontMetrics()
        longest = max(
            (metrics.horizontalAdvance(self.itemText(index))
             for index in range(self.count())),
            default=0,
        )
        current = metrics.horizontalAdvance(self.currentText())
        return QSize(hint.width() - longest + current, hint.height())

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def showPopup(self) -> None:
        view = self.view()
        view.setMinimumWidth(view.sizeHintForColumn(0) + 2 * view.frameWidth())
        super().showPopup()


class QuietComboBox(ComboBox):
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


class GroupRow(QFrame):
    """A word group's row: a click anywhere on it toggles its check."""

    def __init__(self, check: QCheckBox, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._check = check

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self._check.toggle()
        super().mouseReleaseEvent(event)


# ----------------------------------------------------------------------
# Start screen
# ----------------------------------------------------------------------


class StartPage(QWidget):
    """Today's numbers on the left, the session's settings on the right."""

    start_requested = Signal()

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._overview: Overview | None = None
        self._word_rows: list[WordRow] | None = None
        self._narrow: bool | None = None
        self._scope_timer = QTimer(self)
        self._scope_timer.setSingleShot(True)
        self._scope_timer.setInterval(SCOPE_DELAY)
        self._scope_timer.timeout.connect(self._range_settled)

        self.side = self._build_side()
        self.options = self._build_options(ctx.settings)
        self._columns = hbox(24)
        self._columns.addWidget(self.side)
        self._columns.addWidget(self.options)
        self._block = QWidget()
        self._block.setLayout(self._columns)
        self._center = clamp(self._block, PAGE_WIDTH)
        self.scroller = ScrollArea(self._center)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.scroller)
        self._set_narrow(False)

        self.mode_buttons[ctx.settings.mode].setChecked(True)
        self._update_mode()

    def _build_side(self) -> QWidget:
        """The date, the day's numbers, recent sessions and Start."""
        self.date_label = make_eyebrow("")
        self.date_label.setIndent(4)
        self.stats: dict[str, HeroNumber | StatTile] = {}

        numbers = hbox(12)
        for key in ("due", "new"):
            self.stats[key] = HeroNumber(labels.START_STATS[key])
            numbers.addWidget(self.stats[key], 1)
        self.next_label = make_label("", "strong", wrap=True)
        divider = QFrame()
        divider.setProperty("role", "divider")
        divider.setFixedHeight(1)
        hero_layout = vbox()
        hero_layout.addLayout(numbers)
        hero_layout.addSpacing(14)
        hero_layout.addWidget(divider)
        hero_layout.addSpacing(12)
        hero_layout.addWidget(self.next_label)
        hero = make_card(hero_layout, margins=(22, 20, 22, 20))

        studied = self.stats["studied"] = StatTile(labels.START_STATS["studied"])
        self.studied_total = make_label("", "fraction")
        studied.number_row.insertWidget(
            1, self.studied_total, 0, Qt.AlignmentFlag.AlignBottom,
        )
        self.studied_bar = make_bar("meter")
        studied.body.addSpacing(8)
        studied.body.addWidget(self.studied_bar)
        accuracy = self.stats["accuracy"] = StatTile(
            labels.START_STATS["accuracy"],
        )
        self.mastered_label = make_label("", "caption")
        accuracy.body.addWidget(self.mastered_label)
        tiles = hbox(12)
        tiles.addWidget(studied, 1)
        tiles.addWidget(accuracy, 1)

        self.recent_rows = vbox()
        recent_layout = vbox(6)
        recent_layout.addWidget(make_eyebrow(labels.RECENT_TITLE))
        recent_layout.addLayout(self.recent_rows)

        self.start_button = make_button(
            "Start", primary=True, height=START_HEIGHT,
        )
        self.start_button.clicked.connect(self.start_requested)

        side = QWidget()
        layout = vbox(12)
        layout.addWidget(self.date_label)
        layout.addWidget(hero)
        layout.addLayout(tiles)
        layout.addWidget(make_card(recent_layout))
        layout.addSpacing(4)
        layout.addWidget(self.start_button)
        side.setLayout(layout)
        return side

    def _build_options(self, settings: Settings) -> QWidget:
        """Mode, length, timer and the word groups or the mode's scope."""
        self.mode_strip = Segmented(labels.MODE_TITLES, labels.MODE_CHOICES)
        self.mode_strip.setObjectName("mode")
        self.mode_buttons: dict[Mode, QPushButton] = self.mode_strip.buttons
        for button in self.mode_buttons.values():
            button.toggled.connect(self._mode_toggled)
        self.mode_hint = make_label("", "caption", wrap=True)

        self.settings_card = ListCard()
        self.length_spin = QuietSpinBox()
        self.length_spin.setRange(MIN_LENGTH, MAX_LENGTH)
        self.length_spin.setValue(settings.length)
        self.length_spin.setAccessibleName(labels.LENGTH)
        self.length_spin.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons,
        )
        self.length_spin.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        digit = self.length_spin.fontMetrics().horizontalAdvance("0")
        self.length_spin.setFixedWidth(digit * 3 + 12)
        self.length_down = self._round_button(MINUS_SIGN, -1)
        self.length_up = self._round_button("+", 1)
        self.length_spin.valueChanged.connect(self._length_changed)
        self.length_label = QLabel(labels.LENGTH)
        self.length_label.setBuddy(self.length_spin)
        length = hbox(10)
        length.addWidget(self.length_label, 1)
        length.addWidget(self.length_spin)
        length.addSpacing(2)
        length.addWidget(self.length_down)
        length.addWidget(self.length_up)
        self.length_row = self.settings_card.add_row(length)
        self.length_row.setMinimumHeight(ROW_HEIGHT)

        words = self._ctx.words
        self.from_edit = self._range_edit(str(settings.range_start), "From")
        self.to_edit = self._range_edit(str(settings.range_end), "To")
        self.from_label = QLabel(labels.RANGE_FROM)
        self.from_label.setBuddy(self.from_edit)
        self.to_label = QLabel(labels.RANGE_TO)
        self.to_label.setBuddy(self.to_edit)
        self.range_hint = make_label(labels.range_hint(words), "caption", wrap=True)
        range_text = vbox(1)
        range_text.addWidget(QLabel(labels.RANGE_TITLE))
        range_text.addWidget(self.range_hint)
        range_layout = hbox(8)
        range_layout.addLayout(range_text, 1)
        for widget in (
            self.from_label, self.from_edit, self.to_label, self.to_edit,
        ):
            range_layout.addWidget(widget)
        self.range_row = self.settings_card.add_row(range_layout)
        self.range_row.setMinimumHeight(ROW_HEIGHT)

        self._timer_levels = tuple(labels.TIMER_LEVELS)
        self.timer_check = Switch()
        self.timer_check.setAccessibleName(labels.TIMER_TITLE)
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
        timer_text = vbox(1)
        timer_text.addWidget(QLabel(labels.TIMER_TITLE))
        timer_text.addWidget(make_label(labels.TIMER_HINT, "caption", wrap=True))
        timer_layout = hbox(10)
        timer_layout.addLayout(timer_text, 1)
        timer_layout.addWidget(self.timer_box)
        timer_layout.addWidget(self.timer_check)
        self.timer_row = self.settings_card.add_row(timer_layout)
        self.timer_row.setMinimumHeight(ROW_HEIGHT)

        self.category_boxes: dict[int, QCheckBox] = {}
        self.category_ranks: dict[int, QLabel] = {}
        self.category_counts: dict[int, QLabel] = {}
        self.category_meters: dict[int, ThinBar] = {}
        self.categories_card = ListCard()
        for number in words.categories:
            self._add_group_row(number, number in settings.categories)
        self.groups = QWidget()
        groups_layout = vbox(8)
        groups_layout.addWidget(make_eyebrow(labels.NEW_WORDS_FROM))
        groups_layout.addWidget(self.categories_card, 1)
        self.groups.setLayout(groups_layout)

        self.scope_title = make_eyebrow("")
        self.scope_rows = vbox(8)
        scope_layout = vbox(12)
        scope_layout.addWidget(self.scope_title)
        scope_layout.addLayout(self.scope_rows, 1)
        self.scope_card = make_card(scope_layout, margins=(18, 16, 18, 16))

        options = QWidget()
        layout = vbox(12)
        layout.addWidget(make_eyebrow(labels.MODE_HEADING))
        layout.addWidget(self.mode_strip)
        layout.addWidget(self.mode_hint)
        layout.addSpacing(4)
        layout.addWidget(self.settings_card)
        layout.addWidget(self.groups, 1)
        layout.addWidget(self.scope_card, 1)
        options.setLayout(layout)
        return options

    def _round_button(self, text: str, step: int) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setProperty("role", "round")
        button.setFixedSize(30, 30)
        button.setAutoRepeat(True)
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.clicked.connect(lambda: self.length_spin.stepBy(step))
        return button

    def _add_group_row(self, number: int, checked: bool) -> None:
        """A word group: its check, ranks, new count and a started meter."""
        box = QCheckBox(CATEGORY_NAMES.get(number, f"Group {number}"))
        box.setChecked(checked)
        box.toggled.connect(self._update_next)
        ranks = make_label("", "caption")
        count = make_label("", "count")
        count.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        count.setMinimumWidth(count.fontMetrics().horizontalAdvance("000 new"))
        meter = make_bar("meter")
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(4)
        grid.addWidget(box, 0, 0)
        grid.addWidget(ranks, 0, 1)
        grid.addWidget(count, 0, 2)
        meter_row = hbox()
        meter_row.addSpacing(26)
        meter_row.addWidget(meter)
        grid.addLayout(meter_row, 1, 0, 1, 3)
        grid.setColumnStretch(0, 1)
        row = self.categories_card.add_row(grid, (14, 7, 16, 8), GroupRow(box))
        # Five rows end level with the Start button, as in the GTK version.
        row.setMinimumHeight(GROUP_ROW_HEIGHT)
        self.category_boxes[number] = box
        self.category_ranks[number] = ranks
        self.category_counts[number] = count
        self.category_meters[number] = meter

    def _range_edit(self, text: str, name: str) -> QLineEdit:
        edit = QLineEdit(text)
        edit.setAccessibleName(name)
        edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        edit.setMaxLength(8)
        digit = edit.fontMetrics().horizontalAdvance("0")
        edit.setFixedWidth(digit * 5 + 24)
        edit.returnPressed.connect(self.start_requested)
        edit.textChanged.connect(self._scope_timer.start)
        return edit

    # Layout

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._set_narrow(event.size().width() < NARROW_WIDTH)

    def _set_narrow(self, narrow: bool) -> None:
        """Two columns, or one that scrolls as a whole in a narrow window."""
        if narrow == self._narrow:
            return
        self._narrow = narrow
        if narrow:
            self._columns.setDirection(QBoxLayout.Direction.TopToBottom)
            self._columns.setContentsMargins(12, 20, 12, 20)
            self._center.setAlignment(self._block, Qt.AlignmentFlag.AlignTop)
            self.side.setMinimumWidth(0)
            self.side.setMaximumWidth(WIDGET_SIZE_MAX)
        else:
            self._columns.setDirection(QBoxLayout.Direction.LeftToRight)
            # Centering keeps the block clear of the edges. The margin only
            # shows in a window too short for it, before the page scrolls.
            self._columns.setContentsMargins(24, 8, 24, 8)
            self._center.setAlignment(self._block, Qt.AlignmentFlag.AlignVCenter)
            self.side.setFixedWidth(SIDE_WIDTH)
        self._fit_recent()

    def _fit_recent(self) -> None:
        """Level Start with the last option, or keep a short history on top."""
        last = self.recent_rows.itemAt(RECENT_ROWS - 1)
        full = last is not None and not self._narrow
        if last is not None:
            last.widget().setVisible(full)
        edge = (
            Qt.AlignmentFlag.AlignBottom if full else Qt.AlignmentFlag.AlignTop
        )
        self._columns.setAlignment(self.side, edge)

    # State

    @property
    def mode(self) -> Mode:
        return self.mode_strip.checked

    def _mode_toggled(self, checked: bool) -> None:
        # The button let go reports a toggle too.
        if checked:
            self._update_mode()

    def _update_mode(self) -> None:
        """Show the controls the chosen mode uses and hide the rest."""
        mode = self.mode
        self.mode_hint.setText(labels.mode_hint(
            mode, self._overview, self._ctx.settings.new_per_day,
        ))
        self.length_row.setVisible(mode is not Mode.RANGE)
        self.range_row.setVisible(mode is Mode.RANGE)
        self.settings_card.update_lines()
        self.groups.setVisible(mode is Mode.SRS)
        self.scope_card.setVisible(mode is not Mode.SRS)
        self._update_next()
        self._update_scope()

    def _length_changed(self, value: int) -> None:
        self.length_down.setEnabled(value > MIN_LENGTH)
        self.length_up.setEnabled(value < MAX_LENGTH)
        self._update_next()

    def _range_settled(self) -> None:
        self._update_next()
        self._update_scope()

    def _range_bounds(self) -> tuple[int, int] | None:
        words = self._ctx.words
        try:
            start = int(unicodedata.normalize("NFKC", self.from_edit.text()))
            end = int(unicodedata.normalize("NFKC", self.to_edit.text()))
        except ValueError:
            return None
        if not words.first_id <= start <= end <= words.last_id:
            return None
        return start, end

    def _update_next(self) -> None:
        overview = self._overview
        new_left = 0
        if overview is not None:
            new_left = sum(
                info.new for info in overview.categories
                if info.number in self.category_boxes
                and self.category_boxes[info.number].isChecked()
            )
        bounds = self._range_bounds()
        self.next_label.setText(labels.next_session_text(
            self.mode, overview, self.length_spin.value(), new_left,
            None if bounds is None else bounds[1] - bounds[0] + 1,
        ))

    def _scope_line(self, *widgets: QWidget, stretch_at: int = 1) -> None:
        line = hbox(12)
        for index, widget in enumerate(widgets):
            line.addWidget(widget, int(index == stretch_at))
        self.scope_rows.addLayout(line)

    def _update_scope(self) -> None:
        """Fill the scope card: what Word range or Difficult words covers."""
        mode = self.mode
        rows = self._word_rows
        if mode is Mode.SRS:
            return
        clear_layout(self.scope_rows)
        if rows is None:
            self.scope_title.setText(labels.MODE_TITLES[mode].upper())
            return
        if mode is Mode.RANGE:
            bounds = self._range_bounds()
            if bounds is None:
                self.scope_title.setText(labels.RANGE_TITLE.upper())
                self.scope_rows.addWidget(make_label(
                    labels.range_hint(self._ctx.words), "muted", wrap=True,
                ))
                return
            start, end = bounds
            chosen = [row for row in rows if start <= row.word.id <= end]
            self.scope_title.setText(
                f"{labels.RANGE_TITLE} {start}-{end}  ·  "
                f"{labels.plural(len(chosen), 'word')}".upper(),
            )
            counts = dict.fromkeys(Status, 0)
            for row in chosen:
                counts[row.status] += 1
            for status, name in labels.STATUS_NAMES.items():
                chip = make_chip(status.value)
                chip.setText(name)
                self._scope_line(
                    chip, QWidget(), make_label(str(counts[status]), "count"),
                )
            return
        hard = difficult_rows(rows)
        self.scope_title.setText(
            f"{labels.MODE_TITLES[Mode.DIFFICULT]}  ·  {len(hard)}".upper(),
        )
        if not hard:
            self.scope_rows.addWidget(
                make_label(labels.NO_DIFFICULT_WORDS, "muted"),
            )
            return
        for row in hard[:SCOPE_ROWS]:
            japanese = make_label(row.word.japanese, "jp")
            japanese.setMinimumWidth(
                japanese.fontMetrics().horizontalAdvance("漢字漢字"),
            )
            self._scope_line(
                japanese,
                make_label(row.word.english, "muted"),
                make_label(labels.percent_text(row.percent), "miss"),
            )

    def _show_recent(self, records: list[SessionRecord]) -> None:
        """The last few finished sessions, newest first."""
        clear_layout(self.recent_rows)
        if not records:
            empty = make_label(labels.NO_SESSIONS, "muted")
            empty.setMinimumHeight(30)
            self.recent_rows.addWidget(empty)
        for record in reversed(records[-RECENT_ROWS:]):
            day = make_label(short_date(record.finished), "caption")
            day.setMinimumWidth(day.fontMetrics().horizontalAdvance("Oct 30") + 6)
            line = hbox(12)
            line.addWidget(day)
            line.addWidget(QLabel(record.mode_label), 1)
            line.addWidget(make_label(labels.percent_text(record.percent), "count"))
            holder = QWidget()
            holder.setMinimumHeight(30)
            holder.setLayout(line)
            self.recent_rows.addWidget(holder)
        self._fit_recent()

    def refresh(self) -> None:
        """Reload the numbers. The form keeps whatever the learner chose.

        Raises StoreError if they can't be read; the numbers then show "-"
        rather than zeros, which would look like lost progress.
        """
        self.date_label.setText(long_date(self._ctx.today()).upper())
        try:
            overview = self._ctx.overview()
            rows = self._ctx.word_rows()
            records = self._ctx.history()
        except Exception:
            self._overview = None
            self._word_rows = None
            for tile in self.stats.values():
                tile.set_value("-")
            for count in self.category_counts.values():
                count.setText("-")
            self.studied_total.clear()
            self.mastered_label.clear()
            self._update_mode()
            raise
        self._overview, self._word_rows = overview, rows
        values = labels.overview_values(overview)
        for key, tile in self.stats.items():
            tile.set_value(values[key])
        total = len(rows)
        self.studied_total.setText(f"/ {total}")
        self.studied_bar.setRange(0, max(total, 1))
        self.studied_bar.setValue(overview.studied)
        self.mastered_label.setText(labels.mastered_text(overview.mastered))
        self._show_recent(records)
        for info in overview.categories:
            if info.number not in self.category_boxes:
                continue
            self.category_boxes[info.number].setText(info.name)
            self.category_ranks[info.number].setText(f"{info.first}-{info.last}")
            self.category_counts[info.number].setText(labels.new_count(info))
            meter = self.category_meters[info.number]
            size = info.last - info.first + 1
            meter.setRange(0, max(size, 1))
            meter.setValue(size - info.new)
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


class HeroNumber(QWidget):
    """A large accent number over its caption, in the start page's hero."""

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.value_label = make_label("-", "hero-number")
        self.name_label = make_label(name, "caption")
        layout = vbox()
        layout.addWidget(self.value_label)
        layout.addWidget(self.name_label)
        self.setLayout(layout)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


# ----------------------------------------------------------------------
# Study screen
# ----------------------------------------------------------------------


class AnswerLabel(QLabel):
    """Wrap even an unbroken answer and elide it on the last line."""

    def __init__(self) -> None:
        super().__init__()
        self.setProperty("role", "typed")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.setAlignment(Qt.AlignmentFlag.AlignTop)

    def minimumSizeHint(self) -> QSize:
        return QSize(1, self.fontMetrics().height())

    def set_answer(self, text: str, lines: int) -> None:
        self.setText(text)
        line_height = self.fontMetrics().boundingRect(
            QRect(), Qt.TextFlag.TextSingleLine, "あ",
        ).height()
        self.setMaximumHeight(lines * line_height)
        self.setToolTip("")

    def _wrapped(self, width: int) -> QTextLayout:
        """The answer broken into lines, the same for measuring and painting."""
        layout = QTextLayout(self.text(), self.font())
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        while (line := layout.createLine()).isValid():
            line.setLineWidth(width)
        layout.endLayout()
        return layout

    def heightForWidth(self, width: int) -> int:
        layout = self._wrapped(width)
        height = sum(
            layout.lineAt(index).height() for index in range(layout.lineCount())
        )
        return min(math.ceil(height), self.maximumHeight())

    def paintEvent(self, event: QPaintEvent) -> None:
        layout = self._wrapped(self.width())
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        elided = False
        y = 0.0
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            if y + 2 * line.height() > self.height() + 1:
                tail = self.text()[line.textStart():]
                text = self.fontMetrics().elidedText(
                    tail, Qt.TextElideMode.ElideRight, self.width(),
                )
                painter.drawText(QPointF(0, y + line.ascent()), text)
                elided = text != tail
                break
            line.draw(painter, QPointF(0, y))
            y += line.height()
        painter.end()
        self.setToolTip(self.text() if elided else "")


class StudyPage(QWidget):
    """The answer card on top; the previous word and this session's tally
    side by side under it."""

    answered = Signal()
    finished = Signal(object)
    stopped_empty = Signal()
    failed = Signal(object)

    def __init__(self, ctx: AppContext, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self.session: Session | None = None
        self.countdown: Countdown | None = None
        # Every answer of the running session, for the bubbles and review.
        self.results: list[AnswerResult] = []
        self._paused = False

        self.count_label = make_label("", "strong")
        self.progress_bar = make_bar()
        self.mistakes_label = make_label("", "muted")
        strip = hbox(16)
        strip.addWidget(self.count_label)
        strip.addWidget(self.progress_bar, 1)
        strip.addWidget(self.mistakes_label)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(50)
        self._tick_timer.timeout.connect(self.tick)
        self.finished.connect(self.stop_timer)
        self.stopped_empty.connect(self.stop_timer)

        self.feedback_card = self._build_feedback()
        self.session_card = self._build_session()
        self.band = hbox(16)
        # Three fifths and two fifths, the two cards always level.
        self.band.addWidget(self.feedback_card, 3)
        self.band.addWidget(self.session_card, 2)

        column = vbox(12)
        column.addLayout(strip)
        column.addWidget(self._build_stage(), 1)
        column.addLayout(self.band)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # Scrolls rather than squeezing the cards in a short window.
        self._content = QWidget()
        self._content.setLayout(column)
        self.scroller = ScrollArea(
            clamp(self._content, PAGE_WIDTH, PAGE_HEIGHT),
        )
        layout.addWidget(self.scroller)

    def _build_stage(self) -> QFrame:
        """The prompt, the answer field and its buttons, centered in a card."""
        self.prompt_label = make_label("", "prompt", wrap=True, center=True)
        hint = make_label(labels.PROMPT_HINT, "prompt-hint", wrap=True, center=True)
        # A centered QLineEdit hides its placeholder while focused, so the
        # hint lives in its own label.
        self.answer_edit = QLineEdit()
        self.answer_edit.setObjectName("answer")
        self.answer_edit.setAccessibleName("Answer")
        self.answer_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.answer_edit.setMaxLength(labels.MAX_ANSWER_LENGTH)
        self.answer_edit.setFixedHeight(56)
        self.answer_edit.returnPressed.connect(self.submit)
        # Drains over each word's time in a timed session.
        self.timer_bar = make_bar()
        self.timer_bar.setObjectName("timer")
        self.timer_bar.setAccessibleName(labels.TIMER_TITLE)
        self.timer_bar.setRange(0, 1000)
        self.timer_bar.hide()
        field = vbox(8)
        field.addWidget(self.answer_edit)
        field.addWidget(self.timer_bar)

        self.stop_button = make_button("Stop")
        self.submit_button = make_button("Submit", primary=True)
        self.stop_button.clicked.connect(self.stop)
        self.submit_button.clicked.connect(self.submit)
        buttons = hbox(12)
        buttons.addStretch(1)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.submit_button)
        buttons.addStretch(1)

        column = vbox(10)
        column.addStretch(1)
        column.addWidget(self.prompt_label)
        column.addWidget(hint)
        column.addSpacing(4)
        column.addLayout(clamp(field, ANSWER_WIDTH))
        column.addSpacing(2)
        column.addLayout(buttons)
        column.addStretch(1)
        stage = make_card(column, margins=(32, 10, 32, 10))
        stage.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding,
        )
        return stage

    def _build_feedback(self) -> QFrame:
        """The previous word beside the learner's answer."""
        self.verdict_label = make_chip()
        self.verdict_label.setObjectName("verdict")
        # The head keeps its height while the chip is hidden.
        policy = self.verdict_label.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.verdict_label.setSizePolicy(policy)
        self.verdict_label.hide()
        head = hbox(8)
        head.addWidget(make_eyebrow(labels.PREVIOUS_WORD), 1)
        head.addWidget(self.verdict_label)

        placeholder = make_label(
            labels.SIDE_PLACEHOLDER, "muted", wrap=True, center=True,
        )
        self.previous_label = make_label("", "previous", wrap=True)
        self.expected_label = make_label("", "jp-display", wrap=True)
        self.expected_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.kana_label = make_label("", "kana", wrap=True)
        self.note_label = make_label("", "muted", wrap=True)
        self.answer_label = AnswerLabel()
        self.also_label = AnswerLabel()
        self.feedback_values = {
            "prompt": self.previous_label,
            "expected": self.expected_label,
            "kana": self.kana_label,
            "answer": self.answer_label,
            "also": self.also_label,
        }
        self.feedback_captions = {
            key: make_label(text, "caption")
            for key, text in labels.FEEDBACK_ROWS
        }
        word = QGridLayout()
        word.setHorizontalSpacing(12)
        word.setVerticalSpacing(6)
        word.setColumnStretch(1, 1)
        for row, key in enumerate(("prompt", "expected", "kana")):
            word.addWidget(self.feedback_captions[key], row, 0)
            word.addWidget(self.feedback_values[key], row, 1)
        word.addWidget(self.note_label, 3, 0, 1, 2)

        typed = vbox(2)
        typed.setContentsMargins(16, 6, 0, 0)
        self.feedback_captions["also"].setContentsMargins(0, 8, 0, 0)
        for key in ("answer", "also"):
            typed.addWidget(self.feedback_captions[key])
            typed.addWidget(self.feedback_values[key])
        typed.addStretch(1)

        body = hbox()
        body.addLayout(word, 2)
        body.addLayout(typed, 1)
        details = QWidget()
        details.setLayout(body)
        self.side_stack = QStackedWidget()
        self.side_stack.addWidget(placeholder)
        self.side_stack.addWidget(details)

        layout = vbox(6)
        layout.addLayout(head)
        layout.addWidget(self.side_stack, 1)
        return make_card(layout, margins=(20, 16, 20, 16))

    def _build_session(self) -> QFrame:
        """Counts and a bubble for each word or run of words."""
        head = hbox(8)
        head.addWidget(make_eyebrow(labels.THIS_SESSION), 1)
        self.words_left = make_label("", "caption")
        self.words_left.setMinimumHeight(22)
        head.addWidget(self.words_left)

        counts = hbox(8)
        self.session_counts: dict[str, QLabel] = {}
        for key, caption in labels.SESSION_COUNTS:
            value = make_label("0", "session-number")
            value.setProperty(
                "state", {"right": "correct", "missed": "wrong"}.get(key, key),
            )
            name = make_label(caption, "caption")
            cell = hbox(6)
            cell.addWidget(value, 0, Qt.AlignmentFlag.AlignBaseline)
            cell.addWidget(name, 0, Qt.AlignmentFlag.AlignBaseline)
            cell.addStretch(1)
            counts.addLayout(cell, 1)
            self.session_counts[key] = value
        self.session_map = QGridLayout()
        self.session_map.setContentsMargins(0, 0, 0, 0)
        self.session_map.setHorizontalSpacing(0)
        self.session_map.setVerticalSpacing(10)
        self.map_holder = QWidget()
        self.map_holder.setLayout(self.session_map)
        self.map_holder.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed,
        )
        self.bubbles: list[QFrame] = []

        layout = vbox(10)
        layout.addLayout(head)
        layout.addLayout(counts)
        layout.addStretch(1)
        layout.addLayout(clamp(self.map_holder, BUBBLES_PER_ROW * BUBBLE_PITCH))
        layout.addStretch(1)
        return make_card(layout, margins=(20, 16, 20, 16))

    def _build_session_map(self, session: Session) -> None:
        clear_layout(self.session_map)
        self.bubbles.clear()
        count = len(labels.session_slots([], session.total))
        columns = min(count, BUBBLES_PER_ROW)
        self.map_holder.setMaximumWidth(columns * BUBBLE_PITCH)
        for index in range(count):
            bubble = QFrame()
            bubble.setProperty("role", "bubble")
            bubble.setFixedSize(22, 22)
            row, column = divmod(index, columns)
            self.session_map.addWidget(
                bubble, row, column, Qt.AlignmentFlag.AlignCenter,
            )
            self.bubbles.append(bubble)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        width = event.size().width()
        narrow = width < NARROW_WIDTH
        self._content.setMaximumHeight(
            WIDGET_SIZE_MAX if narrow else PAGE_HEIGHT,
        )
        margin = 12 if narrow else 24
        self._content.layout().setContentsMargins(margin, 16, margin, 24)
        self.band.setDirection(
            QBoxLayout.Direction.TopToBottom if narrow
            else QBoxLayout.Direction.LeftToRight
        )
        self.band.setSpacing(12 if narrow else 16)

        # Leave room for the longest spelling before the first answer.
        # The card adds 42 px across and 62 px for the head and padding.
        available = min(width, PAGE_WIDTH) - 2 * margin
        card = available if narrow else (available - 16) * 3 // 5
        body = card - 42
        height = 172
        if body < 320:
            height = 328
        elif body < 380:
            height = 280
        elif body < 448:
            height = 232
        elif body < 510:
            height = 196
        for widget in (self.feedback_card, self.session_card):
            widget.setFixedHeight(height + 62)

    def begin(self, session: Session) -> None:
        self.session = session
        self.results = []
        self.progress_bar.setRange(0, max(session.total, 1))
        self.answer_edit.clear()
        self._clear_feedback()
        self._build_session_map(session)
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
        """Mark the feedback with "idle" or a labels.answer_state()."""
        for widget in (self.verdict_label, self.answer_label):
            restyle(widget, "state", state)

    def _clear_feedback(self) -> None:
        self._set_state("idle")
        self.verdict_label.hide()
        self.side_stack.setCurrentIndex(0)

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
        for key, count in labels.session_counts(session).items():
            self.session_counts[key].setText(str(count))
        self.words_left.setText(f"{session.total - session.done} left")
        states = labels.session_slots(self.results, session.total)
        for bubble, state in zip(self.bubbles, states, strict=True):
            restyle(bubble, "state", state or "")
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
            # history row can fail once the last word is in, and that answer
            # counted.
            if isinstance(error, HistoryNotSaved):
                self.answer_edit.clear()
                self._show_feedback(error.result)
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
        self.results.append(result)
        state = labels.answer_state(result)
        self._set_state(state)
        self.verdict_label.setText(labels.VERDICT_CHIPS[state])
        self.verdict_label.show()
        self.previous_label.setText(result.word.english)

        shown, others = labels.feedback_words(self._ctx.words, result)
        spelling = shown.japanese if shown else ""
        reading = shown.kana if shown and shown.kana != spelling else ""
        for key, text in (("expected", spelling), ("kana", reading)):
            self.feedback_values[key].setText(text)
            self.feedback_captions[key].setText(
                labels.japanese_caption(text) if text else "",
            )
            self._show_row(key, bool(text))
        self.note_label.setText(labels.verdict(result))
        self.note_label.setVisible(shown is None)
        self.answer_label.set_answer(
            labels.answer_text(result), 2 if others else 5,
        )
        self.also_label.set_answer(", ".join(others), 2)
        self._show_row("also", bool(others))
        self.side_stack.setCurrentIndex(1)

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


class ResultScroller(ScrollArea):
    """Give a short list its natural height and let Tab reach a long one."""

    def __init__(self, content: QLayout) -> None:
        super().__init__(content)
        self.setProperty("role", "review")
        self.verticalScrollBar().rangeChanged.connect(self._range_changed)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum,
        )

    def sizeHint(self) -> QSize:
        holder = self.widget()
        width = self.maximumViewportSize().width()
        height = holder.heightForWidth(width)
        if height < 0:
            height = holder.sizeHint().height()
        return QSize(0, height + 2 * self.frameWidth())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, min(64, self.sizeHint().height()))

    def _range_changed(self, low: int, high: int) -> None:
        self.setFocusPolicy(
            Qt.FocusPolicy.StrongFocus if high > low else Qt.FocusPolicy.NoFocus,
        )

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.updateGeometry()


class ResultsPage(QWidget):
    """The score and Continue beside two independently scrollable lists."""

    continue_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # Takes the focus when shown, so the Enter that finished the session
        # can't press Continue a moment later.
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._narrow: bool | None = None
        self.names: dict[str, QLabel] = {}
        self.values: dict[str, QLabel] = {}

        self.side = self._build_score()
        self._panes = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._panes.setSpacing(24)
        self._panes.addWidget(self.side)
        self._panes.addWidget(self._build_details(), 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._content = QWidget()
        self._content.setLayout(self._panes)
        self.scroller = ScrollArea(
            clamp(self._content, PAGE_WIDTH, PAGE_HEIGHT),
        )
        layout.addWidget(self.scroller)
        self._set_narrow(False)

    def _build_score(self) -> QFrame:
        self.title_label = make_eyebrow("")
        # Upper case drawn, not typed, so the text stays the plain title.
        font = self.title_label.font()
        font.setCapitalization(QFont.Capitalization.AllUppercase)
        self.title_label.setFont(font)
        percent = self.values["percent"] = make_label("", "score")
        self.names["percent"] = make_label(labels.PERCENT_CAPTION, "muted")
        self.score_bar = make_bar("score")
        self.score_bar.setRange(0, 100)
        self.subtitle_label = make_label("", wrap=True)
        self.mode_label = make_label("", "caption", wrap=True)
        self.continue_button = make_button(
            "Continue", primary=True, height=START_HEIGHT,
        )
        self.continue_button.clicked.connect(self.continue_requested)

        score = vbox(4)
        score.addWidget(self.title_label)
        score.addSpacing(12)
        score.addWidget(percent)
        score.addWidget(self.names["percent"])
        score.addSpacing(14)
        score.addWidget(self.score_bar)
        self.subtitle_label.setContentsMargins(0, 18, 0, 0)
        score.addWidget(self.subtitle_label)
        self.mode_label.setContentsMargins(0, 4, 0, 0)
        score.addWidget(self.mode_label)

        words, answers = hbox(10), hbox(10)
        self.tiles: dict[str, StatTile] = {}
        for key, name in labels.RESULT_ROWS:
            if key == "percent":
                continue
            tile = self.tiles[key] = StatTile(name)
            tile.setProperty("role", "result-tile")
            tile.body.setContentsMargins(10, 8, 10, 8)
            self.names[key] = tile.name_label
            self.values[key] = tile.value_label
            row = words if key in ("words", "first_try") else answers
            row.addWidget(tile, 1)
        tiles = vbox(10)
        tiles.setContentsMargins(0, 12, 0, 4)
        tiles.addLayout(words)
        tiles.addLayout(answers)
        score.addStretch(1)
        score.addLayout(tiles)
        score.addStretch(1)
        self.score_scroller = ResultScroller(score)
        self.score_scroller.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred,
        )
        layout = vbox(12)
        layout.addWidget(self.score_scroller, 1)
        layout.addWidget(self.continue_button)
        return make_card(layout, margins=(22, 20, 22, 20))

    def _build_details(self) -> QFrame:
        self.missed_rows = vbox()
        self.missed_scroller = ResultScroller(self.missed_rows)
        self.pills = FlowLayout()
        self.pills.setContentsMargins(0, 0, 8, 0)
        self.session_scroller = ResultScroller(self.pills)
        layout = vbox(8)
        layout.addSpacing(2)
        layout.addWidget(make_eyebrow(labels.MISSED_TITLE))
        layout.addWidget(self.missed_scroller, 1)
        layout.addSpacing(14)
        layout.addWidget(make_eyebrow(labels.SESSION_WORDS_TITLE))
        layout.addWidget(self.session_scroller, 1)
        layout.addStretch()
        return make_card(layout)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._set_narrow(event.size().width() < NARROW_WIDTH)

    def _set_narrow(self, narrow: bool) -> None:
        """Side by side, or stacked in a narrow window."""
        if narrow == self._narrow:
            return
        self._narrow = narrow
        self._content.setMaximumHeight(
            WIDGET_SIZE_MAX if narrow else PAGE_HEIGHT,
        )
        if narrow:
            self._panes.setDirection(QBoxLayout.Direction.TopToBottom)
            self._panes.setContentsMargins(12, 16, 12, 24)
            self.side.setMinimumWidth(0)
            self.side.setMaximumWidth(WIDGET_SIZE_MAX)
        else:
            self._panes.setDirection(QBoxLayout.Direction.LeftToRight)
            self._panes.setContentsMargins(24, 16, 24, 24)
            self.side.setFixedWidth(SIDE_WIDTH)

    def show_summary(
        self,
        summary: SessionSummary,
        results: Sequence[AnswerResult],
        mode: str,
    ) -> None:
        """Show how the session went; `results` are its answers in order,
        `mode` its labels.session_title()."""
        title, text = labels.results_text(summary)
        self.title_label.setText(title)
        self.subtitle_label.setText(text)
        # A saved, finished session needs no sentence: the score says it.
        self.subtitle_label.setVisible(
            not summary.completed
            or bool(summary.answers and summary.record is None),
        )
        self.mode_label.setText(mode)
        values = labels.result_values(summary)
        for key, label in self.values.items():
            label.setText(values.get(key, ""))
        restyle(self.values["percent"], "state",
                labels.score_state(summary.percent) or "")
        self.score_bar.setValue(summary.percent or 0)
        for key, tile in self.tiles.items():
            tile.setVisible(key in values)
        self._show_missed(results)
        for area in (
            self.scroller, self.score_scroller,
            self.missed_scroller, self.session_scroller,
        ):
            area.verticalScrollBar().setValue(0)
            area.updateGeometry()

    def _show_missed(self, results: Sequence[AnswerResult]) -> None:
        clear_layout(self.pills)
        for word, state in labels.session_words(results):
            spelling = vbox()
            if word.kana != word.japanese:
                spelling.addWidget(make_label(word.kana, "reading", center=True))
            spelling.addWidget(make_label(word.japanese, "jp-cell", center=True))
            line = hbox(6)
            line.addWidget(make_dot(state))
            line.addLayout(spelling)
            self.pills.addWidget(make_card(line, "pill", (12, 3, 14, 3)))

        clear_layout(self.missed_rows)
        missed = labels.missed_words(results)
        if not missed:
            empty = make_label(labels.NOTHING_MISSED, "muted")
            empty.setMinimumHeight(32)
            self.missed_rows.addWidget(empty)
        for index, item in enumerate(missed):
            japanese = make_label(item.word.display, "jp-cell", wrap=True)
            english = make_label(item.word.english, wrap=True)
            count = make_label(
                labels.missed_count_text(item.misses, item.late),
                "miss", wrap=True,
            )
            count.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            )
            count.setProperty("state", "wrong" if item.misses else "late")
            line = hbox(10)
            line.addWidget(japanese, 2)
            line.addWidget(english, 2)
            line.addWidget(count, 1)
            row = make_card(line, "row", (2, 4, 2, 4))
            row.setProperty("first", "true" if not index else "false")
            row.setMinimumHeight(32)
            self.missed_rows.addWidget(row)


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
        self.chart_theme: Theme | None = None
        self.table: QTableWidget | None = None
        self.empty_label: QLabel | None = None
        self.setWindowTitle("Progress")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setPalette(theme_palette(active_theme()))

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        add_shortcut(self, "Ctrl+W", self.reject)
        self.close_button = self.buttons.button(
            QDialogButtonBox.StandardButton.Close
        )

        self._content = vbox()
        # A short dialog scrolls rather than squeezing the chart and table.
        self.scroller = ScrollArea(self._content)
        self._body = QWidget()
        self._content.addWidget(self._body)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(12)
        layout.addWidget(self.scroller, 1)
        layout.addWidget(self.buttons)
        self.reload()
        self.close_button.setFocus()
        fit_to_window(self, self._preferred_size())

    def _preferred_size(self) -> QSize:
        return PROGRESS_SIZE if self.table is not None else QSize(640, 420)

    def reload(self) -> None:
        """Read the numbers and the history again and show them."""
        overview = self._ctx.overview()
        records = list(reversed(self._ctx.history()))
        had_table = self.table is not None

        body = QWidget()
        layout = vbox(12)
        body.setLayout(layout)
        self.stats = StatGrid(labels.PROGRESS_STATS, compact=True)
        self._show_counts(overview)
        layout.addWidget(self.stats)
        if records:
            self.canvas = self._make_canvas()
            self.table = self._make_table(records)
            self.empty_label = None
            chart = vbox(4)
            chart.addWidget(make_eyebrow(labels.CHART_TITLE))
            chart.addWidget(self.canvas, 1)
            history = vbox()
            history.addWidget(self.table)
            layout.addWidget(make_card(chart, margins=(16, 16, 16, 12)), 3)
            layout.addWidget(make_card(history, margins=(8, 6, 8, 6)), 2)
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
        self._content.replaceWidget(old, body)
        old.deleteLater()
        if self.table is not None and not had_table and self.isVisible():
            fit_to_window(self, self._preferred_size())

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
        theme = self.chart_theme = active_theme()
        figure = self._ctx.build_chart(
            background=theme.surface,
            # The family in use: the first one asked for may be missing.
            font=QFontInfo(interface_font()).family(),
            colors=theme.chart_colors(),
        )
        canvas = FigureCanvasQTAgg(figure)
        canvas.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding,
        )
        canvas.setMinimumHeight(CHART_MIN_HEIGHT)
        return canvas

    def _make_table(self, records: list[SessionRecord]) -> QTableWidget:
        columns = labels.HISTORY_COLUMNS
        table = QTableWidget(len(records), len(columns))
        table.setHorizontalHeaderLabels(columns)
        style_table(table)
        table.verticalHeader().setDefaultSectionSize(HISTORY_ROW_HEIGHT)
        table.setMinimumHeight(HISTORY_MIN_HEIGHT)
        # Equal columns but the first, whose dates must not be cut short.
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        left = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        for row, record in enumerate(records):
            for column, text in enumerate(labels.history_cells(record)):
                item = QTableWidgetItem(text)
                item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                )
                item.setTextAlignment(left)
                table.setItem(row, column, item)
        return table

    def follow_theme(self, theme: Theme) -> None:
        """Take the window's new colors and draw the chart in them."""
        self.setPalette(theme_palette(theme))
        if self.canvas is not None and theme != self.chart_theme:
            canvas = self._make_canvas()
            self.canvas.parentWidget().layout().replaceWidget(
                self.canvas, canvas,
            )
            self.canvas.deleteLater()
            self.canvas = canvas


# ----------------------------------------------------------------------
# Words dialog
# ----------------------------------------------------------------------


STATUS_COLUMN = labels.WORD_COLUMNS.index("Status")
ENGLISH_COLUMN = labels.WORD_COLUMNS.index("English")
# Word and Kana, in the Japanese font, each fitted to its text up to the
# width of this sample; a longer word is cut short, its tooltip in full.
JAPANESE_COLUMNS = {
    labels.WORD_COLUMNS.index("Word"): "漢字漢",
    labels.WORD_COLUMNS.index("Kana"): "かなかなか",
}
ENGLISH_MIN_WIDTH = 150
# Room around a cell's text, so a column fitted to it doesn't elide.
CELL_PADDING = 20
# Room the status chip takes around its text.
CHIP_PADDING = 20
CHIP_HEIGHT = 24


class WordTableModel(QAbstractTableModel):
    """The word list as read-only cells, one row per word in rank order.

    SORT_ROLE gives what labels.word_sort_keys() sorts a cell by. The
    status cell gives its chip's text color as ForegroundRole and its
    background as CHIP_ROLE.
    """

    SORT_ROLE = Qt.ItemDataRole.UserRole
    CHIP_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        # The Word and Kana cells' font.
        self.japanese_font = QFont()
        self.rows: list[WordRow] = []
        self.cells: list[tuple[str, ...]] = []
        self.today = date.min
        self._keys: list[tuple[float | str, ...]] = []
        self._colors: dict[Status, tuple[QColor, QColor]] = {}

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
        """Color the status chips for `theme`."""
        chips = {}
        for status in Status:
            back, fore = theme.status_colors(status)
            chips[status] = (QColor(fore), QColor(back))
        if chips == self._colors:
            return
        self._colors = chips
        if self.rows:
            self.dataChanged.emit(
                self.index(0, STATUS_COLUMN),
                self.index(len(self.rows) - 1, STATUS_COLUMN),
                [Qt.ItemDataRole.ForegroundRole, self.CHIP_ROLE],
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
        if column in JAPANESE_COLUMNS:
            if role == Qt.ItemDataRole.FontRole:
                return self.japanese_font
            if role == Qt.ItemDataRole.ToolTipRole:
                return self.cells[row][column]
        if column == STATUS_COLUMN and role in (
            Qt.ItemDataRole.ForegroundRole, self.CHIP_ROLE,
        ):
            fore, back = self._colors[self.rows[row].status]
            return back if role == self.CHIP_ROLE else fore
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


class StatusChipDelegate(QStyledItemDelegate):
    """Draws a word's status as a small rounded chip in its colors."""

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        text, item.text = item.text, ""
        # The row's background and selection, without the text.
        style = item.widget.style() if item.widget else QApplication.style()
        style.drawControl(
            QStyle.ControlElement.CE_ItemViewItem, item, painter, item.widget,
        )
        back = index.data(WordTableModel.CHIP_ROLE)
        fore = index.data(Qt.ItemDataRole.ForegroundRole)
        if not text or back is None or fore is None:
            return
        font = chip_font(item.font)
        width = QFontMetrics(font).horizontalAdvance(text) + CHIP_PADDING
        chip = QRectF(
            item.rect.left() + 6,
            item.rect.center().y() - CHIP_HEIGHT / 2 + 1,
            width,
            CHIP_HEIGHT,
        )
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(back)
        painter.drawRoundedRect(chip, CHIP_HEIGHT / 2, CHIP_HEIGHT / 2)
        painter.setPen(fore)
        painter.setFont(font)
        painter.drawText(chip, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()


def japanese_cell_font() -> QFont:
    """The Words table's Word and Kana text, as large as GTK's."""
    font = interface_font()
    font.setFamilies(list(dict.fromkeys([*JAPANESE_FONTS, *font.families()])))
    size, weight = TYPE_SCALE["jp-cell"]
    font.setPointSizeF(size)
    font.setWeight(weight)
    return font


def chip_font(base: QFont) -> QFont:
    """The status chip's text: smaller and heavier than the cells."""
    font = QFont(base)
    font.setPointSizeF(TYPE_SCALE["chip"][0])
    font.setWeight(TYPE_SCALE["chip"][1])
    return font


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
        self._groups = tuple(labels.GROUP_CHOICES)
        self._widths = [0] * len(labels.WORD_COLUMNS)
        self._narrow: bool | None = None
        self.setWindowTitle(labels.WORDS_TITLE)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        theme = active_theme()
        self.setPalette(theme_palette(theme))

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText(labels.WORDS_SEARCH_HINT)
        self.search_edit.setAccessibleName("Search")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setFixedHeight(36)
        self._search_icon = self.search_edit.addAction(
            search_icon(theme.muted), QLineEdit.ActionPosition.LeadingPosition,
        )
        self.show_strip = Segmented(labels.SHOW_CHOICES)
        self.show_strip.setAccessibleName(labels.SHOW_TITLE)
        self.show_buttons: dict[Show, QPushButton] = self.show_strip.buttons
        next(iter(self.show_buttons.values())).setChecked(True)
        self._filters = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._filters.setSpacing(12)
        self._filters.addWidget(self.search_edit, 1)
        self._filters.addWidget(self.show_strip)

        self.group_box = make_choice_box(
            labels.GROUP_CHOICES.values(), labels.GROUP_TITLE, FittedComboBox,
        )
        group_label = QLabel(labels.GROUP_TITLE)
        group_label.setBuddy(self.group_box)
        self.count_label = make_label("", "caption")
        self.count_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        second = hbox(10)
        second.addWidget(group_label)
        second.addWidget(self.group_box)
        second.addStretch(1)
        second.addWidget(self.count_label)

        self.model = WordTableModel(self)
        self.model.japanese_font = japanese_cell_font()
        self.model.set_theme(theme)
        self.proxy = WordFilter(self.model, self)
        self.table = self._make_table()
        self.table.viewport().installEventFilter(self)
        table_layout = vbox()
        table_layout.addWidget(self.table)
        self.table_card = make_card(table_layout, "tile", (8, 4, 8, 4))
        self.empty_label = make_label("", "title", center=True)
        self.empty_hint = make_label("", "muted", wrap=True, center=True)
        self.empty_state = QWidget()
        empty_layout = QVBoxLayout(self.empty_state)
        empty_layout.addStretch(1)
        empty_layout.addWidget(self.empty_label)
        empty_layout.addWidget(self.empty_hint)
        empty_layout.addStretch(1)
        self.views = QStackedWidget()
        self.views.addWidget(self.table_card)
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
        layout.addLayout(self._filters)
        layout.addLayout(second)
        layout.addWidget(self.views, 1)
        layout.addWidget(self.buttons)

        self.search_edit.textChanged.connect(self._filter_changed)
        for button in self.show_buttons.values():
            button.toggled.connect(self._show_toggled)
        self.group_box.currentIndexChanged.connect(self._filter_changed)
        self.proxy.set_filter(*self._chosen_filter())
        self.reload()
        self.search_edit.setFocus()
        # Stacked at first, so a small window may size the dialog under
        # what the filters need side by side; showing it lays them out.
        self._stack_filters(True)
        fit_to_window(self, WORDS_SIZE)

    def _make_table(self) -> QTableView:
        table = QTableView()
        table.setModel(self.proxy)
        style_table(table)
        table.setWordWrap(False)
        table.setMinimumHeight(120)
        table.setItemDelegateForColumn(
            STATUS_COLUMN, StatusChipDelegate(table),
        )
        # Every column fitted to its text; a wide window gives the rest to
        # the last.
        table.horizontalHeader().setStretchLastSection(True)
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
            self.show_strip.checked,
            self._groups[self.group_box.currentIndex()],
        )

    def _show_toggled(self, checked: bool) -> None:
        # The button let go reports a toggle too.
        if checked:
            self._filter_changed()

    def _filter_changed(self) -> None:
        self.proxy.set_filter(*self._chosen_filter())
        self._show_count()

    def _show_count(self) -> None:
        """The count beside the group filter, or the empty state for no
        rows."""
        shown = self.proxy.rowCount()
        self.count_label.setText(
            labels.words_count_text(shown, self.model.rowCount()),
        )
        if shown:
            self.views.setCurrentWidget(self.table_card)
            return
        title, hint = labels.words_empty_text(*self._chosen_filter())
        self.empty_label.setText(title)
        self.empty_hint.setText(hint)
        self.views.setCurrentWidget(self.empty_state)

    def _fit_columns(self) -> None:
        """Widen each column but English to its longest text, then fit
        English to the room left.

        resizeColumnsToContents() asks the model for every role of every
        cell, which takes half a second through Python. Columns only grow,
        so a width set by hand stays until longer text comes in.
        """
        header = self.table.horizontalHeader()
        title_metrics = header.fontMetrics()
        cell_metrics = self.table.fontMetrics()
        chip_metrics = QFontMetrics(chip_font(self.table.font()))
        japanese_metrics = QFontMetrics(self.model.japanese_font)
        for column, fitted in enumerate(self._widths):
            if column == ENGLISH_COLUMN:
                continue
            metrics, padding = cell_metrics, CELL_PADDING
            if column == STATUS_COLUMN:
                metrics, padding = chip_metrics, CELL_PADDING + CHIP_PADDING
            elif column in JAPANESE_COLUMNS:
                metrics = japanese_metrics
            texts = {cells[column] for cells in self.model.cells}
            longest = max(map(metrics.horizontalAdvance, texts), default=0)
            if column in JAPANESE_COLUMNS:
                sample = JAPANESE_COLUMNS[column]
                longest = min(longest, metrics.horizontalAdvance(sample))
            # Qt's own hint for a title keeps much more room than it needs.
            title = title_metrics.horizontalAdvance(labels.WORD_COLUMNS[column])
            arrow = SORT_ARROW_GAP + SORT_ARROW_WIDTH
            width = max(longest, title + arrow) + padding
            if width > fitted:
                self._widths[column] = width
                header.resizeSection(column, width)
        self._fit_english()

    def _fit_english(self) -> None:
        """Give English the room the most columns leave it, at least
        ENGLISH_MIN_WIDTH, so the view ends on a whole column."""
        page = self.table.viewport().width()
        ends = list(itertools.accumulate(
            self._widths[column] if column != ENGLISH_COLUMN else 0
            for column in range(len(self._widths))
        ))
        rooms = [
            page - ends[last]
            for last in range(len(ends) - 1, ENGLISH_COLUMN, -1)
        ]
        target = next(
            (room for room in rooms if room >= ENGLISH_MIN_WIDTH),
            ENGLISH_MIN_WIDTH,
        )
        self.table.horizontalHeader().resizeSection(ENGLISH_COLUMN, target)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._stack_filters(event.size().width() < WORDS_NARROW_WIDTH)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() == QEvent.Type.Resize
            and watched is self.table.viewport()
        ):
            self._fit_english()
        return super().eventFilter(watched, event)

    def _stack_filters(self, narrow: bool) -> None:
        """The search over the Show strip, where they don't fit side by
        side."""
        if narrow == self._narrow:
            return
        self._narrow = narrow
        self._filters.setDirection(
            QBoxLayout.Direction.TopToBottom if narrow
            else QBoxLayout.Direction.LeftToRight
        )

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # QDialog would press Close, its default button, on an Enter in the
        # search box or the table. A focused button takes Enter itself.
        if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            super().keyPressEvent(event)

    def follow_theme(self, theme: Theme) -> None:
        """Take the window's new colors."""
        self.setPalette(theme_palette(theme))
        self._search_icon.setIcon(search_icon(theme.muted))
        self.model.set_theme(theme)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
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
        # Set while the theme is being applied, whose own palette change
        # must not apply it again.
        self._applying_theme = False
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
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_top_row())
        layout.addWidget(self.stack, 1)
        self.setCentralWidget(central)

        self.start_page.start_requested.connect(self.start_session)
        self.study_page.answered.connect(self._answer_saved)
        self.study_page.finished.connect(self.show_results)
        self.study_page.stopped_empty.connect(self.show_start)
        self.study_page.failed.connect(self.show_store_error)
        self.results_page.continue_requested.connect(self.show_start)

        self.apply_theme()
        QGuiApplication.styleHints().colorSchemeChanged.connect(
            self.apply_theme,
        )
        self._following_theme = True
        self._watch_desktop_theme()
        fit_to_screen(self, WINDOW_SIZE)
        self._reporter = ErrorReporter(self)
        self._reporter.install()
        self.refresh_start()
        # Enter at launch starts a session with the last settings.
        self.start_page.start_button.setFocus()

    def _build_top_row(self) -> QWidget:
        """Words and Progress on the right, the running session centered,
        where GTK has its header bar."""
        self.subtitle_label = make_label("", "caption", center=True)
        # Cut short rather than hold a narrow window wide.
        self.subtitle_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        self.words_button = make_button(labels.WORDS_TITLE, flat=True)
        self.words_button.setToolTip(labels.WORDS_TOOLTIP)
        self.progress_button = make_button("Progress", flat=True)
        for button in (self.words_button, self.progress_button):
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.words_button.clicked.connect(self.open_words)
        self.progress_button.clicked.connect(self.open_progress)
        buttons = hbox(4)
        buttons.addStretch(1)
        buttons.addWidget(self.words_button)
        buttons.addWidget(self.progress_button)
        row = QWidget()
        grid = QGridLayout(row)
        grid.setContentsMargins(16, 8, 16, 0)
        grid.addWidget(self.subtitle_label, 0, 1)
        grid.addLayout(buttons, 0, 2)
        # Equal sides keep the subtitle in the middle of the window.
        grid.setColumnMinimumWidth(0, buttons.sizeHint().width())
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 2)
        grid.setColumnStretch(2, 1)
        return row

    # Colors

    def apply_theme(self) -> None:
        """Draw with the current tokens, if they changed."""
        global _active_theme
        if self._applying_theme:
            return
        theme = Theme.current()
        if theme == self.theme:
            return
        self._applying_theme = True
        try:
            self.theme = _active_theme = theme
            palette = theme_palette(theme)
            QToolTip.setPalette(palette)
            self.setPalette(palette)
            self.setStyleSheet(stylesheet(theme))
            for dialog in (self.progress_dialog, self.words_dialog):
                if dialog is not None:
                    dialog.follow_theme(theme)
            if self.message is not None:
                self.message.setPalette(palette)
        finally:
            self._applying_theme = False

    def _watch_desktop_theme(self) -> None:
        """Follow the desktop theme picker, on Linux: it flips a link in
        the folder above the theme folder, then writes the new theme."""
        if not FOLLOWS_DESKTOP_THEME:
            return
        self._theme_watcher = QFileSystemWatcher(self)
        self._theme_settle = QTimer(self)
        self._theme_settle.setSingleShot(True)
        self._theme_settle.setInterval(colors.SETTLE_MS)
        self._theme_settle.timeout.connect(self._desktop_theme_changed)
        self._theme_watcher.directoryChanged.connect(self._theme_settle.start)
        self._watch_theme_folders()

    def _watch_theme_folders(self) -> None:
        watcher = self._theme_watcher
        if watcher.directories():
            watcher.removePaths(watcher.directories())
        folder = colors.current_dir()
        # Before the picker first runs, the nearest folder that exists: its
        # change brings the watch down to the theme folder.
        parent = folder.parent
        while not parent.is_dir() and parent != parent.parent:
            parent = parent.parent
        paths = [str(path) for path in (parent, folder) if path.is_dir()]
        if paths:
            watcher.addPaths(paths)

    def _desktop_theme_changed(self) -> None:
        # The link may point at another folder now.
        self._watch_theme_folders()
        self.apply_theme()

    def _stop_following_theme(self) -> None:
        """Drop the theme's signals and folders, so nothing redraws a
        closed window."""
        if not self._following_theme:
            return
        self._following_theme = False
        QGuiApplication.styleHints().colorSchemeChanged.disconnect(
            self.apply_theme,
        )
        if FOLLOWS_DESKTOP_THEME:
            self._theme_settle.stop()
            watcher = self._theme_watcher
            watcher.directoryChanged.disconnect(self._theme_settle.start)
            if watcher.directories():
                watcher.removePaths(watcher.directories())

    def event(self, event: QEvent) -> bool:
        # A new system palette arrives as ApplicationPaletteChange; the
        # window's own palette, set from the tokens, keeps any PaletteChange
        # from coming with it.
        if event.type() == QEvent.Type.ApplicationPaletteChange:
            self.apply_theme()
        return super().event(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange:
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
        self._stop_following_theme()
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
        self.subtitle_label.setText(labels.session_title(session))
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
        page = self.study_page
        self.results_page.show_summary(
            summary, page.results,
            labels.session_title(page.session) if page.session else "",
        )
        self.subtitle_label.clear()
        self.stack.setCurrentWidget(self.results_page)
        self.results_page.setFocus()
        self.reload_progress()
        self.reload_words()

    def show_start(self) -> None:
        self.refresh_start()
        self.subtitle_label.clear()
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
        box.setPalette(self.palette())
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
    global _interface_font
    font = app.font()
    if JAPANESE_FONTS[0] not in font.families():
        families = [*UI_FONTS.get(PLATFORM, ()), font.family(), *JAPANESE_FONTS]
        font.setFamilies(list(dict.fromkeys(families)))
    # The size follows the desktop; the weight is the type scale's, not
    # whatever a platform theme's font has.
    font.setWeight(QFont.Weight.Normal)
    app.setFont(font)
    _interface_font = QFont(font)
    app.setWindowIcon(app_icon())
    if not isinstance(app.style(), IndicatorStyle):
        # Fusion on every platform, so the stylesheet draws the same
        # controls everywhere.
        app.setStyle(IndicatorStyle("Fusion"))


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

"""The PySide6 interface, driven through Qt's own input events.

Japanese goes in as input-method commits, the way an IME delivers it.
QTest.keyClicks can't type kana. Any exception raised in a slot reaches
sys.excepthook, which conftest turns into a test failure.

The windows are always offscreen, whatever QT_QPA_PLATFORM the desktop
session sets. SEITO_QT_PLATFORM picks another platform plugin on purpose.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

os.environ["QT_QPA_PLATFORM"] = os.getenv("SEITO_QT_PLATFORM", "offscreen")
# A desktop's Qt theme plugin, such as qt6ct, brings its own palette and
# font, which would decide light or dark and the font metrics here.
for name in ("QT_QPA_PLATFORMTHEME", "QT_STYLE_OVERRIDE"):
    os.environ.pop(name, None)
pytest.importorskip("PySide6.QtWidgets")

from matplotlib.colors import to_hex
from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontMetrics,
    QInputMethodEvent,
    QKeySequence,
    QPalette,
    QTextLayout,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QFrame,
    QLabel,
    QMessageBox,
    QStyle,
    QStyleOptionButton,
    QTableView,
    QWidget,
)

from seito import labels, ui_qt
from seito import theme as colors
from seito.paths import DB_NAME
from seito.session import (
    MAX_LENGTH,
    Settings,
    Status,
    TimerLevel,
    difficult_rows,
)
from seito.srs import Progress
from seito.store import Mode, Store, StoreError
from seito.words import Word

REPO = Path(__file__).resolve().parents[1]
LEFT = Qt.MouseButton.LeftButton
COLUMN = {title: index for index, title in enumerate(labels.WORD_COLUMNS)}
NO_MODIFIER = Qt.KeyboardModifier.NoModifier
QWIDGETSIZE_MAX = (1 << 24) - 1


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication(["seito-tests"])
    ui_qt.prepare_application(app, "io.github.marek_ryan.Seito.Tests")
    return app


def _open_window(app: QApplication, ctx) -> ui_qt.MainWindow:
    window = ui_qt.MainWindow(ctx)
    window.show()
    app.processEvents()
    return window


def _close_window(app: QApplication, window: ui_qt.MainWindow) -> None:
    window.close()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


@pytest.fixture
def real_fonts(qapp):
    """Skip a test that measures text where Qt finds no font, as on the
    offscreen platform on Windows: every character is then a box."""
    metrics = QFontMetrics(qapp.font())
    if metrics.horizontalAdvance("i") == metrics.horizontalAdvance("W"):
        pytest.skip("needs an installed font")


@pytest.fixture
def window(qapp, ctx):
    win = _open_window(qapp, ctx)
    yield win
    _close_window(qapp, win)


@pytest.fixture
def demo_window(qapp, demo_ctx):
    win = _open_window(qapp, demo_ctx)
    yield win
    _close_window(qapp, win)


def dark_palette() -> QPalette:
    """Roughly what Qt gets from a dark GTK theme."""
    palette = QPalette()
    colors = {
        QPalette.ColorRole.Window: "#323232",
        QPalette.ColorRole.WindowText: "#ffffff",
        QPalette.ColorRole.Base: "#2d2d2d",
        QPalette.ColorRole.AlternateBase: "#383838",
        QPalette.ColorRole.Text: "#ffffff",
        QPalette.ColorRole.Button: "#3a3a3a",
        QPalette.ColorRole.ButtonText: "#ffffff",
        QPalette.ColorRole.Highlight: "#3584e4",
        QPalette.ColorRole.HighlightedText: "#ffffff",
        QPalette.ColorRole.PlaceholderText: "#9b9b9b",
    }
    for role, value in colors.items():
        palette.setColor(role, QColor(value))
    return palette


@pytest.fixture
def dark(qapp):
    """Switch the whole application to a dark palette for one test."""
    original = QPalette(qapp.palette())
    qapp.setPalette(dark_palette())
    qapp.processEvents()
    yield
    qapp.setPalette(original)
    qapp.processEvents()


# ----------------------------------------------------------------------
# Driving helpers
# ----------------------------------------------------------------------


def click(widget: QWidget, pos: QPoint | None = None) -> None:
    assert widget.isVisible() and widget.isEnabled(), widget
    if pos is None:
        QTest.mouseClick(widget, LEFT)
    else:
        QTest.mouseClick(widget, LEFT, NO_MODIFIER, pos)
    QApplication.processEvents()


def click_text(box: QCheckBox) -> None:
    """Click the middle of a check box's label text."""
    option = QStyleOptionButton()
    box.initStyleOption(option)
    rect = box.style().subElementRect(
        QStyle.SubElement.SE_CheckBoxContents, option, box,
    )
    text_width = box.fontMetrics().horizontalAdvance(box.text())
    assert text_width > 20 and rect.width() >= text_width, "label is clipped"
    click(box, QPoint(rect.left() + text_width // 2, rect.center().y()))


def ime_commit(widget: QWidget, text: str, preedit: str = "") -> None:
    """Deliver text the way an input method does: preedit, then commit."""
    if preedit:
        QApplication.sendEvent(widget, QInputMethodEvent(preedit, []))
    event = QInputMethodEvent("", [])
    event.setCommitString(text)
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()


def press(widget: QWidget, key: Qt.Key) -> None:
    QTest.keyClick(widget, key)
    QApplication.processEvents()


def answer(window: ui_qt.MainWindow, text: str) -> None:
    edit = window.study_page.answer_edit
    ime_commit(edit, text)
    press(edit, Qt.Key.Key_Return)


def answer_all(window: ui_qt.MainWindow, attr: str = "kana") -> list[int]:
    """Answer every remaining word right and return the ids asked."""
    session = window.study_page.session
    asked = []
    for _ in range(4 * session.total):
        word = session.current
        if word is None:
            return asked
        asked.append(word.id)
        answer(window, getattr(word, attr))
    pytest.fail("the session never finished")


def type_into(edit: QWidget, text: str) -> None:
    edit.setFocus()
    edit.selectAll()
    QTest.keyClicks(edit, text)


def start_range(window: ui_qt.MainWindow, start: int, end: int) -> None:
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, str(start))
    type_into(page.to_edit, str(end))
    click(page.start_button)


def assert_waiting(page: ui_qt.StudyPage) -> None:
    """No answer of this session yet: the previous word's card says so."""
    assert not page.verdict_label.isVisibleTo(page)
    placeholder = page.side_stack.currentWidget()
    assert placeholder is page.side_stack.widget(0)
    assert placeholder.text() == labels.SIDE_PLACEHOLDER
    assert not page.results


def message_text(window: ui_qt.MainWindow) -> str:
    box = window.message
    assert box is not None and box.isVisible(), "no message dialog is showing"
    return f"{box.text()}\n{box.informativeText()}"


def click_ok(window: ui_qt.MainWindow) -> None:
    box = window.message
    click(box.button(QMessageBox.StandardButton.Ok))
    assert window.message is None


# ----------------------------------------------------------------------
# Window
# ----------------------------------------------------------------------


def test_window_basics(window):
    assert window.windowTitle() == "Seito"
    assert not window.windowIcon().isNull()
    assert window.stack.count() == 3
    assert window.stack.currentWidget() is window.start_page
    assert window.maximumSize().width() == QWIDGETSIZE_MAX
    assert window.maximumSize().height() == QWIDGETSIZE_MAX
    assert window.minimumSize() != window.maximumSize()


def test_demo_title(demo_window):
    assert demo_window.windowTitle() == "Seito (demo)"


def test_window_fits_a_small_laptop_screen(demo_window):
    hint = demo_window.minimumSizeHint()
    assert hint.width() <= 1366 and hint.height() <= 700
    click(demo_window.progress_button)
    dialog = demo_window.progress_dialog
    assert dialog.minimumSizeHint().height() <= 700
    assert dialog.maximumSize().height() == QWIDGETSIZE_MAX
    click(demo_window.words_button)
    words = demo_window.words_dialog
    hint = words.minimumSizeHint()
    assert hint.width() <= 1366 and hint.height() <= 700
    assert words.maximumSize().height() == QWIDGETSIZE_MAX


def test_window_opens_at_its_design_size(window):
    assert ui_qt.WINDOW_SIZE == QSize(1000, 640)
    # Shrunk only where the screen is smaller.
    available = window.screen().availableGeometry()
    assert window.width() == min(1000, int(available.width() * 0.92))
    assert window.height() == min(640, int(available.height() * 0.9))


def test_window_resizes_freely(qapp, window):
    for width, height in ((600, 560), (1300, 900)):
        window.resize(width, height)
        qapp.processEvents()
        assert window.width() == width and window.height() == height


# ----------------------------------------------------------------------
# Start screen
# ----------------------------------------------------------------------


def test_start_screen_shows_overview(demo_window, demo_ctx):
    overview = demo_ctx.overview()
    stats = demo_window.start_page.stats
    assert stats["due"].value_label.text() == str(overview.due)
    assert stats["new"].value_label.text() == str(overview.new_today)
    assert stats["studied"].value_label.text() == str(overview.studied)
    assert stats["accuracy"].value_label.text() == f"{overview.accuracy}%"
    names = [tile.name_label.text() for tile in stats.values()]
    assert names == ["Due today", "New today", "Studied", "Accuracy"]
    page = demo_window.start_page
    # Due and New are the hero's large numbers, the others tiles.
    for key in ("due", "new"):
        assert stats[key].value_label.property("role") == "hero-number"
    assert page.studied_total.text() == "/ 999"
    assert page.studied_bar.value() == overview.studied
    assert page.studied_bar.maximum() == 999
    assert page.mastered_label.text() == f"{overview.mastered} mastered"
    names = [box.text() for box in page.category_boxes.values()]
    assert names[0] == "Beginner" and names[4] == "Expert"
    assert page.category_ranks[1].text() == "1-200"
    assert page.category_ranks[5].text() == "801-1000"
    beginner = page.category_counts[1].text()
    assert beginner == f"{overview.categories[0].new} new"
    assert page.category_counts[5].text() == "200 new"
    # Each group's meter fills with the words started in it.
    meter = page.category_meters[1]
    assert meter.maximum() == 200
    assert meter.value() == 200 - overview.categories[0].new
    assert page.category_meters[5].value() == 0


def test_start_page_lists_the_recent_sessions(qapp, demo_window, demo_ctx):
    page = demo_window.start_page
    history = demo_ctx.history()
    assert len(history) > 4
    rows = [
        page.recent_rows.itemAt(index).widget()
        for index in range(page.recent_rows.count())
    ]
    assert len(rows) == 4
    # Newest first: date, what was studied and the score.
    for row, record in zip(rows, reversed(history[-4:]), strict=True):
        texts = [label.text() for label in row.findChildren(QLabel)]
        assert texts == [
            ui_qt.short_date(record.finished), record.mode_label,
            labels.percent_text(record.percent),
        ]
    assert page.date_label.text() == ui_qt.long_date(demo_ctx.today()).upper()


def assert_start_below_recent(page: ui_qt.StartPage) -> None:
    recent = page.recent_rows.parentWidget()
    start = page.start_button
    rows = sum(
        page.recent_rows.itemAt(index).widget().isVisible()
        for index in range(page.recent_rows.count())
    )
    assert page.recent_rows.geometry().height() == 30 * rows
    assert start.y() - (recent.y() + recent.height()) == 16
    assert start.width() == recent.width()


@pytest.mark.parametrize("size", [(1200, 760), (1000, 640)])
def test_start_finishes_level_with_the_options(qapp, demo_window, size):
    demo_window.resize(*size)
    page = demo_window.start_page
    start = page.start_button
    for mode in (Mode.SRS, Mode.RANGE, Mode.DIFFICULT):
        click(page.mode_buttons[mode])
        qapp.processEvents()
        last = page.scope_card
        if mode is Mode.SRS:
            last = page.categories_card.rows[-1]
        assert last.isVisible()
        assert_start_below_recent(page)
        assert page.recent_rows.geometry().height() == 120
        assert start.size() == QSize(340, 48)
        assert page.scroller.verticalScrollBar().maximum() == 0
        bottom = start.mapTo(page, QPoint(0, start.height())).y()
        end = last.mapTo(page, QPoint(0, last.height())).y()
        assert abs(bottom - end) <= 2
        top = page.options.mapTo(page, QPoint())
        assert top.x() - start.mapTo(page, QPoint(start.width(), 0)).x() == 24
        assert abs(top.y() - (page.height() - bottom)) <= 2


def test_stacked_start_stays_above_the_options(qapp, demo_window):
    demo_window.resize(620, 1400)
    page = demo_window.start_page
    page.refresh()
    qapp.processEvents()
    start = page.start_button
    bottom = start.mapTo(page, QPoint(0, start.height())).y()
    for mode in (Mode.SRS, Mode.DIFFICULT, Mode.RANGE):
        click(page.mode_buttons[mode])
        if mode is Mode.RANGE:
            type_into(page.to_edit, "0")
            wait_for(
                lambda: page.scope_title.text() == labels.RANGE_TITLE.upper()
            )
        assert_start_below_recent(page)
        assert page.recent_rows.geometry().height() == 90
        assert start.mapTo(page, QPoint(0, start.height())).y() == bottom
        assert page.options.mapTo(page, QPoint()).y() == bottom + 24
    demo_window.resize(ui_qt.WINDOW_SIZE)
    qapp.processEvents()
    assert page.recent_rows.geometry().height() == 120


def test_start_page_without_sessions(window):
    page = window.start_page
    rows = page.recent_rows
    assert rows.count() == 1
    assert rows.itemAt(0).widget().text() == labels.NO_SESSIONS
    assert_start_below_recent(page)
    assert page.stats["due"].value_label.text() == "0"
    # Only Beginner is checked at first.
    overview = window.ctx.overview()
    assert page.next_label.text() == labels.next_session_text(
        Mode.SRS, overview, 20, overview.categories[0].new, None,
    )
    assert page.next_label.text().startswith("Next: up to ")
    click_text(page.category_boxes[1])
    assert page.next_label.text() == "Next: nothing due or new today"


def test_counts_are_read_again_on_a_new_day(qapp, window, ctx, clock):
    tomorrow = clock().date() + timedelta(days=1)
    ctx.store.save_progress(
        Progress(word_id=1, interval=1, reps=1, due=tomorrow, seen=1),
    )
    due = window.start_page.stats["due"].value_label
    window.activateWindow()
    qapp.processEvents()
    assert window.isActiveWindow()
    # The same day: nothing to read again.
    QApplication.sendEvent(window, QEvent(QEvent.Type.ActivationChange))
    assert due.text() == "0"
    clock.advance(days=1)
    QApplication.sendEvent(window, QEvent(QEvent.Type.ActivationChange))
    assert due.text() == "1"


def test_counts_are_read_again_at_midnight(window, ctx, clock):
    # The window can stay active from evening to morning.
    timer = window._midnight
    assert timer.isActive() and timer.isSingleShot()
    # 09:00 now, so midnight is 15 hours off, plus a second to be sure.
    assert timer.interval() == (15 * 3600 + 1) * 1000
    tomorrow = clock().date() + timedelta(days=1)
    ctx.store.save_progress(
        Progress(word_id=1, interval=1, reps=1, due=tomorrow, seen=1),
    )
    clock.advance(hours=15)
    window._day_ended()
    assert window.start_page.stats["due"].value_label.text() == "1"
    assert timer.isActive()
    assert timer.interval() == (24 * 3600 + 1) * 1000


def test_mode_strip_picks_one_mode(window):
    page = window.start_page
    buttons = page.mode_buttons
    assert page.mode is Mode.SRS
    assert page.mode_strip.group.exclusive()
    assert [button.text() for button in buttons.values()] == list(
        labels.MODE_TITLES.values()
    )
    for mode, button in buttons.items():
        assert button.toolTip() == labels.MODE_CHOICES[mode]
    for mode in (Mode.RANGE, Mode.DIFFICULT, Mode.SRS):
        click(buttons[mode])
        assert page.mode is mode
        assert [button.isChecked() for button in buttons.values()] == [
            key is mode for key in buttons
        ]
        # Unused controls are hidden, as in the GTK version.
        assert page.from_edit.isVisibleTo(page) is (mode is Mode.RANGE)
        assert page.length_spin.isVisibleTo(page) is (mode is not Mode.RANGE)
        assert page.categories_card.isVisibleTo(page) is (mode is Mode.SRS)
        # Range and Difficult show what they cover in place of the groups.
        assert page.scope_card.isVisibleTo(page) is (mode is not Mode.SRS)
    # A click on the checked mode leaves it checked.
    click(buttons[Mode.SRS])
    assert page.mode is Mode.SRS and buttons[Mode.SRS].isChecked()


def scope_texts(page: ui_qt.StartPage) -> list[str]:
    return [label.text() for label in page.scope_card.findChildren(QLabel)]


def test_scope_card_counts_the_range(qapp, demo_window):
    page = demo_window.start_page
    click(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, "1")
    type_into(page.to_edit, "200")
    # Counted once the typing settles.
    wait_for(lambda: page.scope_title.text() == "RANKS 1-200  ·  200 WORDS")
    texts = scope_texts(page)
    counts = {
        name: int(texts[texts.index(name) + 1])
        for name in labels.STATUS_NAMES.values()
    }
    assert sum(counts.values()) == 200 and counts["New"] < 200
    assert page.next_label.text() == "Next: up to 200 words"
    page.to_edit.setText("5000")
    hint = labels.range_hint(demo_window.ctx.words)
    wait_for(lambda: hint in scope_texts(page))


def test_scope_card_lists_difficult_words(demo_window, demo_ctx):
    page = demo_window.start_page
    click(page.mode_buttons[Mode.DIFFICULT])
    hard = difficult_rows(demo_ctx.word_rows())
    # Difficult words that are also due count, as in the mode's hint and
    # the session it starts.
    assert any(row.status is Status.DUE for row in hard)
    assert len(hard) == demo_ctx.overview().difficult
    assert page.scope_title.text() == f"DIFFICULT WORDS  ·  {len(hard)}"
    texts = scope_texts(page)
    # The hardest few, the ones the session asks first.
    listed = [row for row in hard if row.word.japanese in texts]
    assert listed == hard[:ui_qt.SCOPE_ROWS]


def test_scope_card_without_difficult_words(window):
    page = window.start_page
    click(page.mode_buttons[Mode.DIFFICULT])
    assert labels.NO_DIFFICULT_WORDS in scope_texts(page)


def test_category_boxes_toggle_from_their_text(window):
    boxes = window.start_page.category_boxes
    assert boxes[1].isChecked() and not boxes[2].isChecked()
    click_text(boxes[2])
    click_text(boxes[1])
    assert boxes[2].isChecked() and not boxes[1].isChecked()
    assert window.start_page.settings().categories == frozenset({2})
    click_text(boxes[2])
    assert not boxes[2].isChecked()


def test_session_length_steppers_and_typing(window, ctx):
    page = window.start_page
    spin = page.length_spin
    # The minus and plus buttons beside the number step it, as
    # Adw.SpinRow's do; the field draws no arrows of its own.
    assert spin.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.NoButtons
    assert spin.value() == 20
    click(page.length_up)
    assert spin.value() == 21
    click(page.length_down)
    click(page.length_down)
    assert spin.value() == 19
    spin.setValue(spin.minimum())
    assert not page.length_down.isEnabled() and page.length_up.isEnabled()
    spin.setValue(spin.maximum())
    assert page.length_down.isEnabled() and not page.length_up.isEnabled()
    type_into(spin, "4")
    assert spin.value() == 4
    # As typed with a Japanese input method left on.
    spin.selectAll()
    ime_commit(spin.lineEdit(), "１２")
    assert spin.value() == 12
    spin.selectAll()
    ime_commit(spin.lineEdit(), "４")
    assert spin.value() == 4
    click(window.start_page.start_button)
    assert window.stack.currentWidget() is window.study_page
    assert window.study_page.session.total == 4
    assert ctx.store.load_settings()["length"] == 4


@pytest.mark.parametrize("field", ["from_edit", "to_edit"])
def test_enter_in_range_fields_starts(window, field):
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, "1")
    type_into(page.to_edit, "10")
    press(getattr(page, field), Qt.Key.Key_Return)
    session = window.study_page.session
    assert window.stack.currentWidget() is window.study_page
    assert session.mode is Mode.RANGE and session.total == 10
    assert window.subtitle_label.text() == "Word range 1-10"


def test_range_includes_both_ends(window):
    start_range(window, 1, 3)
    assert set(answer_all(window)) == {1, 2, 3}
    assert window.stack.currentWidget() is window.results_page


def test_full_width_digits_in_range(window):
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    page.from_edit.setText("\uff11")
    page.to_edit.setText("\u3000\uff11\uff10 ")
    press(page.to_edit, Qt.Key.Key_Return)
    assert window.study_page.session.total == 10


@pytest.mark.parametrize(
    ("start", "end", "message"),
    [
        ("20", "10", "From can't be larger than To."),
        ("0", "10", "From must be at least 1."),
        ("1", "1001", "To can be at most 1000."),
        ("one", "10", "From and To must be whole numbers."),
    ],
)
def test_bad_range_shows_an_error(window, start, end, message):
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    page.from_edit.setText(start)
    page.to_edit.setText(end)
    press(page.to_edit, Qt.Key.Key_Return)
    assert message in message_text(window)
    click_ok(window)
    assert window.stack.currentWidget() is window.start_page


def test_escape_closes_an_error(window):
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    page.from_edit.setText("9")
    page.to_edit.setText("1")
    click(page.start_button)
    box = window.message
    press(box, Qt.Key.Key_Escape)
    assert window.message is None


def shortcut(widget: QWidget, keys: str) -> None:
    """Press a key combination in `widget`'s window, made active first."""
    widget.activateWindow()
    QApplication.processEvents()
    assert widget.isActiveWindow()
    sequence = QKeySequence(keys)[0]
    QTest.keyClick(widget, sequence.key(), sequence.keyboardModifiers())
    QApplication.processEvents()


def test_ctrl_w_closes_a_message_and_progress(qapp, window):
    page = window.start_page
    click_text(page.category_boxes[1])
    click(page.start_button)
    shortcut(window.message, "Ctrl+W")
    assert window.message is None
    assert window.isVisible()

    click(window.progress_button)
    shortcut(window.progress_dialog, "Ctrl+W")
    assert window.progress_dialog is None
    assert window.isVisible()

    shortcut(window, "Ctrl+W")
    assert not window.isVisible()


@pytest.mark.parametrize("opened", ["progress", "words", "message"])
def test_ctrl_q_closes_everything(qapp, window, opened):
    page = window.start_page
    if opened == "progress":
        click(window.progress_button)
        target = window.progress_dialog
    elif opened == "words":
        click(window.words_button)
        target = window.words_dialog
    else:
        click_text(page.category_boxes[1])
        click(page.start_button)
        target = window.message
    shortcut(target, "Ctrl+Q")
    assert not window.isVisible()
    assert window.progress_dialog is None and window.message is None
    assert window.words_dialog is None


def test_no_categories_and_nothing_due(window):
    click_text(window.start_page.category_boxes[1])
    click(window.start_page.start_button)
    assert "Pick at least one group" in message_text(window)
    click_ok(window)


def test_closing_the_window_with_a_message_open_quits(qapp, window):
    click_text(window.start_page.category_boxes[1])
    click(window.start_page.start_button)
    box = window.message
    assert box.isVisible() and not box.isModal()
    window.close()
    qapp.processEvents()
    assert not window.isVisible()
    assert window.message is None


def test_unwritable_data_folder_on_start(window, data_dir):
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    data_dir.write_text("not a folder")
    click(window.start_page.start_button)
    assert "Can't create" in message_text(window)
    click_ok(window)
    assert window.stack.currentWidget() is window.start_page


# ----------------------------------------------------------------------
# Study screen
# ----------------------------------------------------------------------


def test_ime_commit_then_enter_submits(window):
    start_range(window, 1, 3)
    page = window.study_page
    session = page.session
    word = session.current
    assert page.prompt_label.text() == word.english
    assert page.answer_edit.hasFocus()

    edit = page.answer_edit
    ime_commit(edit, word.kana, preedit=word.kana[:1])
    assert edit.text() == word.kana
    press(edit, Qt.Key.Key_Return)

    assert session.answers == 1 and session.done == 1
    assert edit.text() == ""
    assert page.verdict_label.text() == "Right"
    assert page.verdict_label.property("state") == "correct"
    assert page.expected_label.text() == word.japanese
    assert page.kana_label.text() == word.kana
    assert page.kana_label.isVisibleTo(page) is (word.kana != word.japanese)
    assert page.previous_label.text() == word.english
    assert page.answer_label.text() == word.kana
    assert page.side_stack.currentIndex() == 1
    # The next word is asked at once while the last result stays up.
    assert page.prompt_label.text() == session.current.english
    assert page.count_label.text() == "1 / 3"


def test_submit_button_and_wrong_answer(window):
    start_range(window, 1, 3)
    page = window.study_page
    session = page.session
    word = session.current
    ime_commit(page.answer_edit, "ちがう")
    click(page.submit_button)

    assert session.mistakes == 1 and session.done == 0
    assert page.verdict_label.text() == "Wrong"
    assert page.verdict_label.property("state") == "wrong"
    assert page.expected_label.text() == word.japanese
    assert page.answer_label.text() == "ちがう"
    assert page.count_label.text() == "0 / 3"
    assert page.mistakes_label.text() == "1 mistake"
    assert page.answer_edit.hasFocus()


def test_double_enter_grades_once(window, ctx):
    start_range(window, 1, 3)
    session = window.study_page.session
    word = session.current
    edit = window.study_page.answer_edit
    ime_commit(edit, word.kana)
    press(edit, Qt.Key.Key_Return)
    press(edit, Qt.Key.Key_Return)
    click(window.study_page.submit_button)
    assert session.answers == 1
    assert ctx.store.get_progress(word.id).seen == 1


def test_blank_answers_are_ignored(window):
    start_range(window, 1, 3)
    page = window.study_page
    press(page.answer_edit, Qt.Key.Key_Return)
    answer(window, "　")
    answer(window, "  ")
    assert page.session.answers == 0
    assert_waiting(page)


def test_katakana_counts_for_hiragana(window):
    start_range(window, 1, 1)
    answer(window, "イク")
    assert window.stack.currentWidget() is window.results_page
    assert window.results_page.values["mistakes"].text() == "0"


def test_previous_result_follows_each_answer(window):
    start_range(window, 1, 3)
    page = window.study_page
    session = page.session
    first = session.current
    answer(window, "ちがう")
    second = session.current
    assert page.previous_label.text() == first.english
    answer(window, second.kana)
    assert page.previous_label.text() == second.english
    assert page.verdict_label.text() == "Right"


def text_color(label: QLabel) -> str:
    label.ensurePolished()
    return label.palette().color(label.foregroundRole()).name()


def card_color(card: QWidget) -> str:
    """The card's own surface, at its right edge beside the text."""
    return card.grab().toImage().pixelColor(
        card.width() - 4, card.height() // 2,
    ).name()


def test_previous_word_card_stays_neutral(window, ticker):
    page = start_timed(window, 1, 5)
    theme = window.theme
    card = page.feedback_card
    assert card_color(card) == theme.surface
    answer(window, page.session.current.kana)
    answer(window, "ちがう")
    typed, sizes = {}, {}
    for state in ("wrong", "late", "correct"):
        if state == "late":
            run_out(page, ticker, 10)
        elif state == "correct":
            answer(window, page.session.current.kana)
        assert page.verdict_label.property("state") == state
        assert page.verdict_label.isVisible()
        # The chip carries the verdict; the card keeps its plain surface.
        assert card_color(card) == theme.surface, state
        typed[state] = text_color(page.answer_label)
        sizes[state] = page.expected_label.font().pointSizeF()
    # What was typed takes the wrong color after a wrong answer, and the
    # muted one for the placeholder a late answer shows.
    assert typed["wrong"] == theme.wrong
    assert typed["late"] == theme.muted
    assert typed["correct"] == theme.text
    chip = page.verdict_label
    chip.ensurePolished()
    assert chip.palette().color(chip.foregroundRole()).name() == theme.right
    # The asked word is drawn large after every answer, as in GTK.
    assert set(sizes.values()) == {ui_qt.TYPE_SCALE["jp-display"][0]}
    assert sizes["correct"] > ui_qt.TYPE_SCALE["previous"][0]


def test_study_shows_no_past_words_outside_the_previous_word(window):
    start_range(window, 1, 6)
    page = window.study_page
    first = page.session.current
    answer(window, first.kana)
    missed = page.session.current
    answer(window, "ちがう")
    previous = page.session.current
    answer(window, previous.kana)
    assert page.session.mistakes == 1
    assert page.expected_label.text() == previous.japanese
    for label in page.findChildren(QLabel):
        if page.feedback_card.isAncestorOf(label):
            continue
        for word in (first, missed, previous):
            for text in (word.japanese, word.kana, word.english):
                assert text not in label.text()


def bubble_states(page: ui_qt.StudyPage) -> list[str | None]:
    return [bubble.property("state") or None for bubble in page.bubbles]


@pytest.mark.parametrize("dark_mode", [False, True])
def test_session_tally_follows_each_answer(
    window, ticker, dark_mode, monkeypatch,
):
    monkeypatch.setattr(ui_qt, "system_dark", lambda: dark_mode)
    window.apply_theme()
    page = start_timed(window, 1, 10)
    session = page.session
    theme = window.theme
    counts = page.session_counts
    assert [counts[key].text() for key in ("right", "missed", "late")] == [
        "0", "0", "0",
    ]
    assert page.words_left.text() == "10 left"
    assert bubble_states(page) == [None] * 10

    first = session.current
    answer(window, first.kana)
    second = session.current
    answer(window, "ちがう")
    third = session.current
    run_out(page, ticker, 10)
    assert [counts[key].text() for key in ("right", "missed", "late")] == [
        "1", "1", "1",
    ]
    for key, state in (("right", "correct"), ("missed", "wrong")):
        assert text_color(counts[key]) == theme.state_color(state)
    assert text_color(counts["late"]) == theme.late
    assert page.words_left.text() == "9 left"
    assert bubble_states(page) == ["correct"] + [None] * 9

    done = [first.id]
    while not {second.id, third.id} <= set(done):
        word = session.current
        answer(window, word.kana)
        done.append(word.id)
        assert bubble_states(page) == labels.session_slots(page.results, 10)
    missed = {second.id: "wrong", third.id: "late"}
    states = [missed.get(key, "correct") for key in done]
    assert bubble_states(page) == states + [None] * (10 - len(done))
    image = page.map_holder.grab().toImage()
    for bubble, state in zip(page.bubbles, bubble_states(page), strict=True):
        color = theme.state_color(state) if state else theme.slot
        assert bubble.size() == QSize(22, 22)
        assert image.pixelColor(bubble.pos() + QPoint(11, 11)).name() == color
        assert image.pixelColor(bubble.pos()).name() != color
    answer_all(window)
    assert bubble_states(page) == labels.session_slots(page.results, 10)
    assert page.words_left.text() == "0 left"


def test_a_long_session_shares_bubbles_between_words(qapp, window):
    start_range(window, 1, 200)
    page = window.study_page
    qapp.processEvents()
    bubbles = list(page.bubbles)
    assert len(bubbles) == labels.MAX_SLOTS
    for index, bubble in enumerate(bubbles):
        assert page.session_map.getItemPosition(index)[:2] == divmod(index, 10)
        assert bubble.size() == QSize(22, 22)
        if index >= 10:
            assert bubble.y() - bubbles[index - 10].y() == 32
    for _ in range(200 // labels.MAX_SLOTS):
        answer(window, page.session.current.kana)
        assert bubble_states(page) == labels.session_slots(page.results, 200)
    assert page.bubbles == bubbles
    assert bubble_states(page) == ["correct"] + [None] * (labels.MAX_SLOTS - 1)


@pytest.mark.parametrize("size", [(1200, 760), (1000, 640), (620, 960)])
def test_previous_word_and_session_keep_their_height(qapp, window, size, words):
    window.resize(*size)
    breakfast = next(word.id for word in words if word.japanese == "朝ご飯")
    start_range(window, breakfast, breakfast + 1)
    page = window.study_page
    qapp.processEvents()
    band = page.band.geometry()
    assert band.height() > 0
    length = labels.MAX_ANSWER_LENGTH
    for text in ("あ" * length, "い" * length, "x"):
        word = page.session.current
        answer(window, text)
        assert page.also_label.isVisible() == (word.id == breakfast)
        if word.id == breakfast and len(text) == length:
            page.answer_label.grab()
            assert page.answer_label.toolTip() == text
        assert page.band.geometry() == band
        assert page.feedback_card.height() == page.session_card.height() == 234
        assert page.scroller.verticalScrollBar().maximum() == 0
        assert page.scroller.horizontalScrollBar().maximum() == 0


def test_long_spelling_wraps_without_moving_the_band(qapp, window, words):
    rank = next(word.id for word in words if word.japanese == "コンピューター")
    window.resize(840, 760)
    start_range(window, rank, rank)
    qapp.processEvents()
    page = window.study_page
    height = page.feedback_card.height()
    answer(window, "ちがう")
    spelling = page.expected_label
    assert spelling.text() == "コンピューター"
    needed = spelling.heightForWidth(spelling.width())
    assert spelling.height() >= needed > spelling.fontMetrics().height() + 1
    assert page.feedback_card.height() == height


def test_spelling_and_reading_fit_beside_their_captions(qapp, window, words):
    rank = next(word.id for word in words if word.japanese == "目覚まし時計")
    window.resize(576, 1100)
    start_range(window, rank, rank)
    answer(window, "ちがう")
    qapp.processEvents()
    page = window.study_page
    for label in (page.expected_label, page.kana_label):
        assert label.isVisible()
        assert label.height() >= label.heightForWidth(label.width())


def test_study_band_stacks_in_a_narrow_window(qapp, window):
    start_range(window, 1, 3)
    page = window.study_page
    feedback = page.feedback_card
    tally = page.session_card
    window.resize(1000, 640)
    qapp.processEvents()
    # The previous word, the wider, beside this session's tally.
    assert feedback.y() == tally.y()
    assert feedback.x() < tally.x() and feedback.width() > tally.width()
    window.resize(600, 640)
    qapp.processEvents()
    assert page.band.direction() == QBoxLayout.Direction.TopToBottom
    assert tally.y() > feedback.y() and tally.x() == feedback.x()
    window.resize(1000, 640)
    qapp.processEvents()
    assert page.band.direction() == QBoxLayout.Direction.LeftToRight
    assert page.answer_edit.hasFocus()


@pytest.mark.parametrize(
    ("spelling", "caption"), [("それ", "Hiragana"), ("テレビ", "Katakana")],
)
def test_kana_only_word_shows_one_reading(window, words, spelling, caption):
    word = next(w for w in words if w.japanese == spelling)
    start_range(window, word.id, word.id)
    answer(window, "ちがう")
    page = window.study_page
    assert page.expected_label.text() == spelling
    assert page.feedback_captions["expected"].text() == caption
    assert page.feedback_captions["expected"].isVisible()
    assert not page.kana_label.isVisible()
    assert not page.feedback_captions["kana"].isVisible()
    assert not page.feedback_captions["also"].isVisible()


def test_feedback_labels_each_value(window, words):
    rank = next(word.id for word in words if word.japanese == "朝ご飯")
    start_range(window, rank, rank)
    answer(window, "ちがう")
    page = window.study_page
    assert {
        key: caption.text() for key, caption in page.feedback_captions.items()
        if caption.isVisible()
    } == {
        "prompt": "English", "expected": "Kanji", "kana": "Hiragana",
        "answer": "Your answer", "also": "Also right",
    }
    assert page.also_label.text() == "朝食 [ちょうしょく]"
    assert page.expected_label.font().pointSizeF() == 33
    for key in ("prompt", "kana", "answer", "also"):
        assert page.feedback_values[key].font().pointSizeF() == 14


def test_shared_prompt_lists_the_other_word(window, words):
    asked = words.get(89)
    other = words.get(721)
    assert asked.english == other.english
    start_range(window, asked.id, asked.id)
    answer(window, asked.kana)
    page = window.study_page
    assert page.verdict_label.text() == "Right"
    assert page.expected_label.text() == asked.japanese
    assert page.also_label.isVisibleTo(page)
    assert page.feedback_captions["also"].isVisibleTo(page)
    assert page.also_label.text() == other.display


def test_other_word_for_a_shared_prompt_hides_the_asked_one(window):
    # だれ for どなた is right, but どなた comes back, and its answer is not
    # given away.
    start_range(window, 721, 721)
    answer(window, "だれ")
    page = window.study_page
    assert page.verdict_label.text() == "Comes back"
    assert page.note_label.isVisibleTo(page)
    assert page.note_label.text() == (
        "Right, that is 誰. Another word fits too and comes back."
    )
    assert page.verdict_label.property("state") == "again"
    # In the accent, as its dot on the results page.
    assert text_color(page.verdict_label) == window.theme.accent
    for widget in (page.expected_label, page.kana_label, page.also_label):
        assert not widget.isVisibleTo(page)
    for key in ("expected", "kana", "also"):
        assert not page.feedback_captions[key].isVisibleTo(page)
    assert "どなた" not in page.expected_label.text()
    assert "どなた" not in page.kana_label.text()
    assert page.previous_label.text() == "who"
    assert page.answer_label.text() == "だれ"
    assert window.stack.currentWidget() is page
    assert page.prompt_label.text() == "who"
    assert page.session.current.id == 721

    answer(window, "ちがう")
    assert page.verdict_label.text() == "Wrong"
    assert page.expected_label.isVisibleTo(page)
    assert page.expected_label.text() == "どなた"
    assert not page.note_label.isVisibleTo(page)
    # A kana-only word shows no reading under itself.
    assert not page.kana_label.isVisibleTo(page)


def test_stop_saves_and_shows_results(window, ctx):
    start_range(window, 1, 5)
    session = window.study_page.session
    answer(window, session.current.kana)
    answer(window, "ちがう")
    click(window.study_page.stop_button)
    results = window.results_page
    assert window.stack.currentWidget() is results
    assert results.title_label.text() == "Session stopped"
    assert results.values["words"].text() == "2 of 5"
    assert results.values["mistakes"].text() == "1"
    assert results.values["percent"].text() == "50%"
    assert results.subtitle_label.text().startswith(
        "Stopped after asking 2 of 5 words."
    )
    assert len(ctx.history()) == 1
    assert results.hasFocus()
    # Nothing on the results page opens as a window of its own.
    shown = [w for w in QApplication.topLevelWidgets() if w.isVisible()]
    assert shown == [window] and window.isActiveWindow()


def test_enter_presses_only_what_has_the_focus(window):
    # At launch Enter starts a session with the last settings.
    page = window.start_page
    assert page.start_button.hasFocus()
    press(page.start_button, Qt.Key.Key_Return)
    assert window.stack.currentWidget() is window.study_page

    answer_all(window)
    results = window.results_page
    assert window.stack.currentWidget() is results
    # The Enter that ended the session, pressed once more, changes nothing.
    press(window.focusWidget() or results, Qt.Key.Key_Return)
    assert window.stack.currentWidget() is results
    for _ in range(4):
        press(window.focusWidget() or results, Qt.Key.Key_Tab)
        if results.continue_button.hasFocus():
            break
    assert results.continue_button.hasFocus()
    press(results.continue_button, Qt.Key.Key_Return)
    assert window.stack.currentWidget() is page
    assert page.start_button.hasFocus()


@pytest.mark.parametrize("close", ["escape", "button"])
def test_enter_after_closing_progress_starts_a_session(window, close):
    # The focus went back to the Progress button, where Enter opened
    # Progress again.
    page = window.start_page
    click(window.progress_button)
    dialog = window.progress_dialog
    if close == "escape":
        press(dialog, Qt.Key.Key_Escape)
    else:
        click(dialog.close_button)
    assert window.progress_dialog is None
    # The window's focus widget: offscreen, closing a dialog doesn't make
    # the window active again.
    assert window.focusWidget() is page.start_button
    press(window.focusWidget(), Qt.Key.Key_Return)
    assert window.stack.currentWidget() is window.study_page
    assert window.progress_dialog is None


def test_enter_after_closing_progress_on_the_results_page(window):
    start_range(window, 1, 1)
    answer_all(window)
    results = window.results_page
    click(window.progress_button)
    press(window.progress_dialog, Qt.Key.Key_Escape)
    assert window.progress_dialog is None
    assert window.focusWidget() is results
    press(window.focusWidget(), Qt.Key.Key_Return)
    assert window.stack.currentWidget() is results
    assert window.progress_dialog is None


@pytest.mark.parametrize("name", ["words", "progress"])
def test_enter_opens_a_focused_words_or_progress(window, name):
    button = getattr(window, f"{name}_button")
    button.setFocus()
    press(button, Qt.Key.Key_Return)
    assert getattr(window, f"{name}_dialog") is not None


def test_start_page_choices_are_kept_on_close(window, ctx):
    page = window.start_page
    type_into(page.length_spin, "7")
    click_text(page.category_boxes[2])
    shortcut(window, "Ctrl+Q")
    assert not window.isVisible()
    saved = Settings.from_dict(ctx.store.load_settings())
    assert saved.length == 7
    assert saved.categories == {1, 2}


def test_a_bad_range_on_close_keeps_the_saved_one(window, ctx):
    page = window.start_page
    click(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, "abc")
    window.close()
    saved = Settings.from_dict(ctx.store.load_settings())
    assert saved.mode is Mode.RANGE
    assert (saved.range_start, saved.range_end) == (1, 10)


def test_closing_with_nothing_changed_writes_nothing(window, data_dir):
    window.close()
    assert not data_dir.exists()


def test_tab_skips_the_scroll_area(window):
    page = window.start_page
    page.start_button.setFocus()
    stops = []
    for _ in range(12):
        press(window.focusWidget(), Qt.Key.Key_Tab)
        stops.append(window.focusWidget())
    assert page.scroller not in stops
    assert page.mode_buttons[Mode.SRS] in stops
    assert page.length_spin in stops or page.length_spin.lineEdit() in stops


def test_stop_before_answering_goes_back(window, ctx):
    start_range(window, 1, 5)
    click(window.study_page.stop_button)
    assert window.stack.currentWidget() is window.start_page
    assert ctx.history() == []


def test_finish_then_continue_keeps_the_form(window, ctx):
    start_range(window, 4, 6)
    answer(window, "ちがう")
    answer_all(window, "japanese")

    results = window.results_page
    assert window.stack.currentWidget() is results
    assert results.title_label.text() == "Session complete"
    assert results.subtitle_label.text() == (
        "3 words, 75% of your answers right."
    )
    assert results.values["words"].text() == "3"
    assert results.values["answers"].text() == "4"
    assert results.values["first_try"].text() == "2"
    assert results.values["percent"].text() == "75%"
    assert not results.values["late"].isVisible()

    click(results.continue_button)
    page = window.start_page
    assert window.stack.currentWidget() is page
    assert page.mode is Mode.RANGE
    assert (page.from_edit.text(), page.to_edit.text()) == ("4", "6")
    assert page.stats["studied"].value_label.text() == "3"
    assert ctx.settings.range_start == 4

    click(page.start_button)
    assert window.study_page.session.total == 3
    assert_waiting(window.study_page)


def missed_lines(results: ui_qt.ResultsPage) -> list[list[str]]:
    lines = []
    for index in range(results.missed_rows.count()):
        row = results.missed_rows.itemAt(index).widget()
        cells = [row] if isinstance(row, QLabel) else row.findChildren(QLabel)
        lines.append([label.text() for label in cells])
    return lines


def word_pills(results: ui_qt.ResultsPage) -> list[tuple[list[str], str]]:
    pills = []
    for index in range(results.pills.count()):
        pill = results.pills.itemAt(index).widget()
        lines = sorted(pill.findChildren(QLabel), key=lambda label: label.y())
        pills.append((
            [label.text() for label in lines],
            pill.findChild(QFrame).property("state"),
        ))
    return pills


def test_results_list_missed_words_and_every_word(window, ticker):
    page = start_timed(window, 1, 3)
    session = page.session
    first = session.current
    answer(window, "ちがう")
    second = session.current
    assert second != first
    run_out(page, ticker, 10)
    answer_all(window)
    results = window.results_page
    assert window.stack.currentWidget() is results
    assert missed_lines(results) == [
        [first.display, first.english, labels.missed_count_text(1, 0)],
        [second.display, second.english, labels.missed_count_text(0, 1)],
    ]
    counts = [
        results.missed_rows.itemAt(index).widget().findChildren(QLabel)[2]
        for index in range(2)
    ]
    assert [text_color(label) for label in counts] == [
        window.theme.wrong, window.theme.late,
    ]
    pills = word_pills(results)
    assert pills[:2] == [
        ([first.kana, first.japanese], "wrong"),
        ([second.kana, second.japanese], "late"),
    ]
    assert len(pills) == 3 and pills[2][1] == "correct"
    pill = results.pills.itemAt(0).widget()
    reading, word = pill.findChildren(QLabel)
    assert reading.y() + reading.height() <= word.y()
    assert reading.font().pointSizeF() < word.font().pointSizeF()
    # 3 right of 5 answers: neither a good nor a low score, so no color.
    percent = results.values["percent"]
    assert percent.text() == "60%" and percent.property("state") == ""
    assert text_color(percent) == window.theme.text
    assert results.score_bar.value() == 60
    assert results.mode_label.text() == "Word range 1-3"
    assert not window.subtitle_label.text()


@pytest.mark.parametrize("spelling", ["それ", "テレビ"])
def test_kana_only_pill_has_no_second_reading(window, words, spelling):
    rank = next(word.id for word in words if word.japanese == spelling)
    start_range(window, rank, rank)
    answer(window, spelling)
    assert word_pills(window.results_page) == [([spelling], "correct")]


@pytest.mark.parametrize(
    ("size", "length", "misses"),
    [
        ((1200, 760), 20, 12),
        ((1000, 640), MAX_LENGTH, MAX_LENGTH),
        ((620, 960), MAX_LENGTH, MAX_LENGTH),
    ],
)
def test_long_results_keep_every_word_and_continue_in_reach(
    qapp, window, size, length, misses,
):
    window.resize(*size)
    start_range(window, 1, length)
    study = window.study_page
    asked = []
    while (word := study.session.current) is not None:
        text = word.kana
        if word not in asked:
            asked.append(word)
            if len(asked) <= misses:
                text = "ちがう"
        study.answer_edit.setText(text)
        study.submit()
    results = window.results_page
    assert window.stack.currentWidget() is results
    qapp.processEvents()
    assert len(asked) == length
    assert missed_lines(results) == [
        [word.display, word.english, "1 miss"] for word in asked[:misses]
    ]
    assert word_pills(results) == [
        (
            [word.japanese] if word.kana == word.japanese
            else [word.kana, word.japanese],
            "wrong" if index < misses else "correct",
        )
        for index, word in enumerate(asked)
    ]
    if length == MAX_LENGTH:
        assert results.values["percent"].property("state") == "late"

    button = results.continue_button
    pos = button.mapTo(results, QPoint())
    assert 0 <= pos.y() <= results.height() - button.height()
    assert results.scroller.verticalScrollBar().maximum() == 0
    assert results.hasFocus()
    for _ in range(4):
        press(window.focusWidget(), Qt.Key.Key_Tab)
        if button.hasFocus():
            break
    assert button.hasFocus()
    for area, layout in (
        (results.missed_scroller, results.missed_rows),
        (results.session_scroller, results.pills),
    ):
        bar = area.verticalScrollBar()
        assert bar.value() == 0
        if length == MAX_LENGTH:
            assert bar.maximum() > 0
            wheel(area.viewport(), 2)
            assert bar.value() > 0
            bar.setValue(0)
            assert area.focusPolicy() & Qt.FocusPolicy.TabFocus
            area.setFocus()
            press(area, Qt.Key.Key_PageDown)
            assert bar.value() > 0
        bar.setValue(bar.maximum())
        qapp.processEvents()
        last = layout.itemAt(layout.count() - 1).widget()
        point = last.mapTo(area.viewport(), QPoint())
        assert 0 <= point.y() <= area.viewport().height() - last.height()
        assert area.horizontalScrollBar().maximum() == 0
        assert button.mapTo(results, QPoint()) == pos

    results.show_summary(
        study.session.summary, study.results, results.mode_label.text(),
    )
    qapp.processEvents()
    assert results.missed_scroller.verticalScrollBar().value() == 0
    assert results.session_scroller.verticalScrollBar().value() == 0
    click(button)
    assert window.stack.currentWidget() is window.start_page


def test_short_results_fit_without_taking_focus(qapp, window, real_fonts):
    window.resize(1200, 760)
    start_range(window, 1, 3)
    answer(window, "ちがう")
    answer_all(window)
    results = window.results_page
    qapp.processEvents()
    for area in (
        results.score_scroller, results.missed_scroller,
        results.session_scroller,
    ):
        assert area.verticalScrollBar().maximum() == 0
        assert area.focusPolicy() == Qt.FocusPolicy.NoFocus
    row = results.missed_rows.itemAt(0).widget()
    assert results.missed_scroller.viewport().height() == row.height()
    assert row.height() == row.heightForWidth(row.width())
    for tile in results.tiles.values():
        assert results.side.isAncestorOf(tile)
        if tile.isVisible():
            assert card_color(tile) == window.theme.raised
    tiles = results.tiles
    assert tiles["words"].y() == tiles["first_try"].y()
    assert tiles["answers"].y() == tiles["mistakes"].y()
    assert tiles["words"].y() < tiles["answers"].y()
    assert tiles["words"].x() == tiles["answers"].x()


def test_results_after_a_clean_session(window):
    start_range(window, 1, 2)
    answer_all(window)
    results = window.results_page
    assert missed_lines(results) == [[labels.NOTHING_MISSED]]
    assert [state for _, state in word_pills(results)] == ["correct"] * 2
    percent = results.values["percent"]
    assert percent.property("state") == "correct"
    assert text_color(percent) == window.theme.right
    assert results.names["percent"].text() == labels.PERCENT_CAPTION
    # A finished session that saved needs no sentence; the score says it.
    assert not results.subtitle_label.isVisibleTo(results)


def test_flow_layout_wraps_onto_new_lines(qapp):
    holder = QWidget()
    flow = ui_qt.FlowLayout(8)
    holder.setLayout(flow)
    items = []
    for _ in range(7):
        item = QFrame()
        item.setFixedSize(60, 20)
        flow.addWidget(item)
        items.append(item)
    holder.show()
    # Three to a line: 3 * 60 + 2 * 8.
    assert flow.hasHeightForWidth()
    assert flow.heightForWidth(196) == 3 * 20 + 2 * 8
    holder.resize(196, flow.heightForWidth(196))
    qapp.processEvents()
    assert [item.y() for item in items] == [0, 0, 0, 28, 28, 28, 56]
    assert [item.x() for item in items[:4]] == [0, 68, 136, 0]
    # A pixel less leaves room for two.
    assert flow.heightForWidth(195) == 4 * 20 + 3 * 8
    holder.resize(400, 100)
    qapp.processEvents()
    assert {item.y() for item in items} == {0, 28}
    # Never narrower than its widest item.
    assert flow.minimumSize().width() == 60
    holder.deleteLater()


def test_save_failure_while_studying(
    window, ctx, monkeypatch, callback_errors,
):
    start_range(window, 1, 3)
    page = window.study_page
    session = page.session
    word = session.current
    real = ctx.store.save_progress

    def broken(progress):
        raise StoreError("disk full")

    monkeypatch.setattr(ctx.store, "save_progress", broken)
    answer(window, word.kana)
    assert window.message.windowTitle() == "Problem with the data folder"
    assert "disk full" in message_text(window)
    assert callback_errors == []
    click_ok(window)

    # Nothing moved on: the same word, the answer still typed.
    assert session.current == word and session.answers == 0
    assert page.prompt_label.text() == word.english
    assert page.answer_edit.text() == word.kana
    monkeypatch.setattr(ctx.store, "save_progress", real)
    press(page.answer_edit, Qt.Key.Key_Return)
    assert session.answers == 1 and session.done == 1
    assert ctx.store.get_progress(word.id).seen == 1


def test_failed_history_row_still_shows_the_results(
    window, ctx, monkeypatch,
):
    start_range(window, 1, 1)

    def broken(record):
        raise StoreError("disk full")

    monkeypatch.setattr(ctx.store, "add_session", broken)
    word = window.study_page.session.current
    answer(window, word.kana)
    assert "disk full" in message_text(window)
    results = window.results_page
    assert window.stack.currentWidget() is results
    assert "could not be added to your history" in (
        results.subtitle_label.text()
    )
    # The answer that ended the session counted, so it is listed.
    assert word_pills(results) == [([word.kana, word.japanese], "correct")]
    assert window.study_page.verdict_label.property("state") == "correct"
    click_ok(window)


# ----------------------------------------------------------------------
# Progress dialog
# ----------------------------------------------------------------------


def finish_one_session(window: ui_qt.MainWindow) -> None:
    start_range(window, 1, 1)
    answer_all(window)
    assert window.stack.currentWidget() is window.results_page


def test_progress_on_an_empty_history(qapp, window):
    click(window.progress_button)
    dialog = window.progress_dialog
    assert dialog.isVisible()
    assert dialog.canvas is None and dialog.table is None
    assert dialog.empty_label.isVisible()
    assert dialog.empty_label.text() == "No sessions yet"
    assert dialog.close_button.hasFocus()
    press(dialog, Qt.Key.Key_Escape)
    assert window.progress_dialog is None


def test_progress_leaves_the_window_free(qapp, window):
    # A modal Progress made Qt ignore closing the main window.
    click(window.progress_button)
    dialog = window.progress_dialog
    assert not dialog.isModal()
    window.close()
    qapp.processEvents()
    assert not window.isVisible()
    assert window.progress_dialog is None


def test_progress_after_the_first_session(qapp, window):
    start_range(window, 1, 2)
    answer_all(window)
    click(window.progress_button)

    dialog = window.progress_dialog
    table = dialog.table
    assert table.isVisible() and table.rowCount() == 1
    cells = [table.item(0, column).text() for column in range(6)]
    assert cells == ["2026-10-06 09:00", "Range 1-2", "2", "0", "0", "100%"]

    assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    item = table.item(0, 1)
    assert not item.flags() & Qt.ItemFlag.ItemIsEditable
    rect = table.visualItemRect(item)
    QTest.mouseDClick(table.viewport(), LEFT, NO_MODIFIER, rect.center())
    press(table, Qt.Key.Key_F2)
    assert table.state() != QAbstractItemView.State.EditingState

    click(dialog.close_button)
    assert window.progress_dialog is None
    click(window.progress_button)
    assert window.progress_dialog.isVisible()


def test_progress_shows_tiles_chart_and_history(qapp, demo_window):
    click(demo_window.progress_button)
    dialog = demo_window.progress_dialog
    assert list(dialog.stats.tiles) == list(labels.PROGRESS_STATS)
    # Smaller numbers than on the start page, which leaves the chart room.
    number = dialog.stats.tiles["studied"].value_label
    start_number = demo_window.start_page.stats["studied"].value_label
    assert number.font().pointSizeF() < start_number.font().pointSizeF()
    canvas, table = dialog.canvas, dialog.table
    chart_card, history_card = canvas.parentWidget(), table.parentWidget()
    for card in (chart_card, history_card):
        assert card.property("role") == "card"
    eyebrows = [label.text() for label in chart_card.findChildren(QLabel)]
    assert eyebrows == [labels.CHART_TITLE.upper()]
    # The chart across the full width, the history under it.
    assert chart_card.width() == history_card.width()
    assert chart_card.y() < history_card.y()
    assert table.columnCount() == len(labels.HISTORY_COLUMNS) == 6
    assert not table.showGrid()
    look = demo_window.theme
    figure = canvas.figure
    assert to_hex(figure.get_facecolor()) == look.surface
    # The card names the chart, so the axes keep no title of their own.
    assert all(not axes.get_title(loc="left") for axes in figure.axes)


def test_chart_gets_a_font_that_is_installed(
    qapp, demo_window, monkeypatch, real_fonts,
):
    # The first family asked for is missing, as Segoe UI Variable is on
    # Windows 10.
    missing = QFont(qapp.font())
    missing.setFamilies(["No Such Sans", *qapp.font().families()])
    monkeypatch.setattr(ui_qt, "_interface_font", missing)
    original = qapp.font()
    qapp.setFont(missing)
    fonts = []
    build_chart = demo_window.ctx.build_chart

    def spy(**kwargs):
        fonts.append(kwargs["font"])
        return build_chart(**kwargs)

    monkeypatch.setattr(demo_window.ctx, "build_chart", spy)
    try:
        click(demo_window.progress_button)
    finally:
        qapp.setFont(original)
    assert fonts and fonts[0] in QFontDatabase.families()


def test_progress_lists_newest_first(demo_window, demo_ctx):
    click(demo_window.progress_button)
    table = demo_window.progress_dialog.table
    history = demo_ctx.history()
    assert table.rowCount() == len(history) > 10
    newest = history[-1].finished.strftime("%Y-%m-%d %H:%M")
    assert table.item(0, 0).text() == newest


def test_progress_opens_once(demo_window):
    demo_window.open_progress()
    first = demo_window.progress_dialog
    demo_window.open_progress()
    assert demo_window.progress_dialog is first


def test_open_progress_counts_follow_each_answer(qapp, window):
    click(window.progress_button)
    tiles = window.progress_dialog.stats.tiles
    assert tiles["studied"].value_label.text() == "0"
    start_range(window, 1, 2)
    answer(window, window.study_page.session.current.kana)
    assert tiles["studied"].value_label.text() == "1"


def test_open_progress_follows_new_sessions(qapp, window, ctx):
    click(window.progress_button)
    dialog = window.progress_dialog
    assert dialog.table is None
    finish_one_session(window)
    # Updated as soon as the session is saved, and again on Progress.
    assert window.progress_dialog is dialog
    assert dialog.table is not None and dialog.table.rowCount() == 1
    assert dialog.empty_label is None
    click(window.results_page.continue_button)
    finish_one_session(window)
    click(window.progress_button)
    assert window.progress_dialog is dialog
    assert dialog.table.rowCount() == len(ctx.history()) == 2


# ----------------------------------------------------------------------
# Words dialog
# ----------------------------------------------------------------------


def open_words(window: ui_qt.MainWindow) -> ui_qt.WordsDialog:
    click(window.words_button)
    dialog = window.words_dialog
    assert dialog is not None and dialog.isVisible()
    return dialog


def shown(dialog: ui_qt.WordsDialog, title: str) -> list[str]:
    """The `title` column of every row the table shows, top to bottom."""
    proxy, column = dialog.proxy, COLUMN[title]
    return [proxy.index(row, column).data() for row in range(proxy.rowCount())]


def shown_row(dialog: ui_qt.WordsDialog, row: int) -> dict[str, str]:
    proxy = dialog.proxy
    return {
        title: proxy.index(row, column).data()
        for title, column in COLUMN.items()
    }


def pick(box: QComboBox, text: str) -> None:
    assert box.isVisible() and box.isEnabled(), box
    index = box.findText(text)
    assert index >= 0, text
    box.setCurrentIndex(index)
    QApplication.processEvents()


def show(dialog: ui_qt.WordsDialog, text: str) -> None:
    """Click the Show strip's segment named `text`."""
    buttons = [
        button for button in dialog.show_buttons.values()
        if button.text() == text
    ]
    assert len(buttons) == 1, text
    click(buttons[0])


def shown_choice(dialog: ui_qt.WordsDialog) -> str:
    """The Show segment that is checked."""
    return dialog.show_buttons[dialog.show_strip.checked].text()


def search(dialog: ui_qt.WordsDialog, text: str) -> None:
    """Replace the search text, committed the way an input method does."""
    edit = dialog.search_edit
    edit.setFocus()
    edit.selectAll()
    ime_commit(edit, text)


def click_header(table: QTableView, title: str) -> None:
    header = table.horizontalHeader()
    column = COLUMN[title]
    left = header.sectionViewportPosition(column)
    width = header.sectionSize(column)
    click(header.viewport(), QPoint(left + width // 2, header.height() // 2))


def test_words_and_progress_buttons_on_every_page(window):
    button = window.words_button
    assert button.text() == "Words"
    assert button.toolTip() == labels.WORDS_TOOLTIP
    assert window.progress_button.text() == "Progress"
    # One pair, in the window's top row, as in the GTK header bar.
    for page in (window.start_page, window.study_page, window.results_page):
        assert not page.isAncestorOf(button)
        assert not page.isAncestorOf(window.progress_button)
    dialog = open_words(window)
    assert dialog.windowTitle() == "Words"
    click(dialog.close_button)
    assert window.words_dialog is None
    start_range(window, 1, 1)
    assert button.isVisible() and window.progress_button.isVisible()
    # The running session is named between them.
    assert window.subtitle_label.text() == "Word range 1-1"
    answer_all(window)
    assert window.stack.currentWidget() is window.results_page
    assert window.subtitle_label.text() == ""
    click(window.words_button)
    assert window.words_dialog.isVisible()


def test_words_opens_once(demo_window):
    first = open_words(demo_window)
    click(demo_window.words_button)
    demo_window.open_words()
    assert demo_window.words_dialog is first


def test_words_open_on_studied_words_by_rank(demo_window, demo_ctx):
    dialog = open_words(demo_window)
    assert shown_choice(dialog) == "Studied"
    assert dialog.group_box.currentText() == "All"
    assert dialog.search_edit.hasFocus()
    studied = [
        str(row.word.id) for row in demo_ctx.word_rows()
        if row.status is not Status.NEW
    ]
    assert len(studied) == demo_ctx.overview().studied > 10
    assert shown(dialog, "#") == studied
    assert dialog.count_label.text() == f"{len(studied)} of 999 words"
    header = dialog.table.horizontalHeader()
    assert header.sortIndicatorSection() == COLUMN["#"]
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    # Titles and cells left-aligned, as in the GTK version.
    assert header.defaultAlignment() & Qt.AlignmentFlag.AlignLeft


def test_words_before_anything_is_studied(window):
    dialog = open_words(window)
    assert dialog.views.currentWidget() is dialog.empty_state
    assert dialog.empty_label.text() == "No studied words yet"
    assert dialog.empty_hint.text() == "Pick All to see the whole list."
    assert dialog.count_label.text() == "0 of 999 words"
    show(dialog, "All")
    assert dialog.table.isVisible()
    assert dialog.count_label.text() == "999 of 999 words"
    assert shown_row(dialog, 0) == {
        "#": "1", "Word": "行く", "Kana": "いく", "English": "go",
        "Status": "New", "Accuracy": "-", "Next review": "-", "Gap": "-",
        "Seen": "0", "Last seen": "-", "Ease": "-",
    }


def ends_on_a_column(dialog: ui_qt.WordsDialog) -> bool:
    """Whether the table's view ends where a column does."""
    header = dialog.table.horizontalHeader()
    page = dialog.table.viewport().width()
    return any(
        header.sectionPosition(column) + header.sectionSize(column) == page
        for column in range(COLUMN["English"], len(COLUMN))
    )


def test_words_columns_fit_as_in_gtk(qapp, demo_window, real_fonts):
    dialog = open_words(demo_window)
    # GTK's default size: the window's, less the margins around a dialog.
    dialog.resize(ui_qt.WINDOW_SIZE - ui_qt.DIALOG_MARGINS)
    qapp.processEvents()
    header = dialog.table.horizontalHeader()
    # Word and Kana in the larger Japanese font, narrower than their
    # longest text, which a tooltip gives in full.
    font = dialog.proxy.index(0, COLUMN["Word"]).data(Qt.ItemDataRole.FontRole)
    assert font.pointSizeF() == ui_qt.TYPE_SCALE["jp-cell"][0]
    metrics = QFontMetrics(font)
    for title in ("Word", "Kana"):
        texts = [cells[COLUMN[title]] for cells in dialog.model.cells]
        longest = max(map(metrics.horizontalAdvance, texts))
        assert header.sectionSize(COLUMN[title]) < longest
        cell = dialog.proxy.index(0, COLUMN[title])
        assert cell.data(Qt.ItemDataRole.ToolTipRole) == cell.data()
    # The same eight columns as GTK at the default size, English taking
    # what they leave.
    gap = COLUMN["Gap"]
    page = dialog.table.viewport().width()
    assert header.sectionPosition(gap) + header.sectionSize(gap) == page
    assert header.sectionSize(COLUMN["English"]) >= ui_qt.ENGLISH_MIN_WIDTH
    # Fitted again on a resize.
    english = header.sectionSize(COLUMN["English"])
    dialog.resize(dialog.width() - 60, dialog.height())
    qapp.processEvents()
    assert header.sectionSize(COLUMN["English"]) != english
    assert ends_on_a_column(dialog)


def test_words_group_box_is_as_wide_as_its_choice(demo_window):
    box = open_words(demo_window).group_box
    narrow = box.width()
    pick(box, "Intermediate")
    QApplication.processEvents()
    assert box.width() > narrow
    pick(box, "All")
    QApplication.processEvents()
    assert box.width() == narrow


def test_words_search(window, words):
    dialog = open_words(window)
    show(dialog, "All")
    type_into(dialog.search_edit, "42")
    assert shown(dialog, "#") == ["42"]
    search(dialog, "４２")
    assert shown(dialog, "#") == ["42"]
    search(dialog, "ミル")
    assert shown(dialog, "Kana") == ["みる"]
    search(dialog, "見")
    expected = [str(word.id) for word in words if "見" in word.japanese]
    assert shown(dialog, "#") == expected and len(expected) > 3
    type_into(dialog.search_edit, "SEE")
    english = shown(dialog, "English")
    assert "see, look at" in english
    assert all("see" in text.casefold() for text in english)

    type_into(dialog.search_edit, "zzz")
    assert dialog.views.currentWidget() is dialog.empty_state
    assert dialog.empty_label.text() == "No matching words"
    hint = dialog.empty_hint.text()
    assert hint == "Search by kanji, kana, English or rank."
    dialog.search_edit.clear()
    assert dialog.count_label.text() == "999 of 999 words"


def test_words_show_follows_the_progress_tiles(demo_window, demo_ctx):
    dialog = open_words(demo_window)
    overview = demo_ctx.overview()
    counts = {
        "Studied": overview.studied,
        "Due": overview.due,
        "Difficult": overview.difficult,
        "Mastered": overview.mastered,
        "New": 999 - overview.studied,
        "All": 999,
    }
    buttons = dialog.show_buttons
    assert [button.text() for button in buttons.values()] == list(counts)
    assert dialog.show_strip.group.exclusive()
    for name, count in counts.items():
        show(dialog, name)
        assert len(shown(dialog, "#")) == count > 0, name
        assert dialog.count_label.text() == f"{count} of 999 words"
        assert shown_choice(dialog) == name
        assert sum(button.isChecked() for button in buttons.values()) == 1
    show(dialog, "Due")
    assert set(shown(dialog, "Status")) == {"Due"}
    assert all(
        text == "today" or text.endswith("overdue")
        for text in shown(dialog, "Next review")
    )


def test_words_filters_stack_in_a_narrow_dialog(qapp, demo_window, real_fonts):
    dialog = open_words(demo_window)
    dialog.resize(900, 560)
    qapp.processEvents()
    search, strip = dialog.search_edit, dialog.show_strip
    assert search.y() == strip.y() and search.x() < strip.x()
    dialog.resize(560, 560)
    qapp.processEvents()
    assert strip.y() > search.y()
    assert strip.width() <= dialog.width()
    # The status column draws chips, not plain text.
    delegate = dialog.table.itemDelegateForColumn(COLUMN["Status"])
    assert isinstance(delegate, ui_qt.StatusChipDelegate)


def test_words_group_filter(window, words):
    dialog = open_words(window)
    show(dialog, "All")
    groups = [dialog.group_box.itemText(i) for i in range(6)]
    assert groups == [
        "All", "Beginner", "Elementary", "Intermediate", "Advanced", "Expert",
    ]
    pick(dialog.group_box, "Expert")
    expected = [str(word.id) for word in words if word.category == 5]
    assert shown(dialog, "#") == expected and len(expected) == 200
    # Search and group narrow together.
    search(dialog, "見")
    assert shown(dialog, "#") == [
        str(word.id) for word in words
        if word.category == 5 and "見" in word.japanese
    ]
    show(dialog, "Mastered")
    assert dialog.empty_label.text() == "No matching words"
    assert dialog.empty_hint.text() == "Pick All to see the whole list."


def test_words_sort_numbers_as_numbers(demo_window):
    dialog = open_words(demo_window)
    show(dialog, "All")
    table = dialog.table
    header = table.horizontalHeader()
    click_header(table, "#")
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    ranks = [int(text) for text in shown(dialog, "#")]
    assert ranks[:3] == [1000, 999, 998]
    assert ranks == sorted(ranks, reverse=True)

    click_header(table, "Accuracy")
    assert header.sortIndicatorSection() == COLUMN["Accuracy"]
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    cells = shown(dialog, "Accuracy")
    answered = [text for text in cells if text != "-"]
    # New words come last, the rest by percent, ties in rank order.
    assert cells[len(answered):] == ["-"] * (len(cells) - len(answered))
    percents = [int(text.split("%")[0]) for text in answered]
    # 100 next to two-digit values tells a numeric sort from a text one.
    assert 100 in percents and min(percents) < 50 and len(set(percents)) > 3
    ranks = [int(text) for text in shown(dialog, "#")[:len(answered)]]
    pairs = list(zip(percents, ranks, strict=True))
    assert pairs == sorted(pairs)

    click_header(table, "Accuracy")
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    cells = shown(dialog, "Accuracy")
    # New words stay last, and ties stay in rank order.
    assert cells[len(answered):] == ["-"] * (len(cells) - len(answered))
    percents = [int(text.split("%")[0]) for text in cells[:len(answered)]]
    ranks = [int(text) for text in shown(dialog, "#")[:len(answered)]]
    pairs = list(zip(percents, ranks, strict=True))
    assert pairs == sorted(pairs, key=lambda pair: (-pair[0], pair[1]))


def test_words_follow_each_answer(window):
    dialog = open_words(window)
    show(dialog, "All")
    click_header(dialog.table, "#")
    show(dialog, "Studied")
    pick(dialog.group_box, "Beginner")
    # In the English of both words asked, これ and それ.
    type_into(dialog.search_edit, "th")
    start_range(window, 5, 6)
    session = window.study_page.session
    first = session.current
    answer(window, first.kana)
    # Updated as each answer is saved, with the session still going.
    assert window.stack.currentWidget() is window.study_page
    assert window.words_dialog is dialog
    assert shown(dialog, "#") == [str(first.id)]
    row = shown_row(dialog, 0)
    assert row["Status"] == "Learning"
    assert row["Accuracy"] == "100% (1/0)"
    assert row["Next review"] == "tomorrow"
    assert row["Seen"] == "1"
    assert dialog.count_label.text() == "1 of 999 words"

    second = session.current
    answer(window, "ちがう")
    # Search, filters and sort are as they were.
    ranks = sorted((first.id, second.id), reverse=True)
    assert shown(dialog, "#") == [str(rank) for rank in ranks]
    header = dialog.table.horizontalHeader()
    assert header.sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
    assert dialog.search_edit.text() == "th"
    assert dialog.group_box.currentText() == "Beginner"
    assert shown_choice(dialog) == "Studied"


def test_words_follow_the_day(window, ctx, clock):
    tomorrow = clock().date() + timedelta(days=1)
    ctx.store.save_progress(Progress(
        word_id=1, interval=1, reps=1, due=tomorrow, seen=1, correct=1,
    ))
    dialog = open_words(window)
    assert shown_row(dialog, 0)["Next review"] == "tomorrow"
    show(dialog, "Due")
    assert dialog.empty_label.text() == "Nothing due today"
    clock.advance(hours=15)
    window._day_ended()
    assert shown(dialog, "#") == ["1"]
    row = shown_row(dialog, 0)
    assert row["Status"] == "Due" and row["Next review"] == "today"


def test_words_follow_every_midnight_on_any_page(window, clock):
    dialog = open_words(window)
    finish_one_session(window)
    show(dialog, "Due")
    assert dialog.empty_label.text() == "Nothing due today"
    clock.advance(hours=15)
    window._day_ended()
    assert shown(dialog, "#") == ["1"]
    # Set again for the next midnight, though Start isn't showing.
    timer = window._midnight
    assert timer.isActive()
    assert timer.interval() == (24 * 3600 + 1) * 1000


def test_words_are_read_again_when_activated_on_a_new_day(window, ctx, clock):
    tomorrow = clock().date() + timedelta(days=1)
    ctx.store.save_progress(Progress(
        word_id=1, interval=1, reps=1, due=tomorrow, seen=1, correct=1,
    ))
    dialog = open_words(window)
    dialog.activateWindow()
    QApplication.processEvents()
    assert dialog.isActiveWindow()
    # Asleep past midnight, so the timer hasn't fired yet.
    clock.advance(days=1)
    QApplication.sendEvent(dialog, QEvent(QEvent.Type.ActivationChange))
    row = shown_row(dialog, 0)
    assert row["Status"] == "Due" and row["Next review"] == "today"


def test_words_keep_their_rows_when_a_refresh_fails(
    window, ctx, monkeypatch,
):
    dialog = open_words(window)
    show(dialog, "All")
    statuses = shown(dialog, "Status")

    def broken():
        raise StoreError("disk gone")

    monkeypatch.setattr(ctx, "word_rows", broken)
    start_range(window, 1, 2)
    answer(window, window.study_page.session.current.kana)
    assert "disk gone" in message_text(window)
    assert window.words_dialog is dialog and dialog.isVisible()
    assert shown(dialog, "Status") == statuses
    click_ok(window)


@pytest.mark.parametrize("close", ["escape", "ctrl+w", "button"])
def test_words_close_keys(window, close):
    page = window.start_page
    dialog = open_words(window)
    if close == "escape":
        press(dialog.search_edit, Qt.Key.Key_Escape)
    elif close == "ctrl+w":
        shortcut(dialog, "Ctrl+W")
    else:
        click(dialog.close_button)
    assert window.words_dialog is None
    assert window.isVisible()
    assert window.focusWidget() is page.start_button


def test_enter_in_words_presses_only_a_focused_button(window):
    dialog = open_words(window)
    type_into(dialog.search_edit, "go")
    press(dialog.search_edit, Qt.Key.Key_Return)
    assert window.words_dialog is dialog
    dialog.table.setFocus()
    press(dialog.table, Qt.Key.Key_Return)
    assert window.words_dialog is dialog
    dialog.close_button.setFocus()
    press(dialog.close_button, Qt.Key.Key_Return)
    assert window.words_dialog is None


def test_words_leave_the_window_free(qapp, window):
    dialog = open_words(window)
    assert not dialog.isModal()
    window.close()
    qapp.processEvents()
    assert not window.isVisible()
    assert window.words_dialog is None


def test_words_cells_are_read_only(demo_window):
    dialog = open_words(demo_window)
    table = dialog.table
    assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    index = dialog.proxy.index(0, COLUMN["English"])
    text = index.data()
    assert not index.flags() & Qt.ItemFlag.ItemIsEditable
    rect = table.visualRect(index)
    QTest.mouseDClick(table.viewport(), LEFT, NO_MODIFIER, rect.center())
    press(table, Qt.Key.Key_F2)
    assert table.state() != QAbstractItemView.State.EditingState
    assert index.data() == text


def test_words_status_colors_follow_the_theme(qapp, demo_window):
    dialog = open_words(demo_window)
    proxy = dialog.proxy

    show(dialog, "All")

    def chip(name: str) -> tuple[str, str]:
        """A status cell's chip: background and text color."""
        index = proxy.index(
            shown(dialog, "Status").index(name), COLUMN["Status"],
        )
        back = index.data(ui_qt.WordTableModel.CHIP_ROLE)
        fore = index.data(Qt.ItemDataRole.ForegroundRole)
        return back.name(), fore.name()

    def assert_colors(dark: bool) -> None:
        tokens = colors.tokens(dark)
        expected = {
            "New": ("raised", "muted"),
            "Learning": ("accent_tint", "accent"),
            "Due": ("late_tint", "late"),
            "Difficult": ("wrong_tint", "wrong"),
            "Mastered": ("right_tint", "right"),
        }
        for name, (back, fore) in expected.items():
            assert chip(name) == (tokens[back], tokens[fore]), name
            ratio = colors.contrast(tokens[fore], tokens[back])
            assert ratio >= colors.LEGIBLE, name

    assert_colors(dark=False)
    original = QPalette(qapp.palette())
    try:
        qapp.setPalette(dark_palette())
        qapp.processEvents()
        assert_colors(dark=True)
    finally:
        qapp.setPalette(original)
        qapp.processEvents()
    assert_colors(dark=False)


def test_unreadable_words_show_a_message(window, ctx, monkeypatch):
    def broken():
        raise StoreError("disk gone")

    monkeypatch.setattr(ctx, "word_rows", broken)
    click(window.words_button)
    assert window.words_dialog is None
    assert "disk gone" in message_text(window)
    click_ok(window)


# ----------------------------------------------------------------------
# Answer timer
# ----------------------------------------------------------------------


def activate(widget: QWidget) -> None:
    widget.activateWindow()
    QApplication.processEvents()
    assert widget.isActiveWindow()


def start_timed(
    window: ui_qt.MainWindow,
    start: int,
    end: int,
    level: TimerLevel = TimerLevel.MEDIUM,
) -> ui_qt.StudyPage:
    """Turn the timer on at `level` and start a range drill."""
    page = window.start_page
    click(page.timer_check)
    pick(page.timer_box, labels.TIMER_LEVELS[level])
    start_range(window, start, end)
    study = window.study_page
    # An inactive window holds the timer, so nothing would ever run out.
    assert window.isActiveWindow()
    assert study.countdown.running
    return study


def run_out(page: ui_qt.StudyPage, ticker, seconds: float) -> None:
    """Let `seconds` pass and tick, before the real timer gets a turn."""
    ticker.advance(seconds)
    page.tick()


def test_timer_box_follows_the_check(window):
    page = window.start_page
    check, box = page.timer_check, page.timer_box
    assert not check.isChecked() and not box.isEnabled()
    assert box.currentText() == "Medium, 10 s"
    items = [box.itemText(index) for index in range(box.count())]
    assert items == ["Easy, 15 s", "Medium, 10 s", "Hard, 5 s"]
    assert check.toolTip() == labels.TIMER_HINT
    assert box.accessibleName() == labels.TIMER_LEVEL_TITLE
    click(check)
    assert check.isChecked() and box.isEnabled()
    click(check)
    assert not box.isEnabled()


def test_timer_row_shows_in_every_mode(window):
    page = window.start_page
    for mode in (Mode.RANGE, Mode.DIFFICULT, Mode.SRS):
        click(page.mode_buttons[mode])
        assert page.timer_check.isVisibleTo(page)
        assert page.timer_box.isVisibleTo(page)


def test_timer_choice_is_saved_and_restored(qapp, window, ctx):
    page = window.start_page
    click(page.timer_check)
    pick(page.timer_box, "Hard, 5 s")
    shortcut(window, "Ctrl+Q")
    saved = Settings.from_dict(ctx.store.load_settings())
    assert saved.timer and saved.timer_level is TimerLevel.HARD
    again = _open_window(qapp, ctx)
    try:
        page = again.start_page
        assert page.timer_check.isChecked() and page.timer_box.isEnabled()
        assert page.timer_box.currentText() == "Hard, 5 s"
    finally:
        _close_window(qapp, again)


def test_wheel_leaves_the_timer_level_alone_until_it_has_focus(window):
    page = window.start_page
    box = page.timer_box
    click(page.timer_check)
    page.start_button.setFocus()
    event = wheel(box, 1)
    assert box.currentText() == "Medium, 10 s" and not event.isAccepted()
    box.setFocus()
    wheel(box, 1)
    assert box.currentText() == "Hard, 5 s"


def test_start_page_fits_without_scrolling(qapp, window):
    window.resize(ui_qt.WINDOW_SIZE)
    page = window.start_page
    # Going from one column to two takes the layout more than one pass.
    wait_for(lambda: page.scroller.verticalScrollBar().maximum() == 0)
    assert page.mode is Mode.SRS and page.timer_row.isVisible()
    # Two columns: the day's numbers and Start beside the settings.
    side = page.side
    assert side.width() == ui_qt.SIDE_WIDTH
    assert side.x() < page.options.x()
    start = page.start_button.mapTo(window, QPoint(0, 0))
    assert start.y() + page.start_button.height() <= window.height()


def test_start_page_scrolls_as_one_column_when_narrow(qapp, window):
    page = window.start_page
    page.start_button.setFocus()
    window.resize(600, 640)
    qapp.processEvents()
    assert page.scroller.isAncestorOf(page.side)
    # The side column goes first, over the settings.
    side_top = page.side.mapTo(window, QPoint(0, 0)).y()
    assert side_top < page.mode_strip.mapTo(window, QPoint(0, 0)).y()
    assert page.start_button.hasFocus()
    window.resize(ui_qt.WINDOW_SIZE)
    qapp.processEvents()
    assert page.side.x() < page.options.x()
    assert page.start_button.hasFocus()


def test_timer_bar_hidden_without_timer(window):
    start_range(window, 1, 3)
    page = window.study_page
    assert page.countdown is None
    assert not page.timer_bar.isVisibleTo(page)
    assert not page._tick_timer.isActive()
    answer(window, "ちがう")
    assert page.countdown is None and page.session.late == 0


def test_timer_works_in_every_mode(demo_window, ticker):
    page = demo_window.start_page
    click(page.timer_check)
    for mode in (Mode.SRS, Mode.DIFFICULT, Mode.RANGE):
        click(page.mode_buttons[mode])
        click(page.start_button)
        study = demo_window.study_page
        assert study.session.mode is mode
        assert study.timer_bar.isVisible()
        run_out(study, ticker, 10)
        assert study.session.late == 1
        click(study.stop_button)
        results = demo_window.results_page
        assert results.values["late"].text() == "1"
        click(results.continue_button)


def test_late_row_only_after_a_timed_session(window, ticker):
    results = window.results_page
    late = (results.names["late"], results.values["late"])
    start_range(window, 1, 2)
    answer_all(window)
    assert not any(label.isVisible() for label in late)
    assert results.values["mistakes"].isVisible()

    click(results.continue_button)
    start_timed(window, 1, 2)
    answer_all(window)
    assert all(label.isVisible() for label in late)
    assert results.values["late"].text() == "0"

    # The timer stays on for the next session.
    click(results.continue_button)
    start_range(window, 1, 2)
    run_out(window.study_page, ticker, 10)
    answer_all(window)
    assert all(label.isVisible() for label in late)
    assert results.values["late"].text() == "1"

    click(results.continue_button)
    click(window.start_page.timer_check)
    start_range(window, 1, 2)
    answer_all(window)
    assert not any(label.isVisible() for label in late)


def test_time_out_counts_late_and_asks_again(window, ctx, ticker):
    page = start_timed(window, 1, 5)
    session = page.session
    word = session.current
    assert page.timer_bar.isVisible() and page.timer_bar.value() == 1000
    run_out(page, ticker, 9.9)
    assert session.late == 0 and page.prompt_label.text() == word.english
    run_out(page, ticker, 0.1)

    assert session.late == 1 and session.mistakes == 0 and session.done == 0
    assert page.verdict_label.text() == "Too slow"
    assert page.verdict_label.property("state") == "late"
    assert page.expected_label.text() == word.japanese
    assert page.previous_label.text() == word.english
    assert page.answer_label.text() == "Nothing sent in time"
    assert page.mistakes_label.text() == "0 mistakes, 1 late"
    assert page.count_label.text() == "0 / 5"
    assert page.answer_edit.text() == "" and page.answer_edit.hasFocus()
    progress = ctx.store.get_progress(word.id)
    assert (progress.seen, progress.correct, progress.late) == (1, 0, 1)

    # The next word gets the full time; the late one comes back later, isn't
    # graded again and is due tomorrow once typed right.
    assert session.current != word
    assert page.countdown.remaining() == 10 and page.timer_bar.value() == 1000
    assert word.id in answer_all(window)
    assert ctx.store.get_progress(word.id) == replace(
        progress, due=progress.due + timedelta(days=1),
    )
    assert page.countdown is None and not page._tick_timer.isActive()


def test_time_out_clears_text_and_preedit(qapp, window, ticker):
    # A blinking cursor would make two pictures of the field differ.
    flash = qapp.cursorFlashTime()
    qapp.setCursorFlashTime(0)
    try:
        page = start_timed(window, 1, 3)
        edit = page.answer_edit
        empty = edit.grab().toImage()
        ime_commit(edit, "いく")
        QApplication.sendEvent(edit, QInputMethodEvent("か", []))
        QApplication.processEvents()
        assert edit.text() == "いく" and edit.grab().toImage() != empty
        run_out(page, ticker, 10)
        assert page.session.late == 1
        assert edit.text() == "" and edit.grab().toImage() == empty
        press(edit, Qt.Key.Key_Return)
        assert page.session.answers == 1
    finally:
        qapp.setCursorFlashTime(flash)


def test_last_word_time_out_comes_back(window, ticker):
    page = start_timed(window, 1, 1)
    session = page.session
    word = session.current
    for late in (1, 2):
        run_out(page, ticker, 10)
        assert session.late == late and session.current == word
        assert window.stack.currentWidget() is page
        assert page.prompt_label.text() == word.english
        assert page.verdict_label.text() == "Too slow"
        assert page.countdown.remaining() == 10
        assert page._tick_timer.isActive()
    answer(window, word.kana)
    results = window.results_page
    assert window.stack.currentWidget() is results
    assert results.values["late"].text() == "2"
    assert results.values["percent"].text() == "33%"


def test_timer_warns_in_the_late_color(window, ticker):
    page = start_timed(window, 1, 3)
    bar = page.timer_bar

    def chunk_color() -> str:
        return bar.grab().toImage().pixelColor(4, bar.height() // 2).name()

    run_out(page, ticker, 6.9)
    assert bar.property("state") == "normal" and bar.value() == 310
    assert chunk_color() == window.theme.accent_bg
    run_out(page, ticker, 0.2)
    # The last seconds in the late color, as in the GTK version, not red.
    assert bar.property("state") == "low" and bar.value() == 290
    assert chunk_color() == window.theme.late
    answer(window, page.session.current.kana)
    assert bar.property("state") == "normal" and bar.value() == 1000


def test_timer_restarts_for_each_word(window, ticker):
    page = start_timed(window, 1, 5)
    session = page.session
    run_out(page, ticker, 6)
    assert page.countdown.remaining() == 4
    answer(window, session.current.kana)
    assert page.countdown.remaining() == 10
    run_out(page, ticker, 6)
    answer(window, "ちがう")
    assert page.countdown.remaining() == 10
    # A blank Enter answers nothing, so the time runs on.
    run_out(page, ticker, 6)
    press(page.answer_edit, Qt.Key.Key_Return)
    assert page.countdown.remaining() == 4
    run_out(page, ticker, 4)
    assert session.late == 1 and page.countdown.remaining() == 10


def test_enter_before_time_out_answers(window, ticker):
    page = start_timed(window, 1, 3)
    session = page.session
    word = session.current
    ime_commit(page.answer_edit, word.kana)
    # Out of time, but the timer hasn't ticked since.
    ticker.advance(10)
    press(page.answer_edit, Qt.Key.Key_Return)
    assert session.done == 1 and session.late == 0
    assert page.verdict_label.text() == "Right"
    assert page.countdown.remaining() == 10


def test_timer_runs_on_its_own(window, ticker):
    page = start_timed(window, 1, 3, TimerLevel.HARD)
    assert page._tick_timer.isActive() and page._tick_timer.interval() == 50
    ticker.advance(5)
    deadline = time.monotonic() + 3
    while page.session.late == 0 and time.monotonic() < deadline:
        QTest.qWait(20)
    assert page.verdict_label.text() == "Too slow"
    assert page.countdown.remaining() == 5


def test_timer_pauses_while_progress_words_or_message_open(window, ticker):
    page = start_timed(window, 1, 5)
    countdown = page.countdown
    run_out(page, ticker, 4)
    openers = {
        "progress": window.open_progress,
        "words": window.open_words,
        "message": lambda: window.show_message("Heading", "Body"),
    }
    for name, open_window in openers.items():
        open_window()
        assert countdown.paused and not page._tick_timer.isActive()
        run_out(page, ticker, 30)
        # Back to the main window with the other one still open.
        activate(window)
        run_out(page, ticker, 30)
        assert countdown.paused and countdown.remaining() == 6
        assert page.session.late == 0
        if name == "message":
            click_ok(window)
        else:
            click(getattr(window, f"{name}_dialog").close_button)
        # Offscreen, closing a window doesn't activate the main one.
        activate(window)
        assert countdown.running and page._tick_timer.isActive()
        assert countdown.remaining() == 6
    run_out(page, ticker, 6)
    assert page.session.late == 1


def test_timer_pauses_when_the_window_is_inactive(window, ticker):
    page = start_timed(window, 1, 3)
    countdown = page.countdown
    run_out(page, ticker, 3)
    other = QWidget()
    other.show()
    try:
        activate(other)
        assert not window.isActiveWindow() and countdown.paused
        run_out(page, ticker, 60)
        assert page.session.late == 0 and countdown.remaining() == 7
    finally:
        other.close()
        other.deleteLater()
    activate(window)
    assert countdown.running
    run_out(page, ticker, 7)
    assert page.session.late == 1


def test_time_out_requests_the_late_sound(window, ctx, ticker, monkeypatch):
    played = []
    for name in ("play_correct", "play_incorrect", "play_late"):
        monkeypatch.setattr(
            ctx.sounds, name, lambda name=name: played.append(name),
        )
    page = start_timed(window, 1, 3)
    run_out(page, ticker, 10)
    assert played == ["play_late"]
    answer(window, page.session.current.kana)
    assert played == ["play_late", "play_correct"]


def test_time_out_save_failure(
    window, ctx, ticker, monkeypatch, callback_errors,
):
    page = start_timed(window, 1, 3)
    session = page.session
    word = session.current
    real = ctx.store.save_progress

    def broken(progress):
        raise StoreError("disk full")

    monkeypatch.setattr(ctx.store, "save_progress", broken)
    run_out(page, ticker, 10)
    assert "disk full" in message_text(window)
    assert callback_errors == []
    # The same word, with the full time again once the message is closed.
    assert session.current == word and session.late == 0
    assert page.countdown.paused and page.countdown.remaining() == 10
    click_ok(window)
    monkeypatch.setattr(ctx.store, "save_progress", real)
    activate(window)
    run_out(page, ticker, 10)
    assert session.late == 1
    assert ctx.store.get_progress(word.id).late == 1


def test_time_out_error_leaves_the_next_word_its_time(
    window, ticker, monkeypatch,
):
    page = start_timed(window, 1, 5)
    session = page.session
    feedback_words = labels.feedback_words

    def broken(words, result):
        monkeypatch.setattr(labels, "feedback_words", feedback_words)
        raise RuntimeError("feedback broke")

    monkeypatch.setattr(labels, "feedback_words", broken)
    ticker.advance(10)
    with pytest.raises(RuntimeError, match="feedback broke"):
        page.tick()
    assert session.late == 1
    # Not still run out, which would time the next word out at once.
    assert page.countdown.remaining() == 10
    page.tick()
    assert session.late == 1


def test_timer_stops_with_the_session(qapp, window, ticker):
    page = start_timed(window, 1, 5)
    answer(window, page.session.current.kana)
    click(page.stop_button)
    assert window.stack.currentWidget() is window.results_page
    assert page.countdown is None and not page._tick_timer.isActive()

    click(window.results_page.continue_button)
    click(window.start_page.start_button)
    assert page.countdown.running and page._tick_timer.isActive()
    # Stopped before any answer: straight back to the start page.
    click(page.stop_button)
    assert window.stack.currentWidget() is window.start_page
    assert page.countdown is None and not page._tick_timer.isActive()
    activate(window)
    assert not page._tick_timer.isActive()

    click(window.start_page.start_button)
    assert page._tick_timer.isActive()
    window.close()
    qapp.processEvents()
    assert page.countdown is None and not page._tick_timer.isActive()


def test_late_shows_on_results_progress_and_words(window, ticker):
    page = start_timed(window, 1, 2)
    word = page.session.current
    run_out(page, ticker, 10)
    answer_all(window)

    results = window.results_page
    assert window.stack.currentWidget() is results
    values = {key: label.text() for key, label in results.values.items()}
    assert values == {
        "words": "2",
        "first_try": "1",
        "answers": "3",
        "mistakes": "0",
        "late": "1",
        "percent": "66%",
    }

    click(window.progress_button)
    dialog = window.progress_dialog
    assert dialog.stats.tiles["late"].value_label.text() == "1"
    table = dialog.table
    titles = [
        table.horizontalHeaderItem(column).text()
        for column in range(table.columnCount())
    ]
    assert titles == list(labels.HISTORY_COLUMNS)
    cells = [table.item(0, column).text() for column in range(6)]
    assert cells[1:] == ["Range 1-2", "2", "0", "1", "66%"]
    click(dialog.close_button)

    click(window.words_button)
    words = window.words_dialog
    row = shown_row(words, shown(words, "#").index(str(word.id)))
    assert row["Accuracy"] == "0% (0/0/1)"


# ----------------------------------------------------------------------
# Missed words
# ----------------------------------------------------------------------


def due_tile(window: ui_qt.MainWindow) -> str:
    return window.start_page.stats["due"].value_label.text()


def stop_and_continue(window: ui_qt.MainWindow) -> None:
    click(window.study_page.stop_button)
    assert window.stack.currentWidget() is window.results_page
    click(window.results_page.continue_button)
    assert window.stack.currentWidget() is window.start_page


def miss_then_stop(window: ui_qt.MainWindow) -> Word:
    """Miss the first word of a new SRS lesson, stop and return the word."""
    page = window.start_page
    assert page.mode is Mode.SRS
    click(page.start_button)
    word = window.study_page.session.current
    answer(window, "ちがう")
    stop_and_continue(window)
    return word


def test_missed_word_is_due_again_after_stop(window):
    assert due_tile(window) == "0"
    word = miss_then_stop(window)
    assert due_tile(window) == "1"

    click(window.start_page.start_button)
    study = window.study_page
    assert window.subtitle_label.text() == "Spaced repetition: 1 review, 9 new"
    assert study.session.current == word
    assert study.prompt_label.text() == word.english


def test_missed_word_typed_right_later_is_due_tomorrow(window, ctx, clock):
    word = miss_then_stop(window)
    click(window.start_page.start_button)
    study = window.study_page
    answer(window, word.kana)
    assert study.verdict_label.text() == "Right"
    progress = ctx.store.get_progress(word.id)
    assert progress.due == clock().date() + timedelta(days=1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 1)

    stop_and_continue(window)
    assert due_tile(window) == "0"
    click(window.start_page.start_button)
    assert window.subtitle_label.text() == "Spaced repetition: 9 new"
    assert word.id not in study.session.gradable


def test_time_out_then_stop_keeps_the_word_due_today(
    window, ctx, clock, ticker,
):
    page = window.start_page
    click(page.timer_check)
    click(page.start_button)
    study = window.study_page
    assert study.countdown.running
    word = study.session.current
    run_out(study, ticker, 10)
    assert study.session.late == 1
    stop_and_continue(window)
    progress = ctx.store.get_progress(word.id)
    assert progress.due == clock().date()
    assert (progress.seen, progress.late) == (1, 1)
    assert due_tile(window) == "1"

    click(page.start_button)
    assert study.session.current == word


# ----------------------------------------------------------------------
# Layout
# ----------------------------------------------------------------------


def field_top(window: ui_qt.MainWindow) -> int:
    edit = window.study_page.answer_edit
    return edit.mapTo(window, QPoint(0, 0)).y()


def test_answer_field_stays_put(qapp, window, words, real_fonts):
    sister = words.get(89)
    start_range(window, 89, 89)
    tops = {field_top(window)}
    answer(window, "ちがう")
    tops.add(field_top(window))
    answer(window, sister.kana)
    tops.add(field_top(window))
    assert window.stack.currentWidget() is window.results_page
    click(window.results_page.continue_button)
    start_range(window, 1, 3)
    answer(window, window.study_page.session.current.kana)
    tops.add(field_top(window))
    assert len(tops) == 1, tops
    assert sister.english == words.get(721).english


def test_long_answer_does_not_widen_the_window(qapp, window):
    window.resize(560, 700)
    qapp.processEvents()
    start_range(window, 1, 3)
    edit = window.study_page.answer_edit
    ime_commit(edit, "x" * 92)
    assert len(edit.text()) == labels.MAX_ANSWER_LENGTH
    press(edit, Qt.Key.Key_Return)
    label = window.study_page.answer_label
    assert label.text() == "x" * labels.MAX_ANSWER_LENGTH
    assert label.minimumSizeHint().width() < 100
    assert window.width() == 560


def test_start_page_fits_a_narrow_window(qapp, demo_window, real_fonts):
    # 480 leaves room for the wider Windows style; Fusion needs under 360.
    demo_window.resize(480, 640)
    qapp.processEvents()
    page = demo_window.start_page
    scroller = page.scroller
    content = scroller.widget()
    assert content.minimumSizeHint().width() <= scroller.viewport().width()
    for tile in page.stats.values():
        assert tile.width() >= tile.minimumSizeHint().width()


def test_stat_tiles_wrap_when_narrow(qapp):
    grid = ui_qt.StatGrid(labels.START_STATS)
    tiles = list(grid.tiles.values())
    tile = max(t.minimumSizeHint().width() for t in tiles)
    grid.show()
    # Room for three still gives two rows of two, not three and one.
    grid.resize(3 * tile + 2 * grid.SPACING, 400)
    qapp.processEvents()
    assert tiles[0].y() == tiles[1].y() < tiles[2].y() == tiles[3].y()
    assert tiles[0].x() == tiles[2].x()
    assert grid.minimumSizeHint().width() <= 2 * tile + grid.SPACING
    grid.resize(4 * tile + 3 * grid.SPACING, 400)
    qapp.processEvents()
    assert len({t.y() for t in tiles}) == 1
    grid.deleteLater()


def wheel(widget: QWidget, notches: int) -> QWheelEvent:
    center = QPointF(widget.width() / 2, widget.height() / 2)
    event = QWheelEvent(
        center, widget.mapToGlobal(center), QPoint(0, 0),
        QPoint(0, -120 * notches), Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()
    return event


def test_wheel_leaves_the_length_alone_until_it_has_focus(qapp, window):
    # Qt hands an ignored wheel event on to the parents only for real
    # input, so the scroll area gets the same event here directly.
    page = window.start_page
    spin = page.length_spin
    window.resize(ui_qt.WINDOW_SIZE.width(), 420)
    qapp.processEvents()
    bar = page.scroller.verticalScrollBar()
    page.start_button.setFocus()
    bar.setValue(0)
    event = wheel(spin, 3)
    assert spin.value() == 20 and not event.isAccepted()
    wheel(page.scroller.viewport(), 3)
    assert bar.value() > 0
    spin.setFocus()
    wheel(spin, 1)
    assert spin.value() == 19


def glyph_fonts(widget: QWidget, text: str) -> set[str]:
    layout = QTextLayout(text, widget.font())
    layout.beginLayout()
    layout.createLine()
    layout.endLayout()
    return {run.rawFont().familyName() for run in layout.glyphRuns()}


def test_kanji_use_a_japanese_font(window):
    if "Noto Sans CJK JP" not in QFontDatabase.families():
        pytest.skip("needs Noto Sans CJK JP")
    page = window.study_page
    assert glyph_fonts(page.kana_label, "送る 近い 曜日") == {"Noto Sans CJK JP"}
    # The previous word's large kanji are serif, where one is installed.
    if "Noto Serif CJK JP" in QFontDatabase.families():
        fonts = glyph_fonts(page.expected_label, "送る 近い 曜日")
        assert fonts == {"Noto Serif CJK JP"}


def test_japanese_fonts_come_first_in_the_fallbacks(qapp):
    families = qapp.font().families()
    interface = list(ui_qt.UI_FONTS.get(ui_qt.PLATFORM, ()))
    japanese = families.index(ui_qt.JAPANESE_FONTS[0])
    # The interface fonts, then the system's, then the Japanese ones ahead
    # of whatever the system would fall back to.
    assert families[:len(interface)] == interface
    assert japanese <= len(interface) + 1
    assert families[japanese:japanese + 2] == [
        "Noto Sans CJK JP", "Noto Sans JP",
    ]
    assert families[japanese:] == list(ui_qt.JAPANESE_FONTS)


def test_stylesheet_keeps_the_fonts_chosen_at_start(qapp, window):
    chosen = qapp.font()
    # As qt6ct does once the event loop runs.
    qapp.setFont(QFont("DejaVu Sans", 10))
    try:
        sheet = ui_qt.stylesheet(window.theme)
    finally:
        qapp.setFont(chosen)
    assert f"font-family: {ui_qt.font_list(chosen.families())};" in sheet
    assert "font-size: 10" not in sheet


def test_a_bold_desktop_font_leaves_the_weights_alone(qapp, window, monkeypatch):
    chosen = qapp.font()
    bold = QFont(chosen)
    bold.setWeight(QFont.Weight.Bold)
    # A platform theme's font is in place before Seito starts.
    monkeypatch.setattr(ui_qt, "_interface_font", None)
    qapp.setFont(bold)
    try:
        ui_qt.prepare_application(qapp, "io.github.marek_ryan.Seito.Tests")
        assert ui_qt.interface_font().weight() == QFont.Weight.Normal
        # And replaces the application font again once the loop runs.
        qapp.setFont(bold)
        window.setStyleSheet(ui_qt.stylesheet(window.theme))
        qapp.processEvents()
        weights = {
            label.text(): label.font().weight()
            for label in window.start_page.findChildren(QLabel)
        }
        boxes = window.start_page.findChildren(QCheckBox)
    finally:
        qapp.setFont(chosen)
    for title in (labels.LENGTH, labels.TIMER_TITLE):
        assert weights[title] == QFont.Weight.Normal, title
    assert boxes and all(
        box.font().weight() == QFont.Weight.Normal for box in boxes
    )
    assert weights[labels.MODE_HEADING.upper()] == QFont.Weight.DemiBold


def test_rows_grow_with_a_large_font(qapp, window, monkeypatch):
    large = ui_qt.interface_font()
    large.setPointSizeF(18)
    monkeypatch.setattr(ui_qt, "_interface_font", large)
    window.setStyleSheet(ui_qt.stylesheet(window.theme))
    start_range(window, 1, 2)
    page = window.study_page
    answer(window, page.session.current.kana)
    qapp.processEvents()
    answer(window, "ちがう")
    answer_all(window)
    qapp.processEvents()
    results = window.results_page
    row = results.missed_rows.itemAt(0).widget()
    pill = results.pills.itemAt(0).widget()
    for widget in (row, pill):
        for label in widget.findChildren(QLabel):
            assert label.height() >= label.fontMetrics().height()


def test_context_menus_are_readable(qapp, window, monkeypatch):
    # Seito draws dark while the system's Qt palette stays light, as under
    # a dark desktop theme without qt6ct.
    monkeypatch.setattr(ui_qt, "system_dark", lambda: True)
    window.apply_theme()
    look = window.theme
    assert look.dark
    assert qapp.palette().color(QPalette.ColorRole.Window).lightness() > 128
    menu = window.start_page.from_edit.createStandardContextMenu()
    try:
        menu.ensurePolished()
        image = menu.grab().toImage()
        back = image.pixelColor(menu.width() - 3, menu.height() // 2).name()
        text = menu.palette().color(QPalette.ColorRole.WindowText).name()
        assert back == look.surface
        assert colors.contrast(text, back) >= colors.LEGIBLE
    finally:
        menu.deleteLater()


def test_unreadable_data_folder_shows_a_message(qapp, ctx, data_dir):
    data_dir.mkdir(parents=True)
    (data_dir / DB_NAME).write_bytes(b"not a database" * 300)
    win = _open_window(qapp, ctx)
    try:
        QTest.qWait(50)
        assert win.message is not None and win.message.isVisible()
        assert win.message.windowTitle() == "Problem with the data folder"
        tiles = win.start_page.stats.values()
        assert {tile.value_label.text() for tile in tiles} == {"-"}
        click_ok(win)
    finally:
        _close_window(qapp, win)


# ----------------------------------------------------------------------
# Light and dark
# ----------------------------------------------------------------------


def _background(widget: QWidget) -> QColor:
    return widget.grab().toImage().pixelColor(3, 3)


def token_values(look: ui_qt.Theme) -> dict[str, str]:
    return {name: getattr(look, name) for name in colors.TOKENS_LIGHT}


def _assert_readable(look: ui_qt.Theme) -> None:
    pairs = {
        "text": ("window", "surface", "raised"),
        "muted": ("window", "surface", "raised"),
        "accent": ("surface", "accent_tint"),
        "right": ("surface", "right_tint"),
        "wrong": ("surface", "wrong_tint"),
        "late": ("surface", "late_tint"),
        "on_accent": ("accent_bg",),
        "toggle_text": ("toggle_on",),
    }
    for foreground, backgrounds in pairs.items():
        for background in backgrounds:
            ratio = colors.contrast(
                getattr(look, foreground), getattr(look, background),
            )
            assert ratio >= colors.LEGIBLE, (foreground, background, ratio)


def test_light_theme(window, qapp):
    look = window.theme
    assert not look.dark and look.desktop is None
    # Seito's own colors, not the system palette's.
    assert token_values(look) == colors.TOKENS_LIGHT
    _assert_readable(look)
    assert _background(window).name() == colors.TOKENS_LIGHT["window"]
    # Set on the window, so the system palette can still be read.
    assert qapp.palette().color(QPalette.ColorRole.Window).name() != (
        look.window
    )
    assert window.palette().color(QPalette.ColorRole.Window).name() == (
        look.window
    )
    card = window.study_page.feedback_card
    start_range(window, 1, 2)
    assert card_color(card) == look.surface
    assert text_color(window.start_page.mode_hint) == look.muted


def test_dark_theme(window, qapp, dark):
    look = window.theme
    # A dark system asks for dark; the colors are Seito's own all the same.
    assert look.dark and look.desktop is None
    assert token_values(look) == colors.TOKENS_DARK
    _assert_readable(look)
    assert _background(window).name() == colors.TOKENS_DARK["window"]
    assert text_color(window.start_page.mode_hint) == look.muted

    finish_one_session(window)
    click(window.progress_button)
    figure = window.progress_dialog.canvas.figure
    assert to_hex(figure.get_facecolor()) == look.surface
    assert window.progress_dialog.chart_theme == look


def test_theme_follows_a_live_switch(window, qapp):
    finish_one_session(window)
    click(window.progress_button)
    light_figure = window.progress_dialog.canvas.figure
    original = QPalette(qapp.palette())
    try:
        qapp.setPalette(dark_palette())
        qapp.processEvents()
        assert window.theme.dark
        assert _background(window).name() == colors.TOKENS_DARK["window"]
        dialog = window.progress_dialog
        assert dialog.canvas.figure is not light_figure
        facecolor = to_hex(dialog.canvas.figure.get_facecolor())
        assert facecolor == colors.TOKENS_DARK["surface"]
    finally:
        qapp.setPalette(original)
        qapp.processEvents()
    assert not window.theme.dark
    assert _background(window).name() == colors.TOKENS_LIGHT["window"]


def test_check_boxes_are_drawn_in_theme_colors(window, dark):
    box = window.start_page.category_boxes[1]
    assert box.isChecked()
    option = QStyleOptionButton()
    box.initStyleOption(option)
    rect = box.style().subElementRect(
        QStyle.SubElement.SE_CheckBoxIndicator, option, box,
    )
    image = box.grab().toImage()
    drawn = {
        image.pixelColor(x, y).name()
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
    }
    assert window.theme.accent_bg in drawn
    assert window.theme.on_accent in drawn


def test_timer_switch_is_drawn_in_theme_colors(window):
    switch = window.start_page.timer_check
    look = window.theme

    def track() -> str:
        """The track's color on the side away from the knob."""
        x = 8 if switch.isChecked() else switch.width() - 8
        image = switch.grab().toImage()
        return image.pixelColor(x, switch.height() // 2).name()

    assert not switch.isChecked() and track() == look.divider
    click(switch)
    assert switch.isChecked() and track() == look.accent_bg
    assert window.start_page.timer_box.isEnabled()


# A dark desktop theme as the picker writes it, with a blue accent.
NIGHT = {
    "bg": "#1a1b26", "shade": "#16161e", "surface": "#1f2335",
    "surface_alt": "#24283b", "raised": "#1e2030", "selection": "#283457",
    "frame": "#3b4261", "border": "#2f344d", "text": "#c0caf5",
    "text_bright": "#dde3fa", "dim": "#a9b1d6", "accent": "#7aa2f7",
    "on_accent": "#1a1b26", "highlight": "#ff9e64", "error": "#f7768e",
}


def write_theme(folder: Path, name: str = "night", **ui: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "name": name, "mode": "dark", "ui": NIGHT | ui}
    (folder / "colors.json").write_text(json.dumps(data))
    return folder


@pytest.fixture
def theme_folder(tmp_path, monkeypatch) -> Path:
    """THEME_CURRENT, in a state folder of its own as the picker keeps it."""
    folder = tmp_path / "state" / "current"
    folder.parent.mkdir(parents=True)
    monkeypatch.setenv("THEME_CURRENT", str(folder))
    return folder


def pick_theme(link: Path, name: str, text: str | None = None) -> None:
    """Write a theme and point the link at it, as the picker does. `text`
    goes into its colors.json in place of the theme."""
    target = write_theme(link.parent / "themes" / name, name=name)
    if text is not None:
        (target / "colors.json").write_text(text)
    spare = link.with_name("current.new")
    spare.symlink_to(target, target_is_directory=True)
    os.replace(spare, link)


def wait_for(condition, seconds: float = 3) -> None:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        QTest.qWait(20)
    assert condition()


@pytest.mark.skipif(
    not ui_qt.FOLLOWS_DESKTOP_THEME, reason="the desktop theme is Linux only",
)
def test_desktop_theme_tints_the_window(qapp, ctx, theme_folder):
    write_theme(theme_folder)
    win = _open_window(qapp, ctx)
    try:
        look = win.theme
        assert look.desktop is not None and look.desktop.name == "night"
        # Dark from the theme's own mode, though the system is light.
        assert look.dark
        # The accent follows the theme in full; the page only a tint of it.
        assert look.accent_bg == NIGHT["accent"]
        assert look.window not in (NIGHT["bg"], colors.TOKENS_DARK["window"])
        assert look.window == colors.blend(
            colors.TOKENS_DARK["window"], NIGHT["bg"], colors.BASE_STRENGTH,
        )
        assert token_values(look) == colors.tokens(True, look.desktop)
        _assert_readable(look)
        assert _background(win).name() == look.window
        page = win.start_page
        assert text_color(page.stats["due"].value_label) == look.accent
    finally:
        _close_window(qapp, win)


@pytest.mark.skipif(
    not ui_qt.FOLLOWS_DESKTOP_THEME, reason="the desktop theme is Linux only",
)
def test_desktop_theme_switch_is_followed(qapp, ctx, theme_folder):
    win = _open_window(qapp, ctx)
    try:
        assert win.theme.desktop is None
        finish_one_session(win)
        click(win.progress_button)
        first_chart = win.progress_dialog.canvas
        pick_theme(theme_folder, "night")
        wait_for(lambda: win.theme.desktop is not None)
        assert win.theme.accent_bg == NIGHT["accent"]
        assert _background(win).name() == win.theme.window
        dialog = win.progress_dialog
        assert dialog.canvas is not first_chart
        assert dialog.chart_theme == win.theme
        # A theme it cannot read: Seito's own look again.
        pick_theme(theme_folder, "odd", text="{not json")
        wait_for(lambda: win.theme.desktop is None)
        assert token_values(win.theme) == colors.TOKENS_LIGHT
    finally:
        _close_window(qapp, win)


@pytest.mark.skipif(
    not ui_qt.FOLLOWS_DESKTOP_THEME, reason="the desktop theme is Linux only",
)
def test_desktop_theme_installed_after_start_is_followed(
    qapp, ctx, tmp_path, monkeypatch,
):
    # The picker runs for the first time while Seito is open: not even its
    # state folder is there yet.
    folder = tmp_path / "state" / "theme" / "current"
    monkeypatch.setenv("THEME_CURRENT", str(folder))
    win = _open_window(qapp, ctx)
    try:
        assert win.theme.desktop is None
        write_theme(folder)
        wait_for(lambda: win.theme.desktop is not None)
        assert win.theme.accent_bg == NIGHT["accent"]
    finally:
        _close_window(qapp, win)


@pytest.mark.parametrize(
    "contents",
    ["", "{not json", '{"version": 1, "name": "x", "mode": "dim"}'],
)
def test_unusable_desktop_theme_keeps_the_own_look(
    qapp, ctx, theme_folder, contents,
):
    theme_folder.mkdir()
    if contents:
        (theme_folder / "colors.json").write_text(contents)
    win = _open_window(qapp, ctx)
    try:
        assert win.theme.desktop is None
        assert token_values(win.theme) == colors.TOKENS_LIGHT
    finally:
        _close_window(qapp, win)


def test_windows_keeps_the_own_look(qapp, ctx, theme_folder, monkeypatch):
    # Only the Linux picker writes a desktop theme; elsewhere it isn't read.
    write_theme(theme_folder)
    monkeypatch.setattr(ui_qt, "FOLLOWS_DESKTOP_THEME", False)
    win = _open_window(qapp, ctx)
    try:
        assert win.theme.desktop is None
        assert token_values(win.theme) == colors.TOKENS_LIGHT
        assert not hasattr(win, "_theme_watcher")
    finally:
        _close_window(qapp, win)


# ----------------------------------------------------------------------
# Errors and shutdown
# ----------------------------------------------------------------------


def test_callback_exception_is_shown(
    window, ctx, monkeypatch, callback_errors,
):
    start_range(window, 1, 3)

    def broken(session, text):
        raise RuntimeError("submit broke")

    monkeypatch.setattr(ctx, "submit_answer", broken)
    answer(window, "いく")
    box = window.message
    assert box.icon() == QMessageBox.Icon.Critical
    assert "RuntimeError: submit broke" in message_text(window)
    assert "submit broke" in box.detailedText()
    # The previous hook still saw it, so nothing is swallowed silently.
    assert [error[0] for error in callback_errors] == [RuntimeError]
    callback_errors.clear()
    click_ok(window)


def test_excepthook_is_restored_on_close(qapp, ctx):
    before = sys.excepthook
    win = _open_window(qapp, ctx)
    assert sys.excepthook != before
    _close_window(qapp, win)
    assert sys.excepthook is before


DRIVER = """
import os
import signal
import sys
import time

from PySide6.QtCore import QTimer

from seito import app, ui_qt

ENDING = sys.argv[2]


class Driven(ui_qt.MainWindow):
    driven = False

    def showEvent(self, event):
        super().showEvent(event)
        if not self.driven:
            self.driven = True
            QTimer.singleShot(50, self.open_progress_and_study)

    def open_progress_and_study(self):
        self.progress_button.click()
        QTimer.singleShot(300, self.study_then_quit)

    def study_then_quit(self):
        if ENDING == "close":
            self.progress_dialog.close_button.click()
        self.start_page.start_button.click()
        word = self.study_page.session.current
        self.study_page.answer_edit.setText(word.kana)
        self.study_page.submit_button.click()
        print("closing", time.monotonic(), flush=True)
        if ENDING in ("close", "close-with-progress"):
            self.close()
        else:
            os.kill(os.getpid(), getattr(signal, ENDING))


ui_qt.MainWindow = Driven
sys.exit(app.main(["--ui", "qt", "--data-dir", sys.argv[1]]))
"""


def run_python(
    code: str,
    *args: str,
    cwd: Path,
    returncode: int = 0,
    path: tuple[Path, ...] = (),
) -> tuple[str, str, float]:
    """Run code in a fresh interpreter; return stdout, stderr, end time.

    `path` goes on the module search path ahead of the repo.
    """
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(str(folder) for folder in (*path, REPO)),
        "QT_QPA_PLATFORM": "offscreen",
    }
    env.pop("QT_API", None)
    process = subprocess.Popen(
        [sys.executable, "-c", code, *args],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        out, err = process.communicate()
        pytest.fail(f"still running after 60 s\n{err}")
    ended_at = time.monotonic()
    assert process.returncode == returncode, err
    return out, err, ended_at


def run_driver(tmp_path: Path, ending: str, returncode: int = 0) -> None:
    data_dir = tmp_path / "exit-data"
    out, err, exited_at = run_python(
        DRIVER, str(data_dir), ending, cwd=tmp_path, returncode=returncode,
    )
    closing = [line for line in out.splitlines() if line.startswith("closing")]
    assert len(closing) == 1
    assert exited_at - float(closing[0].split()[1]) < 2.0
    assert "Traceback" not in err

    with Store(data_dir) as store:
        sessions = store.sessions()
    # The session was cut short by the close and still saved.
    assert len(sessions) == 1 and sessions[0].answers == 1


@pytest.mark.parametrize("ending", ["close", "close-with-progress"])
def test_closing_after_progress_exits_quickly(tmp_path, ending):
    run_driver(tmp_path, ending)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
# SIGHUP is what closing the terminal Seito was started from sends.
@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT", "SIGHUP"])
def test_a_signal_saves_the_session_and_exits(tmp_path, name):
    run_driver(tmp_path, name, returncode=128 + getattr(signal, name))


CANVAS_CHECK = """
import sys
from pathlib import Path

from seito import ui_qt

from PySide6.QtWidgets import QApplication, QWidget

from seito.app import AppContext
from seito.session import Settings
from seito.sounds import Sounds
from seito.store import Mode, Store
from seito.words import WordList

app = QApplication([])
data_dir = Path(sys.argv[1])
ctx = AppContext(
    words=WordList.load(),
    store=Store(data_dir),
    sounds=Sounds(enabled=False),
    settings=Settings(),
)
session = ctx.start_session(
    Settings(mode=Mode.RANGE, range_start=1, range_end=1),
)
ctx.submit_answer(session, session.current.kana)
dialog = ui_qt.ProgressDialog(ctx)
print("pyside canvas", isinstance(dialog.canvas, QWidget))
ctx.close()
"""


def test_chart_canvas_uses_pyside_even_when_pyqt_is_installed(tmp_path):
    # Stand-ins that fail loudly if matplotlib picks them. A missing PyQt
    # would only be skipped, so this works where none is installed.
    stubs = tmp_path / "stubs"
    for name in ("PyQt6", "PyQt5"):
        package = stubs / name
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (package / "QtCore.py").write_text(
            f"raise RuntimeError('matplotlib picked {name}')\n"
        )
    out, _, _ = run_python(
        CANVAS_CHECK, str(tmp_path / "data"), cwd=tmp_path, path=(stubs,),
    )
    assert "pyside canvas True" in out

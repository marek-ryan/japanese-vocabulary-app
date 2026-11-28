"""The PySide6 interface, driven through Qt's own input events.

Japanese goes in as input-method commits, the way an IME delivers it.
QTest.keyClicks can't type kana. Any exception raised in a slot reaches
sys.excepthook, which conftest turns into a test failure.

The windows are always offscreen, whatever QT_QPA_PLATFORM the desktop
session sets. SEITO_QT_PLATFORM picks another platform plugin on purpose.
"""

from __future__ import annotations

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
pytest.importorskip("PySide6.QtWidgets")

from matplotlib.colors import to_hex
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QInputMethodEvent,
    QKeySequence,
    QPalette,
    QTextLayout,
    QWheelEvent,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QApplication,
    QComboBox,
    QMessageBox,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QStyleOptionSpinBox,
    QTableView,
    QWidget,
)

from seito import labels, ui_qt
from seito.paths import DB_NAME
from seito.session import Settings, Status, TimerLevel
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


def click_text(button: QAbstractButton) -> None:
    """Click the middle of a check box's or radio button's label text."""
    option = QStyleOptionButton()
    button.initStyleOption(option)
    element = (
        QStyle.SubElement.SE_RadioButtonContents
        if button.metaObject().className() == "QRadioButton"
        else QStyle.SubElement.SE_CheckBoxContents
    )
    rect = button.style().subElementRect(element, option, button)
    text_width = button.fontMetrics().horizontalAdvance(button.text())
    assert text_width > 20 and rect.width() >= text_width, "label is clipped"
    click(button, QPoint(rect.left() + text_width // 2, rect.center().y()))


def click_spin_arrow(spin: QSpinBox, up: bool = True) -> None:
    option = QStyleOptionSpinBox()
    spin.initStyleOption(option)
    sub = QStyle.SubControl
    control = sub.SC_SpinBoxUp if up else sub.SC_SpinBoxDown
    rect = spin.style().subControlRect(
        QStyle.ComplexControl.CC_SpinBox, option, control, spin,
    )
    click(spin, rect.center())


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
    click_text(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, str(start))
    type_into(page.to_edit, str(end))
    click(page.start_button)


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
    click(demo_window.start_page.progress_button)
    dialog = demo_window.progress_dialog
    assert dialog.minimumSizeHint().height() <= 700
    assert dialog.maximumSize().height() == QWIDGETSIZE_MAX
    click(demo_window.start_page.words_button)
    words = demo_window.words_dialog
    hint = words.minimumSizeHint()
    assert hint.width() <= 1366 and hint.height() <= 700
    assert words.maximumSize().height() == QWIDGETSIZE_MAX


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
    labels = [box.text() for box in page.category_boxes.values()]
    assert labels[0] == "Beginner (1-200)"
    assert labels[4] == "Expert (801-1000)"
    beginner = page.category_counts[1].text()
    assert beginner == f"{overview.categories[0].new} new"
    assert page.category_counts[5].text() == "200 new"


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


def test_mode_radios_toggle_from_their_text(window):
    page = window.start_page
    assert page.mode is Mode.SRS
    for mode in (Mode.RANGE, Mode.DIFFICULT, Mode.SRS):
        click_text(page.mode_buttons[mode])
        assert page.mode is mode
        # Unused controls are hidden, as in the GTK version.
        assert page.from_edit.isVisibleTo(page) is (mode is Mode.RANGE)
        assert page.length_spin.isVisibleTo(page) is (mode is not Mode.RANGE)
        assert page.categories_card.isVisibleTo(page) is (mode is Mode.SRS)


def test_category_boxes_toggle_from_their_text(window):
    boxes = window.start_page.category_boxes
    assert boxes[1].isChecked() and not boxes[2].isChecked()
    click_text(boxes[2])
    click_text(boxes[1])
    assert boxes[2].isChecked() and not boxes[1].isChecked()
    assert window.start_page.settings().categories == frozenset({2})
    click_text(boxes[2])
    assert not boxes[2].isChecked()


def test_session_length_arrows_and_typing(window, ctx):
    spin = window.start_page.length_spin
    assert spin.value() == 20
    click_spin_arrow(spin, up=True)
    assert spin.value() == 21
    click_spin_arrow(spin, up=False)
    click_spin_arrow(spin, up=False)
    assert spin.value() == 19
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
    click_text(page.mode_buttons[Mode.RANGE])
    type_into(page.from_edit, "1")
    type_into(page.to_edit, "10")
    press(getattr(page, field), Qt.Key.Key_Return)
    session = window.study_page.session
    assert window.stack.currentWidget() is window.study_page
    assert session.mode is Mode.RANGE and session.total == 10
    assert window.study_page.mode_label.text() == "Word range 1-10"


def test_range_includes_both_ends(window):
    start_range(window, 1, 3)
    assert set(answer_all(window)) == {1, 2, 3}
    assert window.stack.currentWidget() is window.results_page


def test_full_width_digits_in_range(window):
    page = window.start_page
    click_text(page.mode_buttons[Mode.RANGE])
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
    click_text(page.mode_buttons[Mode.RANGE])
    page.from_edit.setText(start)
    page.to_edit.setText(end)
    press(page.to_edit, Qt.Key.Key_Return)
    assert message in message_text(window)
    click_ok(window)
    assert window.stack.currentWidget() is window.start_page


def test_escape_closes_an_error(window):
    page = window.start_page
    click_text(page.mode_buttons[Mode.RANGE])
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

    click(page.progress_button)
    shortcut(window.progress_dialog, "Ctrl+W")
    assert window.progress_dialog is None
    assert window.isVisible()

    shortcut(window, "Ctrl+W")
    assert not window.isVisible()


@pytest.mark.parametrize("opened", ["progress", "words", "message"])
def test_ctrl_q_closes_everything(qapp, window, opened):
    page = window.start_page
    if opened == "progress":
        click(page.progress_button)
        target = window.progress_dialog
    elif opened == "words":
        click(page.words_button)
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
    assert page.verdict_label.text() == "Correct"
    assert page.feedback_card.property("state") == "correct"
    assert page.expected_label.text() == word.display
    assert page.previous_label.text() == word.english
    assert page.answer_label.text() == word.kana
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
    assert page.feedback_card.property("state") == "wrong"
    assert page.expected_label.property("state") == "wrong"
    assert page.expected_label.text() == word.display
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
    assert page.verdict_label.text() == "No answers yet"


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
    assert page.verdict_label.text() == "Correct"


def test_kana_only_word_shows_one_reading(window, words):
    word = next(w for w in words if w.japanese == w.kana)
    start_range(window, word.id, word.id)
    answer(window, "ちがう")
    label = window.study_page.expected_label.text()
    assert label == word.kana
    assert "[" not in label


def test_shared_prompt_lists_the_other_word(window, words):
    asked = words.get(89)
    other = words.get(721)
    assert asked.english == other.english
    start_range(window, asked.id, asked.id)
    answer(window, asked.kana)
    page = window.study_page
    assert page.verdict_label.text() == "Correct"
    assert page.expected_label.text() == asked.display
    assert page.also_label.isVisibleTo(page)
    assert page.feedback_captions["also"].isVisibleTo(page)
    assert page.also_label.text() == other.display


def test_other_word_for_a_shared_prompt_hides_the_asked_one(window):
    # だれ for どなた is right, but どなた comes back, and its answer is not
    # given away.
    start_range(window, 721, 721)
    answer(window, "だれ")
    page = window.study_page
    assert page.verdict_label.text() == (
        "Right, that is 誰. Another word fits too and comes back."
    )
    for widget in (page.verdict_label, page.feedback_card):
        assert widget.property("state") == "again"
    for key in ("expected", "also"):
        assert not page.feedback_values[key].isVisibleTo(page)
        assert not page.feedback_captions[key].isVisibleTo(page)
    assert "どなた" not in page.expected_label.text()
    assert page.previous_label.text() == "who"
    assert page.answer_label.text() == "だれ"
    assert window.stack.currentWidget() is page
    assert page.prompt_label.text() == "who"
    assert page.session.current.id == 721

    answer(window, "ちがう")
    assert page.verdict_label.text() == "Wrong"
    assert page.expected_label.isVisibleTo(page)
    assert page.expected_label.text() == "どなた"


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
    click(page.progress_button)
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
    click(results.progress_button)
    press(window.progress_dialog, Qt.Key.Key_Escape)
    assert window.progress_dialog is None
    assert window.focusWidget() is results
    press(window.focusWidget(), Qt.Key.Key_Return)
    assert window.stack.currentWidget() is results
    assert window.progress_dialog is None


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
    click_text(page.mode_buttons[Mode.RANGE])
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
    assert window.study_page.verdict_label.text() == "No answers yet"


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
    answer(window, window.study_page.session.current.kana)
    assert "disk full" in message_text(window)
    assert window.stack.currentWidget() is window.results_page
    assert "could not be added to your history" in (
        window.results_page.subtitle_label.text()
    )
    click_ok(window)


# ----------------------------------------------------------------------
# Progress dialog
# ----------------------------------------------------------------------


def finish_one_session(window: ui_qt.MainWindow) -> None:
    start_range(window, 1, 1)
    answer_all(window)
    assert window.stack.currentWidget() is window.results_page


def test_progress_on_an_empty_history(qapp, window):
    click(window.start_page.progress_button)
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
    click(window.start_page.progress_button)
    dialog = window.progress_dialog
    assert not dialog.isModal()
    window.close()
    qapp.processEvents()
    assert not window.isVisible()
    assert window.progress_dialog is None


def test_progress_after_the_first_session(qapp, window):
    start_range(window, 1, 2)
    answer_all(window)
    click(window.results_page.progress_button)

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
    click(window.results_page.progress_button)
    assert window.progress_dialog.isVisible()


def test_progress_lists_newest_first(demo_window, demo_ctx):
    click(demo_window.start_page.progress_button)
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
    click(window.start_page.progress_button)
    tiles = window.progress_dialog.stats.tiles
    assert tiles["studied"].value_label.text() == "0"
    start_range(window, 1, 2)
    answer(window, window.study_page.session.current.kana)
    assert tiles["studied"].value_label.text() == "1"


def test_open_progress_follows_new_sessions(qapp, window, ctx):
    click(window.start_page.progress_button)
    dialog = window.progress_dialog
    assert dialog.table is None
    finish_one_session(window)
    # Updated as soon as the session is saved, and again on Progress.
    assert window.progress_dialog is dialog
    assert dialog.table is not None and dialog.table.rowCount() == 1
    assert dialog.empty_label is None
    click(window.results_page.continue_button)
    finish_one_session(window)
    click(window.results_page.progress_button)
    assert window.progress_dialog is dialog
    assert dialog.table.rowCount() == len(ctx.history()) == 2


# ----------------------------------------------------------------------
# Words dialog
# ----------------------------------------------------------------------


def open_words(window: ui_qt.MainWindow) -> ui_qt.WordsDialog:
    click(window.start_page.words_button)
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


def test_words_button_on_both_pages(window):
    button = window.start_page.words_button
    assert button.text() == "Words"
    assert button.toolTip() == labels.WORDS_TOOLTIP
    dialog = open_words(window)
    assert dialog.windowTitle() == "Words"
    click(dialog.close_button)
    assert window.words_dialog is None
    finish_one_session(window)
    click(window.results_page.words_button)
    assert window.words_dialog.isVisible()


def test_words_opens_once(demo_window):
    first = open_words(demo_window)
    click(demo_window.start_page.words_button)
    demo_window.open_words()
    assert demo_window.words_dialog is first


def test_words_open_on_studied_words_by_rank(demo_window, demo_ctx):
    dialog = open_words(demo_window)
    assert dialog.show_box.currentText() == "Studied"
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
    pick(dialog.show_box, "All")
    assert dialog.table.isVisible()
    assert dialog.count_label.text() == "999 of 999 words"
    assert shown_row(dialog, 0) == {
        "#": "1", "Word": "行く", "Kana": "いく", "English": "go",
        "Status": "New", "Accuracy": "-", "Next review": "-", "Gap": "-",
        "Seen": "0", "Last seen": "-", "Ease": "-",
    }


def test_words_search(window, words):
    dialog = open_words(window)
    pick(dialog.show_box, "All")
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
    assert [dialog.show_box.itemText(i) for i in range(6)] == list(counts)
    for name, count in counts.items():
        pick(dialog.show_box, name)
        assert len(shown(dialog, "#")) == count > 0, name
        assert dialog.count_label.text() == f"{count} of 999 words"
    pick(dialog.show_box, "Due")
    assert set(shown(dialog, "Status")) == {"Due"}
    assert all(
        text == "today" or text.endswith("overdue")
        for text in shown(dialog, "Next review")
    )


def test_words_group_filter(window, words):
    dialog = open_words(window)
    pick(dialog.show_box, "All")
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
    pick(dialog.show_box, "Mastered")
    assert dialog.empty_label.text() == "No matching words"
    assert dialog.empty_hint.text() == "Pick All to see the whole list."


def test_words_sort_numbers_as_numbers(demo_window):
    dialog = open_words(demo_window)
    pick(dialog.show_box, "All")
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
    pick(dialog.show_box, "All")
    click_header(dialog.table, "#")
    pick(dialog.show_box, "Studied")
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
    assert dialog.show_box.currentText() == "Studied"


def test_words_follow_the_day(window, ctx, clock):
    tomorrow = clock().date() + timedelta(days=1)
    ctx.store.save_progress(Progress(
        word_id=1, interval=1, reps=1, due=tomorrow, seen=1, correct=1,
    ))
    dialog = open_words(window)
    assert shown_row(dialog, 0)["Next review"] == "tomorrow"
    pick(dialog.show_box, "Due")
    assert dialog.empty_label.text() == "Nothing due today"
    clock.advance(hours=15)
    window._day_ended()
    assert shown(dialog, "#") == ["1"]
    row = shown_row(dialog, 0)
    assert row["Status"] == "Due" and row["Next review"] == "today"


def test_words_follow_every_midnight_on_any_page(window, clock):
    dialog = open_words(window)
    finish_one_session(window)
    pick(dialog.show_box, "Due")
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
    pick(dialog.show_box, "All")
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

    def status_color(name: str) -> str | None:
        row = shown(dialog, "Status").index(name)
        color = proxy.index(row, COLUMN["Status"]).data(
            Qt.ItemDataRole.ForegroundRole,
        )
        return None if color is None else color.name()

    def assert_colors(dark: bool) -> None:
        assert status_color("Difficult") == ui_qt.BAD[dark]
        assert status_color("Mastered") == ui_qt.GOOD[dark]
        assert status_color("Learning") is None
        palette = dialog.table.palette()
        role = QPalette.ColorRole
        for background in (role.Base, role.AlternateBase):
            for color in (ui_qt.BAD[dark], ui_qt.GOOD[dark]):
                assert ui_qt.contrast(color, palette.color(background)) >= 4.5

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
    click(window.start_page.words_button)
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
    click_text(page.timer_check)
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
    click_text(check)
    assert check.isChecked() and box.isEnabled()
    click_text(check)
    assert not box.isEnabled()


def test_timer_row_shows_in_every_mode(window):
    page = window.start_page
    for mode in (Mode.RANGE, Mode.DIFFICULT, Mode.SRS):
        click_text(page.mode_buttons[mode])
        assert page.timer_check.isVisibleTo(page)
        assert page.timer_box.isVisibleTo(page)


def test_timer_choice_is_saved_and_restored(qapp, window, ctx):
    page = window.start_page
    click_text(page.timer_check)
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
    click_text(page.timer_check)
    page.start_button.setFocus()
    event = wheel(box, 1)
    assert box.currentText() == "Medium, 10 s" and not event.isAccepted()
    box.setFocus()
    wheel(box, 1)
    assert box.currentText() == "Hard, 5 s"


def test_start_page_fits_without_scrolling(qapp, window):
    window.resize(820, 800)
    qapp.processEvents()
    page = window.start_page
    assert page.mode is Mode.SRS and page.timer_row.isVisible()
    assert page.scroller.verticalScrollBar().maximum() == 0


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
    click_text(page.timer_check)
    for mode in (Mode.SRS, Mode.DIFFICULT, Mode.RANGE):
        click_text(page.mode_buttons[mode])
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
    click_text(window.start_page.timer_check)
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
    for widget in (page.verdict_label, page.feedback_card):
        assert widget.property("state") == "late"
    assert page.expected_label.property("state") == "late"
    assert page.expected_label.text() == word.display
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


def test_timer_turns_red(window, ticker):
    page = start_timed(window, 1, 3)
    bar = page.timer_bar

    def chunk_color() -> str:
        return bar.grab().toImage().pixelColor(4, bar.height() // 2).name()

    run_out(page, ticker, 6.9)
    assert bar.property("state") == "normal" and bar.value() == 310
    assert chunk_color() == window.theme.accent
    run_out(page, ticker, 0.2)
    assert bar.property("state") == "low" and bar.value() == 290
    assert chunk_color() == window.theme.bad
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
    assert page.verdict_label.text() == "Correct"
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
    verdict = labels.verdict

    def broken(result):
        monkeypatch.setattr(labels, "verdict", verdict)
        raise RuntimeError("verdict broke")

    monkeypatch.setattr(labels, "verdict", broken)
    ticker.advance(10)
    with pytest.raises(RuntimeError, match="verdict broke"):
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

    click(results.progress_button)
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

    click(results.words_button)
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
    assert study.mode_label.text() == "Spaced repetition: 1 review, 9 new"
    assert study.session.current == word
    assert study.prompt_label.text() == word.english


def test_missed_word_typed_right_later_is_due_tomorrow(window, ctx, clock):
    word = miss_then_stop(window)
    click(window.start_page.start_button)
    study = window.study_page
    answer(window, word.kana)
    assert study.verdict_label.text() == "Correct"
    progress = ctx.store.get_progress(word.id)
    assert progress.due == clock().date() + timedelta(days=1)
    assert (progress.seen, progress.correct, progress.wrong) == (1, 0, 1)

    stop_and_continue(window)
    assert due_tile(window) == "0"
    click(window.start_page.start_button)
    assert study.mode_label.text() == "Spaced repetition: 9 new"
    assert word.id not in study.session.gradable


def test_time_out_then_stop_keeps_the_word_due_today(
    window, ctx, clock, ticker,
):
    page = window.start_page
    click_text(page.timer_check)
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


def test_answer_field_stays_put(qapp, window, words):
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
    assert label.text().replace("\u200b", "") == "x" * labels.MAX_ANSWER_LENGTH
    assert label.minimumSizeHint().width() < 100
    assert window.width() == 560


def test_start_page_fits_a_narrow_window(qapp, demo_window):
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
    # An ignored wheel event goes on to the scroll area. Qt only passes on
    # real input that way, so scripts/check_buttons.py checks the scroll.
    page = window.start_page
    spin = page.length_spin
    page.start_button.setFocus()
    event = wheel(spin, 3)
    assert spin.value() == 20 and not event.isAccepted()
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
    expected = window.study_page.expected_label
    fonts = glyph_fonts(expected, "送る 近い 曜日")
    assert fonts == {"Noto Sans CJK JP"}


def test_japanese_fonts_come_first_in_the_fallbacks(qapp):
    families = qapp.font().families()
    assert families[1:3] == ["Noto Sans CJK JP", "Noto Sans JP"]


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


def _assert_readable(theme: ui_qt.Theme) -> None:
    foregrounds = (theme.text, theme.muted, theme.good, theme.bad, theme.warn)
    for foreground in foregrounds:
        for background in (theme.window, theme.card):
            assert ui_qt.contrast(foreground, background) >= 4.5
    assert ui_qt.contrast(theme.on_accent, theme.accent) >= 4.5
    assert ui_qt.contrast(theme.good, theme.good_soft) >= 4.5
    assert ui_qt.contrast(theme.bad, theme.bad_soft) >= 4.5
    assert ui_qt.contrast(theme.warn, theme.warn_soft) >= 4.5


def test_light_theme(window, qapp):
    theme = window.theme
    assert not theme.dark
    _assert_readable(theme)
    assert _background(window).name() == qapp.palette().color(
        QPalette.ColorRole.Window
    ).name()
    assert _background(window).lightness() > 200


def test_dark_theme(window, qapp, dark):
    theme = window.theme
    assert theme.dark and theme.window == "#323232"
    _assert_readable(theme)
    assert _background(window).name() == "#323232"
    muted = window.start_page.mode_hint
    muted.ensurePolished()
    assert muted.palette().color(muted.foregroundRole()).name() == theme.muted

    finish_one_session(window)
    click(window.results_page.progress_button)
    figure = window.progress_dialog.canvas.figure
    assert to_hex(figure.get_facecolor()) == "#323232"


def test_theme_follows_a_live_switch(window, qapp):
    finish_one_session(window)
    click(window.results_page.progress_button)
    light_figure = window.progress_dialog.canvas.figure
    original = QPalette(qapp.palette())
    try:
        qapp.setPalette(dark_palette())
        qapp.processEvents()
        assert window.theme.dark
        dialog = window.progress_dialog
        assert dialog.canvas.figure is not light_figure
        assert to_hex(dialog.canvas.figure.get_facecolor()) == "#323232"
    finally:
        qapp.setPalette(original)
        qapp.processEvents()
    assert not window.theme.dark


def test_check_boxes_are_drawn_in_theme_colors(window, dark):
    box = window.start_page.category_boxes[1]
    option = QStyleOptionButton()
    box.initStyleOption(option)
    rect = box.style().subElementRect(
        QStyle.SubElement.SE_CheckBoxIndicator, option, box,
    )
    image = box.grab().toImage()
    accent = QColor(window.theme.accent)
    colors = {
        image.pixelColor(x, y).name()
        for x in range(rect.left(), rect.right() + 1)
        for y in range(rect.top(), rect.bottom() + 1)
    }
    assert accent.name() in colors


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
        self.start_page.progress_button.click()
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

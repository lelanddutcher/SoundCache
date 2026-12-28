"""Every shortcut, pressed as real keys in the real window."""
from __future__ import annotations

from collections import Counter

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QAction, QKeySequence, QShortcut  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from sound_vault.ui.shortcuts import SINGLE_KEYS, menu_shortcuts  # noqa: E402

CMD = Qt.KeyboardModifier.ControlModifier  # Qt calls the ⌘ key "Control" on a Mac


@pytest.fixture
def calls(window, monkeypatch):
    """Records what a key ran, without playing audio or opening another app."""
    made: list[str] = []
    for name in (*(key.method for key in SINGLE_KEYS if key.method != "focus_search"), "copy_selected_metadata"):
        monkeypatch.setattr(window, name, lambda *_a, _name=name, **_k: made.append(_name))
    window.activateWindow()
    QTest.qWaitForWindowActive(window)
    window.show_view("library")
    QApplication.processEvents()
    return made


def _press(key, modifiers=Qt.KeyboardModifier.NoModifier, to=None):
    QTest.keyClick(to or QApplication.focusWidget(), key, modifiers)
    QApplication.processEvents()


def test_no_two_actions_share_a_shortcut(window):
    # Qt runs neither of two actions with the same keys. This is what broke ⌘F, ⌘C and ⌘1 to ⌘5.
    used = [s.key().toString() for s in window.findChildren(QShortcut)]
    used += [a.shortcut().toString() for a in window.findChildren(QAction) if not a.shortcut().isEmpty()]
    assert [keys for keys, count in Counter(used).items() if count > 1] == []


@pytest.mark.parametrize("key, method", [
    (Qt.Key.Key_Space, "play_or_pause"), (Qt.Key.Key_Return, "play_from_start"), (Qt.Key.Key_Left, "seek_back"),
    (Qt.Key.Key_Right, "seek_forward"), (Qt.Key.Key_R, "play_random_sound"), (Qt.Key.Key_F, "_favorite_current_track"),
    (Qt.Key.Key_B, "_bin_menu_for_current_track"), (Qt.Key.Key_Question, "show_shortcuts"),
])
def test_single_keys_work_from_the_list_and_never_while_typing(window, calls, key, method):
    assert QApplication.focusWidget() is window.track_list
    _press(key)
    assert calls == [method]
    calls.clear()
    window.search_box.setFocus()
    _press(key)
    assert calls == []


def test_typing_a_search_and_leaving_it(window, calls):
    _press(Qt.Key.Key_F, CMD)
    assert QApplication.focusWidget() is window.search_box
    QTest.keyClicks(window.search_box, "fit brr")
    assert window.search_box.text() == "fit brr" and calls == []
    _press(Qt.Key.Key_Escape)
    assert window.search_box.text() == "" and QApplication.focusWidget() is window.track_list
    _press(Qt.Key.Key_Slash)
    assert QApplication.focusWidget() is window.search_box
    _press(Qt.Key.Key_Return)  # to the results
    assert QApplication.focusWidget() is window.track_list


def test_menu_shortcuts_run(window, calls):
    for number, view in enumerate((window.library_view, window.inbox_view, window.review_view, window.dedupe_view, window.worker_view), 1):
        _press(getattr(Qt.Key, f"Key_{number}"), CMD, to=window)
        assert window.stack.currentWidget() is view, number
    _press(Qt.Key.Key_1, CMD, to=window)
    assert QApplication.focusWidget() is window.track_list
    _press(Qt.Key.Key_C, CMD)
    assert calls == ["copy_selected_metadata"]
    shown = window.preview_panel.isVisible()
    _press(Qt.Key.Key_I, CMD)
    assert window.preview_panel.isVisible() is not shown
    window.table.selectRow(2)
    _press(Qt.Key.Key_Right, CMD)
    assert window.table.currentRow() == 3
    _press(Qt.Key.Key_Left, CMD)
    assert window.table.currentRow() == 2


def test_every_menu_shortcut_reaches_its_own_action(window, calls):
    actions = [a for a in window.findChildren(QAction) if not a.shortcut().isEmpty()]
    assert len(actions) > 20
    ran = []
    for action in actions:
        action.triggered.disconnect()  # only the way from the key to the action, not a file dialog
        action.triggered.connect(lambda _checked=False, a=action: ran.append(a.text()))
    for action in actions:
        keys = action.shortcut()[0]
        _press(keys.key(), keys.keyboardModifiers())
    assert ran == [action.text() for action in actions]


def test_copy_in_a_text_field_copies_the_text(window, calls):
    window.search_box.setText("some words")
    window.search_box.setFocus()
    window.search_box.selectAll()
    _press(Qt.Key.Key_C, CMD)
    assert QApplication.clipboard().text() == "some words" and calls == []


def test_a_clicked_button_does_not_catch_the_next_space(window, calls):
    button = window.findChild(QPushButton)
    QTest.mouseClick(window.now_playing_bar.shuffle_button, Qt.MouseButton.LeftButton)
    calls.clear()
    _press(Qt.Key.Key_Space)
    assert calls == ["play_or_pause"]
    # Reached with the Tab key, a button is what Space presses.
    pressed = []
    button.clicked.connect(lambda: pressed.append(True))
    button.setFocus(Qt.FocusReason.TabFocusReason)
    if QApplication.focusWidget() is button:
        calls.clear()
        _press(Qt.Key.Key_Space)
        assert pressed and calls == []


def test_the_shortcut_list_shows_every_shortcut(window):
    from sound_vault.ui.shortcuts import ShortcutsDialog

    listed = {keys for _name, rows in menu_shortcuts(window) for keys, _label in rows}
    for action in window.findChildren(QAction):
        if not action.shortcut().isEmpty():
            assert action.shortcut().toString(QKeySequence.SequenceFormat.NativeText) in listed
    assert ShortcutsDialog(window).sizeHint().height() < 900

"""Keyboard shortcuts of the main window.

Two rules keep them reliable:

* Every key sequence belongs to one place only. Qt runs *neither* action when two in the same
  window share a sequence. Shortcuts with ⌘ live in the menu bar; single keys live here.
* Single keys are off while a text field has the focus, so that typing always types.
"""
from __future__ import annotations

from typing import Callable, NamedTuple

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QGridLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


class SingleKey(NamedTuple):
    keys: tuple[str, ...]
    shown: str
    label: str
    method: str  # of the window
    repeats: bool = False


SINGLE_KEYS = (
    SingleKey(("Space",), "Space", "Play or pause the selected sound", "play_or_pause"),
    SingleKey(("Return", "Enter"), "↩", "Play it from the start", "play_from_start"),
    SingleKey(("Left",), "←", "Back 5 seconds", "seek_back", True),
    SingleKey(("Right",), "→", "Forward 5 seconds", "seek_forward", True),
    SingleKey(("R",), "R", "Play a random sound", "play_random_sound"),
    SingleKey(("F",), "F", "Add to favorites, or remove", "_favorite_current_track"),
    SingleKey(("B",), "B", "Add to a bin", "_bin_menu_for_current_track"),
    SingleKey(("/",), "/", "Search", "focus_search"),
    SingleKey(("?",), "?", "Show this list", "show_shortcuts"),
)


def types_text(widget: QWidget | None) -> bool:
    if isinstance(widget, (QTextEdit, QPlainTextEdit)):
        return not widget.isReadOnly()
    return isinstance(widget, (QLineEdit, QAbstractSpinBox)) or (isinstance(widget, QComboBox) and widget.isEditable())


class SingleKeys:
    """Installs SINGLE_KEYS on ``window`` and turns them off while the user types."""

    def __init__(self, window: QMainWindow) -> None:
        self._window = window
        self._shortcuts: list[QShortcut] = []
        for key in SINGLE_KEYS:
            for sequence in key.keys:
                shortcut = QShortcut(QKeySequence(sequence), window)
                shortcut.setAutoRepeat(key.repeats)
                shortcut.activated.connect(self._runner(key))
                self._shortcuts.append(shortcut)
        # Works in a text field too: leave it and go back to the sounds.
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), window)
        escape.setAutoRepeat(False)
        escape.activated.connect(window.leave_search)
        QApplication.instance().focusChanged.connect(self._focus_changed)

    def _runner(self, key: SingleKey) -> Callable[[], None]:
        def run() -> None:
            focused = QApplication.focusWidget()
            # Buttons take the focus only with the Tab key (see no_click_focus). Then Space
            # and Return press the button, as everywhere on a Mac.
            if isinstance(focused, QAbstractButton) and key.keys[0] in ("Space", "Return"):
                focused.click()
            else:
                getattr(self._window, key.method)()

        return run

    def _focus_changed(self, _old: QWidget | None, new: QWidget | None) -> None:
        typing = types_text(new)
        try:
            for shortcut in self._shortcuts:
                shortcut.setEnabled(not typing)
        except RuntimeError:  # the window is gone, the application is not
            QApplication.instance().focusChanged.disconnect(self._focus_changed)


def no_click_focus(root: QWidget) -> None:
    """A clicked button or menu must not keep the focus, or it would catch the next Space."""
    for kind in (QAbstractButton, QComboBox):
        for widget in root.findChildren(kind):
            if widget.focusPolicy() != Qt.FocusPolicy.NoFocus:
                widget.setFocusPolicy(Qt.FocusPolicy.TabFocus)


def menu_shortcuts(window: QMainWindow) -> list[tuple[str, list[tuple[str, str]]]]:
    """(menu name, [(keys, label)]) for every menu item with a shortcut."""
    groups = []
    for top in window.menuBar().actions():
        rows = [
            (action.shortcut().toString(QKeySequence.SequenceFormat.NativeText), action.text().rstrip("…").replace("&", ""))
            for action in (top.menu().actions() if top.menu() is not None else [])
            if not action.shortcut().isEmpty()
        ]
        if rows:
            groups.append((top.text().replace("&", ""), rows))
    return groups


class ShortcutsDialog(QDialog):
    """All shortcuts in one place, read from the real menus so that it is never out of date."""

    def __init__(self, window: QMainWindow) -> None:
        super().__init__(window)
        self.setWindowTitle("Keyboard shortcuts")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        columns = QGridLayout()
        columns.setHorizontalSpacing(36)
        columns.setVerticalSpacing(20)
        layout.addLayout(columns)
        groups = [("Sounds", [(key.shown, key.label) for key in SINGLE_KEYS]), *menu_shortcuts(window)]
        heights = [0, 0]
        stacks = [QVBoxLayout(), QVBoxLayout()]
        for name, rows in groups:
            side = heights.index(min(heights))
            heights[side] += len(rows) + 2
            stacks[side].addWidget(self._group(name, rows))
        for side, stack in enumerate(stacks):
            stack.setSpacing(18)
            stack.addStretch(1)
            columns.addLayout(stack, 0, side)

    @staticmethod
    def _group(name: str, rows: list[tuple[str, str]]) -> QWidget:
        box = QWidget()
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        title = QLabel(name.upper())
        title.setObjectName("shortcutGroup")
        grid.addWidget(title, 0, 0, 1, 2)
        for row, (keys, label) in enumerate(rows, start=1):
            cap = QLabel(keys)
            cap.setObjectName("keyCap")
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            grid.addWidget(cap, row, 0)
            grid.addWidget(QLabel(label), row, 1)
        return box

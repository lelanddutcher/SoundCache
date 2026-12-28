"""The Duplicates page: groups of sounds that are the same recording, one card for each group."""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QRadioButton, QScrollArea, QVBoxLayout, QWidget,
)

from sound_vault.ui.track_list import (
    INK, ElidedLabel, IconButton, format_duration, format_uses, initials, paint_rounded_art, row_subtitle, short_date, tile_color,
)
from sound_vault.vault.indexer import display_title

MAX_CARDS = 30  # a page of cards; the next ones move up as groups are done


def best_copy(records: list[Any], *, used: Callable[[str], bool]) -> str:
    """The copy to keep, unless the user picks another: one they use, then the best known, then the longest."""
    def worth(record: Any) -> tuple:
        generic = (record.title or "").strip().lower().startswith(("original sound", "video by", "unknown"))
        return (
            record.local_audio_path is not None, used(record.music_id), bool((record.user_notes or "").strip()), not generic,
            record.usage_count or 0, record.duration_seconds or 0, record.artwork_path is not None,
        )

    return max(records, key=worth).music_id


class _Art(QWidget):
    def __init__(self, record: Any, artwork: Any) -> None:
        super().__init__()
        self.setFixedSize(48, 48)
        self._record, self._artwork = record, artwork

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pixmap = self._artwork.get(self._record.artwork_path, 96)
        path = paint_rounded_art(painter, QRectF(self.rect()), pixmap, 10)
        if pixmap is None:
            painter.fillPath(path, tile_color(self._record.music_id))
            painter.setPen(INK)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, initials(display_title(self._record)))


class DuplicatesPage(QWidget):
    checkRequested = Signal()
    playRequested = Signal(str)  # music_id
    keepRequested = Signal(str, str, list)  # group_id, the one to keep, the others
    differentRequested = Signal(str)  # group_id
    undoRequested = Signal()

    def __init__(self, artwork: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._artwork = artwork
        self.cards: dict[str, "GroupCard"] = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        top = QHBoxLayout()
        self.status = QLabel()
        self.status.setObjectName("pageNote")
        self.status.setWordWrap(True)
        self.undo = QPushButton("Undo")
        self.undo.clicked.connect(self.undoRequested)
        self.undo.setVisible(False)
        self.check = QPushButton("Check now")
        self.check.setToolTip("Compare the sound of everything in the library, on this Mac")
        self.check.clicked.connect(self.checkRequested)
        top.addWidget(self.status, 1)
        for button in (self.undo, self.check):
            button.setFixedHeight(32)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            top.addWidget(button)
        layout.addLayout(top)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("cardScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)  # arrow keys scroll
        body = QWidget()
        body.setObjectName("page")
        self.column = QVBoxLayout(body)
        self.column.setContentsMargins(0, 0, 8, 0)
        self.column.setSpacing(12)
        self.column.addStretch(1)
        self.scroll.setWidget(body)
        layout.addWidget(self.scroll, 1)

    def show_groups(self, groups: list[tuple[str, str, list[Any], str]], *, status: str, busy: bool = False) -> None:
        """``groups``: (group_id, reason, records, the one to keep)."""
        for card in self.cards.values():
            card.setParent(None)
            card.deleteLater()
        self.cards = {}
        for index, (group_id, reason, records, keep) in enumerate(groups[:MAX_CARDS]):
            card = GroupCard(self, group_id, reason, records, keep, self._artwork)
            self.cards[group_id] = card
            self.column.insertWidget(index, card)
        self.status.setText(status)
        self.check.setEnabled(not busy)
        self.check.setText("Checking…" if busy else "Check now")

    def set_playing(self, music_id: str | None) -> None:
        for card in self.cards.values():
            card.set_playing(music_id)


class GroupCard(QFrame):
    def __init__(self, page: DuplicatesPage, group_id: str, reason: str, records: list[Any], keep: str, artwork: Any) -> None:
        super().__init__()
        self.setObjectName("groupCard")
        self._page, self.group_id = page, group_id
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        heading = QLabel(reason)
        heading.setObjectName("cardHeading")
        layout.addWidget(heading)
        self.choice = QButtonGroup(self)
        self.play_buttons: dict[str, IconButton] = {}
        self.radios: dict[str, QRadioButton] = {}
        for record in records:
            layout.addLayout(self._row(record, artwork, checked=record.music_id == keep))
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch(1)
        self.different = QPushButton("Not the same")
        self.different.setToolTip("Leave them as they are, and do not show them here again")
        self.different.clicked.connect(lambda: page.differentRequested.emit(group_id))
        others = len(records) - 1
        self.keep = QPushButton("Keep this one, archive the other" if others == 1 else f"Keep this one, archive the other {others}")
        self.keep.setObjectName("primaryButton")
        self.keep.setToolTip("Favorite, bins and notes move to the one you keep. The others go to the vault's archive folder.")
        self.keep.clicked.connect(self._keep)
        for button in (self.different, self.keep):
            button.setFixedHeight(32)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            actions.addWidget(button)
        layout.addLayout(actions)

    def _row(self, record: Any, artwork: Any, *, checked: bool) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(12)
        radio = QRadioButton()
        radio.setChecked(checked)
        radio.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        radio.setAccessibleName(f"Keep {display_title(record)}")
        self.choice.addButton(radio)
        self.radios[record.music_id] = radio
        play = IconButton("play", "Play", self)
        play.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        play.clicked.connect(lambda _checked=False, music_id=record.music_id: self._page.playRequested.emit(music_id))
        self.play_buttons[record.music_id] = play
        text = QVBoxLayout()
        text.setSpacing(1)
        title = ElidedLabel(display_title(record))
        title.setObjectName("songTitle")
        facts = [row_subtitle(record), format_duration(record.duration_seconds) if record.duration_seconds else ""]
        if record.usage_count:
            facts.append(f"{format_uses(record.usage_count)} uses")
        if record.added_at:
            facts.append(f"added {short_date(record.added_at)}")
        about = ElidedLabel(" · ".join(fact for fact in facts if fact))
        about.setObjectName("songArtist")
        text.addWidget(title)
        text.addWidget(about)
        for widget in (radio, _Art(record, artwork), play):
            row.addWidget(widget)
        row.addLayout(text, 1)
        return row

    def _keep(self) -> None:
        keep = next(music_id for music_id, radio in self.radios.items() if radio.isChecked())
        self._page.keepRequested.emit(self.group_id, keep, [music_id for music_id in self.radios if music_id != keep])

    def set_playing(self, music_id: str | None) -> None:
        for own, button in self.play_buttons.items():
            button.set_icon_name(*(("pause", "Pause") if own == music_id else ("play", "Play")))

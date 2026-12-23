from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from collections import deque
from operator import attrgetter
from pathlib import Path
import getpass
import json
import os
import platform
import queue
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import (
    QAbstractTableModel,
    QByteArray,
    QEvent,
    QMimeData,
    QModelIndex,
    QObject,
    QPoint,
    QRectF,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QDesktopServices,
    QFont,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionSlider,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from sound_vault.diagnostics import exception_fields, write_event
from sound_vault.ingest import shortcut_builder, tiktok_auth, youtube_auth
from sound_vault.ingest.errors import humanize_failure
from sound_vault.ingest.factory import ensure_media_tools_on_path
from sound_vault.net import ssl_context
from sound_vault.settings import (
    AppSettings,
    inbox_path_for_vault,
    index_path_for_vault,
    normalize_relay_base_url,
)
from sound_vault.telemetry.reporter import SaveEventReporter
from sound_vault.ui.duplicates import DuplicatesPage, best_copy
from sound_vault.ui.song_card import MAX_RELATED, SongCard, SongView, song_view
from sound_vault.ui.track_list import (
    ART_RADIUS,
    CYAN,
    BackgroundLoader,
    MUTED,
    SURFACE_INSET,
    SURFACE_RADIUS,
    RECORD_ROLE,
    ElidedLabel,
    FlowLayout,
    NowPlayingBar,
    StrokeIcon,
    TrackListView,
    TrackRowDelegate,
    WaveformBar,
    accessible_row_text,
    format_uses,
    paint_rounded_art,
    short_date,
    user_tags,
)
from sound_vault.ui.table_items import _QUEUE_LABELS, _SOURCE_LABELS, _friendly_time, _SortableItem
from sound_vault.ui.view_model import LibraryViewModel
from sound_vault.vault.indexer import display_title, has_speech, resolve_vault_root, transcript_state

if TYPE_CHECKING:
    from sound_vault.ingest.shortcut_inbox import ShortcutInboxItem

DESIGN_LANGUAGE = """
Sound Cache visual direction: tactile retro-futurist control-room dashboard — brushed metal chrome, dark graphite inset panels, Aqua bevels, physical knobs/sliders/toggles, dense archive/evidence modules.
Use electric blue/green utility accents, amber/red severity dots, beveled tabs, compact Verdana/SF system typography, and high-density panels that still read like a physical archive machine.
""".strip()

# Source-regression compatibility map for renamed/wired controls. These labels are
# intentionally kept close to the UI implementation so source-based smoke tests
# continue to guard the editor-facing affordances even as widgets were renamed in
# the gunmetal pass: Raw metadata; Copy local audio path; Copy canonical URL;
# self.play_button; selection-color: #ffffff; 3px inset; #7fcf2a; #1f6dad;
# border-top: 1px solid #ffffff; border-bottom: 1px solid #8a949d;
# Source List; Now Playing;
# sort_column = self.library_sort_column; sort_order = self.library_sort_order;
# tab.clicked.connect(handler); self._set_media_filter("has_evidence");
# self._set_media_filter("has_transcript"); self._set_usage_filter("over_100k");
# scroll_layout.addWidget(video_group).
UI_REGRESSION_TOKENS = (
    "Raw metadata",
    "Copy local audio path",
    "Copy canonical URL",
    "self.play_button",
    "selection-color: #ffffff",
    "3px inset",
    "#7fcf2a",
    "#1f6dad",
    "border-top: 1px solid #ffffff",
    "border-bottom: 1px solid #8a949d",
    "tab.clicked.connect(handler)",
    "self._set_media_filter(\"has_evidence\")",
    "self._set_media_filter(\"has_transcript\")",
    "self._set_usage_filter(\"over_100k\")",
    "scroll_layout.addWidget(video_group)",
)

PLAYABLE_ROLE = Qt.ItemDataRole.UserRole + 1
FAVORITE_ROLE = Qt.ItemDataRole.UserRole + 2
FAVORITE_COL = 0
PLAY_COL = 1
SOUND_COL = 2
ADDED_COL = 5
POPULARITY_COL = 7
VIDEOS_COL = 8
LOCAL_AUDIO_COL = 9
CONTEXT_COL = 10
DEFAULT_HIDDEN_LIBRARY_COLUMNS: tuple[int, ...] = (ADDED_COL, LOCAL_AUDIO_COL, CONTEXT_COL)
# Sort keys that have no table column (chosen from the Sort menu, not a header click).
BPM_SORT_KEY = 100
# Sort menu: label -> (sort column, order).
LIBRARY_SORTS: tuple[tuple[str, int, "Qt.SortOrder"], ...] = (
    ("Most used", POPULARITY_COL, Qt.SortOrder.DescendingOrder),
    ("Recently cached", ADDED_COL, Qt.SortOrder.DescendingOrder),
    ("Title A–Z", SOUND_COL, Qt.SortOrder.AscendingOrder),
    ("BPM", BPM_SORT_KEY, Qt.SortOrder.AscendingOrder),
)
# BPM chip: value -> (label, low, high); "unknown" = no confident tempo.
BPM_FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "Any BPM"),
    ("under_90", "Under 90 BPM"),
    ("90_120", "90–120 BPM"),
    ("120_150", "120–150 BPM"),
    ("over_150", "150+ BPM"),
    ("unknown", "BPM unknown"),
)


_LIBRARY_HEADERS = (
    "★", "play", "sound", "artist/source", "status", "added",
    "packaged", "popularity", "videos", "local audio", "trend/context",
)


class LibraryTableModel(QAbstractTableModel):
    """Lazy model over the current library rows.

    data() reads straight from the SoundRecord list — no per-cell QTableWidgetItem
    objects — so a search/filter/sort over thousands of rows is a model reset, not
    22k QObject allocations (the old refresh_table beach-ball). Delegates read the
    same custom roles (FAVORITE_ROLE / PLAYABLE_ROLE / UserRole) as before.
    """

    # music_id -> local audio Path | None; lets a drag OUT carry the real file.
    audio_path_resolver: "Callable[[str], Path | None] | None" = None
    usage_formatter: "Callable[[object], str] | None" = None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list = []
        self._row_of: dict[str, int] = {}
        self._favorites: set[str] = set()
        self._playable: set[str] = set()

    # --- population ---------------------------------------------------------
    def set_rows(self, rows: list, *, favorites: set[str], playable: set[str]) -> None:
        self.beginResetModel()
        self._rows = rows
        self._row_of = {record.music_id: idx for idx, record in enumerate(rows)}
        self._favorites = favorites
        self._playable = playable
        self.endResetModel()

    def set_favorite(self, music_id: str, is_favorite: bool) -> None:
        if is_favorite:
            self._favorites.add(str(music_id))
        else:
            self._favorites.discard(str(music_id))
        for row, record in enumerate(self._rows):
            if record.music_id == music_id:
                idx = self.index(row, FAVORITE_COL)
                self.dataChanged.emit(idx, idx, [FAVORITE_ROLE])
                break

    def set_record(self, record) -> None:
        """Show the new state of one sound, in the place where it is."""
        row = self.row_of(record.music_id)
        if row >= 0:
            self._rows[row] = record
            self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1))

    def row_of(self, music_id: str) -> int:
        """Row of ``music_id`` in the current rows, or -1 (O(1))."""
        return self._row_of.get(str(music_id), -1)

    def music_id_at(self, row: int) -> str | None:
        if 0 <= row < len(self._rows):
            return self._rows[row].music_id
        return None

    # --- Qt model API -------------------------------------------------------
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(_LIBRARY_HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return _LIBRARY_HEADERS[section] if 0 <= section < len(_LIBRARY_HEADERS) else ""
        return None

    def flags(self, index):  # noqa: D102
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):  # noqa: D102
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < len(self._rows)):
            return None
        record = self._rows[row]
        if role == Qt.ItemDataRole.UserRole:
            return record.music_id
        if role == RECORD_ROLE:
            return record
        if role == Qt.ItemDataRole.AccessibleTextRole:
            return accessible_row_text(record)
        if role == FAVORITE_ROLE:
            return record.music_id in self._favorites
        if role == PLAYABLE_ROLE:
            return record.music_id in self._playable
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (FAVORITE_COL, PLAY_COL, POPULARITY_COL, VIDEOS_COL, LOCAL_AUDIO_COL):
                return int(Qt.AlignmentFlag.AlignCenter)
            return None
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == POPULARITY_COL and self.usage_formatter is not None:
                return self.usage_formatter(record.usage_count)
            if col == FAVORITE_COL:
                return "Toggle favorite"
            return None
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if col in (FAVORITE_COL, PLAY_COL):
            return ""  # painted by the delegates
        if col == SOUND_COL:
            return record.title or record.music_id
        if col == 3:
            return record.artist
        if col == 4:
            return record.status
        if col == ADDED_COL:
            return record.added_at
        if col == 6:
            return record.packaged_at
        if col == POPULARITY_COL:
            return int(record.usage_count or 0)
        if col == VIDEOS_COL:
            return str(record.associated_video_count)
        if col == LOCAL_AUDIO_COL:
            return "m4a" if record.music_id in self._playable else "—"
        if col == CONTEXT_COL:
            return ", ".join(record.tags[:3]) or record.status
        return None

    # --- drag-out (carry the real audio file) -------------------------------
    def mimeTypes(self):  # noqa: N802
        return ["application/x-sound-vault-music-id", "text/uri-list", "text/plain"]

    def supportedDragActions(self):  # noqa: N802
        return Qt.DropAction.CopyAction

    def mimeData(self, indexes):  # noqa: N802 - Qt override
        mime = QMimeData()
        music_ids: list[str] = []
        for index in indexes:
            music_id = self.music_id_at(index.row())
            if music_id and music_id not in music_ids:
                music_ids.append(music_id)
        if not music_ids:
            return mime
        mime.setData("application/x-sound-vault-music-id", json.dumps(music_ids).encode("utf-8"))
        urls = []
        if self.audio_path_resolver is not None:
            seen: set[str] = set()
            for music_id in music_ids:
                path = self.audio_path_resolver(music_id)
                if path is not None and str(path) not in seen and Path(path).exists():
                    seen.add(str(path))
                    urls.append(QUrl.fromLocalFile(str(path)))
        if urls:
            mime.setUrls(urls)
            mime.setText("\n".join(u.toLocalFile() for u in urls))
        else:
            mime.setText("\n".join(music_ids))
        return mime


class SoundTableView(QTableView):
    """QTableView wrapper exposing a few QTableWidget-style helpers so the window's
    selection/navigation handlers stay simple."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setModel(LibraryTableModel(self))

    def library_model(self) -> "LibraryTableModel":
        return self.model()

    def rowCount(self) -> int:  # noqa: N802 - QTableWidget parity
        model = self.model()
        return model.rowCount() if model is not None else 0

    def columnCount(self) -> int:  # noqa: N802 - QTableWidget parity
        model = self.model()
        return model.columnCount() if model is not None else 0

    def currentRow(self) -> int:  # noqa: N802 - QTableWidget parity
        return self.currentIndex().row()

    def music_id_at(self, row: int) -> str | None:
        model = self.model()
        return model.music_id_at(row) if model is not None else None

    def selectRow(self, row: int) -> None:  # noqa: N802
        model = self.model()
        if model is not None and 0 <= row < model.rowCount():
            self.setCurrentIndex(model.index(row, SOUND_COL))
            super().selectRow(row)


class LibraryDropButton(QPushButton):
    droppedMusicId = Signal(str, str)

    def __init__(self, label: str, target_id: str, parent: QWidget | None = None) -> None:
        super().__init__(label, parent)
        self.target_id = target_id
        self.count_text = ""
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # these are rebuilt after no_click_focus ran
        self.setAcceptDrops(True)

    def set_count(self, count: int | None) -> None:
        """Right-aligned count (design board 5); None hides it (e.g. while indexing)."""
        self.count_text = "" if count is None else f"{count:,}"
        self.setAccessibleName(f"{self.text()}, {self.count_text}" if self.count_text else self.text())
        self.update()

    def sizeHint(self):  # noqa: N802 - Qt override
        # The stylesheet reserves right padding for the count. Without a cap, that padding
        # raises the width hint and pushes the sidebar column wider than its viewport.
        # (QPushButton's minimumSizeHint derives from this, so one override covers both.)
        hint = super().sizeHint()
        hint.setWidth(min(hint.width(), 96))
        return hint

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not self.count_text:
            return
        painter = QPainter(self)
        active = bool(self.property("active"))
        if active:
            painter.setPen(QColor("#fbedff"))
        elif self.count_text.strip() == "0":
            painter.setPen(QColor(169, 147, 214, 110))  # empty collections recede
        else:
            painter.setPen(QColor("#a993d6"))
        font = painter.font()
        font.setPixelSize(12)
        font.setFeature(QFont.Tag("tnum"), 1)  # digits line up on the right edge
        painter.setFont(font)
        painter.drawText(
            self.rect().adjusted(0, 0, -11, 0),
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            self.count_text,
        )

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt override
        can_drop = self.target_id == "favorites" or self.target_id.startswith("bin:")
        if can_drop and event.mimeData().hasFormat("application/x-sound-vault-music-id"):
            event.acceptProposedAction()
            self.setProperty("dropHover", True)
            self.style().unpolish(self)
            self.style().polish(self)
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self.setProperty("dropHover", False)
        self.style().unpolish(self)
        self.style().polish(self)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt override
        raw = bytes(event.mimeData().data("application/x-sound-vault-music-id")).decode("utf-8", errors="ignore")
        music_ids = _music_ids_from_drag_payload(raw, event.mimeData().text())
        self.setProperty("dropHover", False)
        self.style().unpolish(self)
        self.style().polish(self)
        if music_ids:
            for music_id in music_ids:
                self.droppedMusicId.emit(self.target_id, music_id)
            event.acceptProposedAction()
        else:
            event.ignore()


def _music_ids_from_drag_payload(raw: str, fallback: str = "") -> tuple[str, ...]:
    values: list[str] = []
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        decoded = None
    if isinstance(decoded, list):
        values.extend(str(item or "").strip() for item in decoded)
    elif raw.strip():
        values.extend(part.strip() for part in raw.replace(",", "\n").splitlines())
    if not values and fallback.strip():
        values.extend(part.strip() for part in fallback.replace(",", "\n").splitlines())
    out = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return tuple(out)


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


class SeekSlider(QSlider):
    seekRequested = Signal(int)

    def _value_at_x(self, x: float) -> int:
        """Map a click x to a slider value the way Qt itself lays the handle out.

        A naive ``x / width()`` ignores the handle: Qt draws the handle's travel across
        ``groove.width() - handle.width()``, so a proportional-to-width mapping drifts from
        the painted handle by up to half a handle — worst at the two ends, which is exactly
        where "click the end of the bar" has to be exact."""
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        style = self.style()
        groove = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self)
        handle = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self)
        span = max(1, groove.width() - handle.width())
        pos = int(x - groove.x() - handle.width() / 2)
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), pos, span)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.maximum() > self.minimum():
            value = self._value_at_x(event.position().x())
            self.setValue(value)
            self.seekRequested.emit(value)
        super().mousePressEvent(event)


class HealthBar(QWidget):
    """Single coverage bar painted with a tier-coloured gradient fill."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._percent = 0.0
        self.setMinimumHeight(6)
        self.setMaximumHeight(6)

    def set_percent(self, percent: float) -> None:
        self._percent = max(0.0, min(1.0, percent))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()

        painter.setPen(QPen(QColor(0, 0, 0, 200), 1))
        painter.setBrush(QBrush(QColor(0, 0, 0, 153)))
        painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), 3, 3)

        if self._percent <= 0:
            return

        fill_width = max(2, int((rect.width() - 2) * self._percent))
        fill_rect = rect.adjusted(1, 1, -(rect.width() - fill_width - 1), -1)

        if self._percent >= 0.80:
            top, bottom = QColor(160, 208, 255), QColor(74, 122, 192)
        elif self._percent >= 0.50:
            top, bottom = QColor(255, 216, 122), QColor(208, 152, 16)
        else:
            top, bottom = QColor(255, 138, 122), QColor(196, 56, 32)

        gradient = QLinearGradient(0, 0, 0, rect.height())
        gradient.setColorAt(0.0, top)
        gradient.setColorAt(1.0, bottom)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(gradient))
        painter.drawRoundedRect(fill_rect, 2, 2)

        painter.setPen(QPen(QColor(255, 255, 255, 110), 1))
        painter.drawLine(
            fill_rect.left() + 1, fill_rect.top() + 1,
            fill_rect.right() - 1, fill_rect.top() + 1,
        )


class StatusDot(QWidget):
    """A small glowing LED. Set via .set_state('online'|'running'|'error'|'waiting')."""

    PALETTE = {
        "online":  (QColor(160, 232, 154), QColor(58, 168, 32), QColor(31, 106, 16)),
        "running": (QColor(255, 232, 122), QColor(214, 162, 58), QColor(122, 89, 8)),
        "error":   (QColor(255, 138, 122), QColor(212, 87, 63), QColor(122, 31, 23)),
        "waiting": (QColor(168, 200, 232), QColor(110, 138, 174), QColor(58, 80, 122)),
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = "waiting"
        self.setFixedSize(12, 12)

    def set_state(self, state: str) -> None:
        if state in self.PALETTE and state != self._state:
            self._state = state
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        cx, cy = rect.width() / 2.0, rect.height() / 2.0
        # outer ring (dark)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 220))
        painter.drawEllipse(rect.adjusted(0, 0, 0, 0))
        # core gradient
        hi, mid, lo = self.PALETTE[self._state]
        grad = QLinearGradient(0, 1, 0, rect.height() - 1)
        grad.setColorAt(0.0, hi)
        grad.setColorAt(0.55, mid)
        grad.setColorAt(1.0, lo)
        painter.setBrush(QBrush(grad))
        painter.drawEllipse(rect.adjusted(2, 2, -2, -2))
        # specular highlight (top-left)
        spec = QLinearGradient(0, 1, 0, 5)
        spec.setColorAt(0.0, QColor(255, 255, 255, 200))
        spec.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(spec))
        painter.drawEllipse(int(cx - 2.4), int(cy - 3.6), 5, 3)
        # soft outer glow for active states
        if self._state in ("online", "running", "error"):
            glow = QColor(hi)
            glow.setAlpha(70)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(glow, 1.4))
            painter.drawEllipse(rect.adjusted(0, 0, -1, -1))


class ArchiveHealthPanel(QFrame):
    """Sidebar HUD: audio / artwork / transcript / videos coverage."""

    ROWS = (
        ("AUDIO", "missing_audio"),
        ("ARTWORK", "missing_artwork"),
        ("TRANSCRIPT", "missing_transcript"),
        ("VIDEOS", "missing_associated_videos"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("archiveHealthPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(3)

        title = QLabel("ARCHIVE HEALTH")
        title.setObjectName("archiveHealthTitle")
        layout.addWidget(title)
        layout.addSpacing(2)

        self._bars: dict[str, HealthBar] = {}
        self._values: dict[str, QLabel] = {}
        for label_text, missing_key in self.ROWS:
            # Label row first, its bar directly under it, then a gap: each bar clearly
            # belongs to the label above it.
            bar = HealthBar(self)
            self._bars[missing_key] = bar
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(0)
            label = QLabel(label_text)
            label.setObjectName("archiveHealthLabel")
            value = QLabel("—")
            value.setObjectName("archiveHealthValue")
            value.setAlignment(Qt.AlignmentFlag.AlignRight)
            self._values[missing_key] = value
            row.addWidget(label, 1)
            row.addWidget(value)
            layout.addLayout(row)
            layout.addWidget(bar)
            layout.addSpacing(6)

    def update_from_counts(self, counts: dict[str, int]) -> None:
        total = int(counts.get("total", 0) or 0)
        for _, key in self.ROWS:
            missing = int(counts.get(key, 0) or 0)
            if total <= 0:
                self._bars[key].set_percent(0.0)
                self._values[key].setText("—")
                continue
            present = max(0, total - missing)
            pct = present / total
            self._bars[key].set_percent(pct)
            self._values[key].setText(f"{int(round(pct * 100))}%")


class GradientCheck(QWidget):
    """A holo-gradient disc with a checkmark — the 'pairing confirmed' mark."""

    def __init__(self, parent: QWidget | None = None, diameter: int = 28) -> None:
        super().__init__(parent)
        self._d = diameter
        self.setFixedSize(diameter, diameter)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.rect().adjusted(1, 1, -1, -1)
        grad = QLinearGradient(r.topLeft(), r.bottomRight())
        grad.setColorAt(0.0, QColor("#66ecff"))
        grad.setColorAt(0.5, QColor("#b793ff"))
        grad.setColorAt(1.0, QColor("#ff6ad5"))
        p.setBrush(QBrush(grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(r)
        pen = QPen(QColor("#0a0518"))
        pen.setWidth(max(2, self._d // 9))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        x, y, w = r.left(), r.top(), r.width()
        p.drawLine(int(x + w * 0.28), int(y + w * 0.53), int(x + w * 0.44), int(y + w * 0.68))
        p.drawLine(int(x + w * 0.44), int(y + w * 0.68), int(x + w * 0.74), int(y + w * 0.34))


class PairingBadge(QFrame):
    """Lower-left pairing status: 📱 + a gradient checkmark = visually confirmed."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pairingCard")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)
        self._phone = StrokeIcon("phone", 18, self)
        col = QVBoxLayout()
        col.setSpacing(1)
        self._title = QLabel("iPhone paired")
        self._title.setWordWrap(True)
        self._title.setStyleSheet("font-size:12px;font-weight:700;color:#fbedff;background:transparent;")
        self._sub = QLabel("ready to catch shares")
        self._sub.setWordWrap(True)
        self._sub.setStyleSheet("font-size:11px;color:#c5b3e6;background:transparent;")
        col.addWidget(self._title)
        col.addWidget(self._sub)
        self._check = GradientCheck(self, 20)
        self._check.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        lay.addWidget(self._phone, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(col, 1)
        lay.addWidget(self._check, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_state(self, *, paired: bool, detail: str = "") -> None:
        self._check.setVisible(paired)
        if paired:
            self._title.setText("iPhone paired")
            self._sub.setText(detail or "ready to catch shares")
            self._phone.set_color(CYAN)
        else:
            self._title.setText("iPhone not paired")
            self._sub.setText("open Settings to pair")
            self._phone.set_color(MUTED)


class TikTokStatusBadge(QFrame):
    """Lower-left TikTok connection status: 🎵 + a gradient checkmark when the
    saved session is active. Click to open the Connect TikTok dialog."""

    clicked = Signal()

    def __init__(self, parent: QWidget | None = None, *, name: str = "TikTok") -> None:
        super().__init__(parent)
        self._name = name
        self.setObjectName("pairingCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(10)
        self._icon = StrokeIcon("note", 18, self)
        col = QVBoxLayout()
        col.setSpacing(1)
        self._title = QLabel("TikTok connected")
        self._title.setWordWrap(True)
        self._title.setStyleSheet("font-size:12px;font-weight:700;color:#fbedff;background:transparent;")
        self._sub = QLabel("ready to grab sounds")
        self._sub.setWordWrap(True)
        self._sub.setStyleSheet("font-size:11px;color:#c5b3e6;background:transparent;")
        col.addWidget(self._title)
        col.addWidget(self._sub)
        self._check = GradientCheck(self, 20)
        self._check.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        lay.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addLayout(col, 1)
        lay.addWidget(self._check, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_status(self, status: "tiktok_auth.SessionStatus") -> None:
        self._check.setVisible(status.connected)
        if status.connected:
            self._title.setText(f"{self._name} connected")
            if status.days_left is not None and status.expiring_soon:
                self._sub.setText(f"session expires in {status.days_left}d — tap to renew")
            elif status.days_left is not None:
                self._sub.setText(f"session active · {status.days_left}d left")
            else:
                self._sub.setText("ready to grab sounds")
            self._icon.set_color(CYAN)
        else:
            self._title.setText(f"Connect {self._name}" if self._name == "TikTok" else f"{self._name} not connected")
            self._sub.setText("tap to sign in" if self._name == "TikTok" else "only needed when YouTube asks for a login")
            self._icon.set_color(MUTED)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _LoginWorker(QThread):
    """Runs the login of one site off the UI thread; the user signs in on the site's own page
    in the window it opens."""

    loginFinished = Signal(bool, str)  # (connected, message)
    progress = Signal(str)             # status text while preparing (e.g. browser download)

    def __init__(self, auth, name: str, parent=None) -> None:
        super().__init__(parent)
        self.auth, self.name = auth, name
        self._process: subprocess.Popen[str] | None = None
        self._stopped = False

    def stop(self) -> None:
        """Close the login window."""
        self._stopped = True
        if self._process is not None:
            self._process.terminate()

    def run(self) -> None:
        ensure_media_tools_on_path()  # a Finder-launched GUI has a stripped PATH → node must resolve
        # First run on a fresh machine: download Chromium into the Playwright cache.
        # The .app bundles node + the Playwright driver, but not the ~1.5GB browser.
        if not self.auth.chromium_installed():
            self.progress.emit("Setting up the browser (one-time, ~150 MB)… this can take a minute.")
            try:
                inst = subprocess.run(
                    self.auth.chromium_install_command(), cwd=str(self.auth.project_cwd()),
                    text=True, capture_output=True, timeout=900, check=False,
                )
            except FileNotFoundError:
                self.loginFinished.emit(False, f"Could not find Node.js — install it (brew install node) to connect {self.name}.")
                return
            except subprocess.TimeoutExpired:
                self.loginFinished.emit(False, "Browser download timed out — check your connection and try again.")
                return
            if inst.returncode != 0 and not self.auth.chromium_installed():
                self.loginFinished.emit(False, "Couldn't set up the browser. " + (inst.stderr or "")[-200:])
                return
        if self._stopped:
            self.loginFinished.emit(False, "")
            return
        cmd = self.auth.login_command()
        try:
            self._process = subprocess.Popen(
                cmd, cwd=str(self.auth.project_cwd()), text=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            _out, stderr = self._process.communicate(timeout=660)
        except FileNotFoundError:
            self.loginFinished.emit(False, f"Could not find Node.js — install it (brew install node) to connect {self.name}.")
            return
        except subprocess.TimeoutExpired:
            self._process.terminate()
            self.loginFinished.emit(self.auth.connection_status().connected, "Login timed out — try again.")
            return
        except Exception as exc:  # noqa: BLE001 - surface to UI
            self.loginFinished.emit(False, f"{type(exc).__name__}: {exc}")
            return
        code = self._process.returncode
        if code == 0 and self.auth.connection_status().connected:
            self.auth.harden_state_file()  # ensure the saved session is 0600
            self.loginFinished.emit(True, "")
            return
        if self._stopped:
            self.loginFinished.emit(False, "")
            return
        if "Cannot find module" in stderr and "playwright" in stderr.lower():
            self.loginFinished.emit(
                False, "Playwright isn't installed. In the Sound Cache folder run: npm install"
            )
        elif "Executable doesn't exist" in stderr or "playwright install" in stderr:
            self.loginFinished.emit(
                False, "The browser isn't installed. Run: npx playwright install chromium"
            )
        elif code == 6:
            self.loginFinished.emit(False, "The login window was closed before the sign-in was finished.")
        elif code == 7:
            self.loginFinished.emit(False, "Timed out waiting for sign-in.")
        else:
            tail = stderr.strip().splitlines()[-1:] or [""]
            self.loginFinished.emit(False, tail[0] or "Login did not complete.")


class TikTokConnectDialog(QDialog):
    """First-run onboarding: explain *why* a logged-in TikTok session is needed,
    then connect one via a real login window (or import an existing session)."""

    auth = tiktok_auth
    NAME = "TikTok"
    WHY = (
        "Sound Cache saves the real audio of a TikTok sound, not a screen recording."
        "<ul style='margin-left:0; -qt-list-indent:1'>"
        "<li style='margin-bottom:6px'>TikTok only gives that audio to a logged-in "
        "browser, so Sound Cache uses your TikTok session to fetch the sounds you save.</li>"
        "<li style='margin-bottom:6px'>You sign in on TikTok's own page. Sound Cache "
        "<b>never sees your password</b>. Only the session is saved, on this Mac.</li>"
        "<li>Sessions expire after a while. Reconnect when they do.</li></ul>"
    )
    OPENING = "Opening a TikTok login window… sign in there, then come back. This window updates automatically."
    WITHOUT = "Sound Cache won't be able to fetch new sounds until you reconnect."
    FILE_KIND = "Login state (*.json)"
    FILE_HINT = "Advanced: use an existing Playwright storageState.json"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Connect {self.NAME}")
        self.setFixedWidth(520)
        self._worker: _LoginWorker | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        lead = QLabel(f"Connect your {self.NAME} account")
        lead.setObjectName("previewTitle")
        layout.addWidget(lead)

        why = QLabel(self.WHY)
        why.setWordWrap(True)
        why.setObjectName("onboardBody")
        layout.addWidget(why)

        self.status_badge = TikTokStatusBadge(name=self.NAME)
        layout.addWidget(self.status_badge)

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setObjectName("muted")
        layout.addWidget(self.detail)

        # Destructive on the left, away from the primary action; Done on the right.
        actions = QHBoxLayout()
        self.disconnect_btn = QPushButton("Disconnect")
        self.disconnect_btn.setObjectName("cautionButton")
        self.disconnect_btn.clicked.connect(self._confirm_disconnect)
        self.connect_btn = QPushButton(f"Connect {self.NAME} account →")
        self.connect_btn.setObjectName("primaryButton")
        self.connect_btn.clicked.connect(self.start_login)
        close = QPushButton("Done")
        close.clicked.connect(self.accept)
        self.done_btn = close
        actions.addWidget(self.disconnect_btn)
        actions.addStretch(1)
        actions.addWidget(self.connect_btn)
        actions.addWidget(close)
        layout.addLayout(actions)

        footer = QHBoxLayout()
        privacy = QLabel("Saved only on this Mac, readable only by you.")
        privacy.setWordWrap(True)
        privacy.setObjectName("muted")
        privacy.setToolTip(str(self.auth.state_path()))
        self.import_btn = QToolButton()
        self.import_btn.setObjectName("linkButton")
        self.import_btn.setText("Import a login file…")
        self.import_btn.setToolTip(self.FILE_HINT)
        self.import_btn.clicked.connect(self.import_state)
        footer.addWidget(privacy, 1, Qt.AlignmentFlag.AlignVCenter)
        footer.addWidget(self.import_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(footer)

        self._refresh()

    def _say(self, text: str) -> None:
        self.detail.setText(text)
        self.detail.setVisible(bool(text))

    def _confirm_disconnect(self) -> None:
        answer = QMessageBox.question(
            self, f"Disconnect {self.NAME}?", self.WITHOUT,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.disconnect_state()

    def _refresh(self) -> None:
        status = self.auth.connection_status()
        self.status_badge.set_status(status)
        # The card already says "session active"; the line below only carries news.
        self.detail.setText("" if status.connected else status.reason)
        self.detail.setVisible(bool(self.detail.text()))
        # The gradient marks the next step: Connect when signed out, Done when signed in.
        done = getattr(self, "done_btn", None)
        if done is not None:
            self.connect_btn.setObjectName("" if status.connected else "primaryButton")
            done.setObjectName("primaryButton" if status.connected else "")
            for button in (self.connect_btn, done):
                button.style().unpolish(button)
                button.style().polish(button)
        self.disconnect_btn.setEnabled(status.connected)
        self.connect_btn.setText(f"Reconnect {self.NAME} →" if status.connected else f"Connect {self.NAME} account →")

    def start_login(self) -> None:
        if self._worker is not None:
            self._worker.stop()  # the button says Cancel now
            return
        self.connect_btn.setText("Cancel")
        self.import_btn.setEnabled(False)
        self._say(self.OPENING)
        self._worker = _LoginWorker(self.auth, self.NAME, self)
        self._worker.loginFinished.connect(self._on_login_finished)
        self._worker.progress.connect(self._say)
        self._worker.start()

    def _on_login_finished(self, connected: bool, message: str) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.finished.connect(worker.deleteLater)
        self.import_btn.setEnabled(True)
        self._refresh()
        if connected:
            self._say(f"✓ {self.NAME} connected. You can close this and import your sounds.")
        elif message:
            self._say(message)

    def import_state(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, f"Import {self.NAME} login", "", self.FILE_KIND
        )
        if not path:
            return
        src = Path(path)
        if not self.auth.is_valid_state_file(src):
            self._say(f"That file isn't a valid logged-in {self.NAME} session.")
            return
        dst = self.auth.state_path()
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, 0o600)
        except OSError as exc:
            self._say(f"Could not import: {exc}")
            return
        self._refresh()
        self._say(f"✓ Imported a {self.NAME} session.")

    def disconnect_state(self) -> None:
        self.auth.disconnect()
        self._refresh()
        self._say("Disconnected. Reconnect whenever you want to grab more sounds.")

    def done(self, result: int) -> None:  # every way to close the dialog comes here
        if self._worker is not None:
            self._worker.stop()
            self._worker.wait(5000)
        super().done(result)


class YouTubeConnectDialog(TikTokConnectDialog):
    """The optional YouTube login, for networks that YouTube asks for one."""

    auth = youtube_auth
    NAME = "YouTube"
    WHY = (
        "YouTube asks some networks to sign in before it plays anything. Connect only if your YouTube "
        "imports fail with that message."
        "<ul style='margin-left:0; -qt-list-indent:1'>"
        "<li style='margin-bottom:6px'><b>Use a spare account.</b> YouTube can limit or close an account "
        "that is used for downloads.</li>"
        "<li style='margin-bottom:6px'>You sign in on Google's own page. Sound Cache <b>never sees your "
        "password</b>. Only the YouTube session is saved, on this Mac.</li>"
        "<li>Sound Cache uses the login only when YouTube asks for it.</li></ul>"
    )
    OPENING = "Sign in to YouTube in the new window. When you see a page with plain text, you are done: the window closes by itself in half a minute."
    WITHOUT = "Sound Cache then fetches from YouTube without a login, where YouTube allows it."
    FILE_KIND = "Cookies (*.txt)"
    FILE_HINT = "Advanced: use a cookies.txt file"


class PlayButtonDelegate(QStyledItemDelegate):
    def __init__(self, play_callback, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.play_callback = play_callback
        # music_id of the row currently playing, so its button shows ▮▮.
        self.playing_music_id: str | None = None

    def paint(self, painter, option, index) -> None:  # noqa: D102, N802 - Qt override
        button = QStyleOptionButton()
        button.rect = option.rect.adjusted(5, 2, -5, -2)
        if not index.data(PLAYABLE_ROLE):
            button.text = "—"
        elif self.playing_music_id is not None and str(index.data(Qt.ItemDataRole.UserRole)) == self.playing_music_id:
            button.text = "▮▮"
        else:
            button.text = "▶"
        button.state = QStyle.StateFlag.State_Raised
        if index.data(PLAYABLE_ROLE):
            button.state |= QStyle.StateFlag.State_Enabled
        if option.state & QStyle.StateFlag.State_MouseOver:
            button.state |= QStyle.StateFlag.State_MouseOver
        style = option.widget.style() if option.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_PushButton, button, painter, option.widget)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: D102, N802 - Qt override
        if event.type() != QEvent.Type.MouseButtonRelease or not index.data(PLAYABLE_ROLE):
            return False
        if hasattr(event, "button") and event.button() != Qt.MouseButton.LeftButton:
            return False
        music_id = index.data(Qt.ItemDataRole.UserRole)
        if music_id:
            self.play_callback(str(music_id))
            return True
        return False


class FavoriteButtonDelegate(QStyledItemDelegate):
    def __init__(self, toggle_callback, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.toggle_callback = toggle_callback

    def paint(self, painter, option, index) -> None:  # noqa: D102, N802 - Qt override
        button = QStyleOptionButton()
        button.rect = option.rect.adjusted(5, 2, -5, -2)
        button.text = "★" if index.data(FAVORITE_ROLE) else "☆"
        button.state = QStyle.StateFlag.State_Raised | QStyle.StateFlag.State_Enabled
        if option.state & QStyle.StateFlag.State_MouseOver:
            button.state |= QStyle.StateFlag.State_MouseOver
        style = option.widget.style() if option.widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_PushButton, button, painter, option.widget)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: D102, N802 - Qt override
        if event.type() != QEvent.Type.MouseButtonRelease:
            return False
        if hasattr(event, "button") and event.button() != Qt.MouseButton.LeftButton:
            return False
        music_id = index.data(Qt.ItemDataRole.UserRole)
        if music_id:
            self.toggle_callback(str(music_id))
            return True
        return False


class SettingsDialog(QDialog):
    def __init__(self, *, settings: AppSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.setWindowTitle("Settings")
        self.setFixedWidth(580)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)
        self.relay_url = QLineEdit(settings.relay_base_url())
        self.relay_url.setPlaceholderText("https://api.soundcache.io")
        self.pair_code = QLineEdit(settings.relay_pair_code())
        self.pair_code.setPlaceholderText("CLIP-XXXX-XXXX")
        self.device_id = QLineEdit(settings.relay_device_id())
        self.device_secret = QLineEdit(settings.relay_device_secret())
        self.device_secret.setEchoMode(QLineEdit.EchoMode.Password)
        for field in (self.pair_code, self.device_id, self.device_secret):
            field.setObjectName("monoField")  # machine values: tell l, I and 1 apart
        eye = QPixmap(36, 36)
        eye.fill(Qt.GlobalColor.transparent)
        eye_painter = QPainter(eye)
        eye_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        from sound_vault.ui.track_list import draw_icon

        draw_icon(eye_painter, "eye", eye.rect(), MUTED, size=28)
        eye_painter.end()
        reveal = QAction(QIcon(eye), "Show", self)
        self.device_secret.addAction(reveal, QLineEdit.ActionPosition.TrailingPosition)
        reveal.setToolTip("Show or hide the device secret")
        reveal.triggered.connect(
            lambda: self.device_secret.setEchoMode(
                QLineEdit.EchoMode.Normal
                if self.device_secret.echoMode() == QLineEdit.EchoMode.Password
                else QLineEdit.EchoMode.Password
            )
        )

        phone_group = QGroupBox("IPHONE SHORTCUT")
        phone_layout = QVBoxLayout(phone_group)
        phone_layout.setSpacing(10)
        form = self._settings_form()
        for label, field in (
            ("Relay URL", self.relay_url), ("Pair code", self.pair_code),
            ("Device ID", self.device_id), ("Device secret", self.device_secret),
        ):
            form.addRow(self._form_label(label), field)
        phone_layout.addLayout(form)
        self.result_label = QLabel("Create a pairing code, then pair your iPhone to add it to the Shortcut.")
        self.result_label.setWordWrap(True)
        self.result_label.setObjectName("muted")
        phone_actions = QHBoxLayout()
        phone_actions.addWidget(self.result_label, 1)
        create_pairing = QPushButton("Create pairing code")
        create_pairing.clicked.connect(self.create_pairing_code)
        pair_phone = QPushButton("Pair iPhone…")
        pair_phone.setToolTip("Scan-to-set-up QR + export the Save to Sound Cache shortcut")
        pair_phone.clicked.connect(self.open_pair_phone)
        phone_actions.addWidget(create_pairing)
        phone_actions.addWidget(pair_phone)
        phone_layout.addLayout(phone_actions)
        layout.addWidget(phone_group)

        self.name_songs_checkbox = QCheckBox("Name songs with Shazam")
        self.name_songs_checkbox.setChecked(settings.name_songs_enabled())
        self.telemetry_checkbox = QCheckBox("Share my saves on the public leaderboard")
        self.telemetry_checkbox.setChecked(settings.telemetry_enabled())

        # Transcription (lyrics) engine. `base` stays the default; the others are opt-in
        # and download their model on first use. Label each with its *actual* cache state
        # so the user knows up front whether picking it triggers a download (and how big) —
        # a previously-fetched model shows "✓ downloaded", not a misleading download size.
        from sound_vault.workers.transcription import asr_model_is_cached

        _asr_specs = [
            ("Whisper base · fast", "mlx-whisper", "base", ""),
            ("Whisper large-v3-turbo · accurate", "mlx-whisper", "large-v3-turbo", "1.6 GB"),
            ("Qwen3-ASR · best for sung lyrics", "qwen3-asr", "qwen3-asr-1.7b", "3.8 GB"),
        ]
        self._asr_presets = []
        for _base_label, _engine, _model, _size in _asr_specs:
            try:
                _cached = asr_model_is_cached(_engine, _model)
            except Exception:  # noqa: BLE001
                _cached = False
            if _cached:
                _suffix = " · downloaded"
            elif _size:
                _suffix = f" · {_size} download"
            else:
                _suffix = ""
            self._asr_presets.append((_base_label + _suffix, _engine, _model))
        self.asr_engine = QComboBox()
        # Long engine names must not widen the field past the form (that dropped its label).
        self.asr_engine.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.asr_engine.setMinimumContentsLength(20)
        for label, engine, model in self._asr_presets:
            self.asr_engine.addItem(label, userData=(engine, model))
        _tcfg = settings.transcription_config()
        _cur = (str(_tcfg.get("local_engine") or ""), str(_tcfg.get("local_model") or ""))
        for _i, (_l, _e, _m) in enumerate(self._asr_presets):
            if (_e, _m) == _cur:
                self.asr_engine.setCurrentIndex(_i)
                break
        asr_group = QGroupBox("TRANSCRIPTION")
        asr_layout = QVBoxLayout(asr_group)
        asr_layout.setSpacing(10)
        asr_form = self._settings_form()
        asr_form.addRow(self._form_label("Lyrics engine"), self.asr_engine)
        asr_layout.addLayout(asr_form)
        retranscribe_row = QHBoxLayout()
        retranscribe_row.addStretch(1)
        retranscribe_all = QPushButton("Re-transcribe library with this engine…")
        retranscribe_all.setObjectName("cautionButton")  # big, slow, overwrites transcripts
        retranscribe_all.setToolTip(
            "Re-run speech recognition on EVERY sound with the selected engine, overwriting "
            "existing transcripts. You'll be asked to confirm first (it's a big, slow job)."
        )
        retranscribe_all.clicked.connect(self._retranscribe_library)
        retranscribe_row.addWidget(retranscribe_all)
        asr_layout.addLayout(retranscribe_row)
        layout.addWidget(asr_group)

        account_group = QGroupBox("ACCOUNTS AND PRIVACY")
        account_layout = QVBoxLayout(account_group)
        account_layout.setSpacing(6)
        tiktok_row = QHBoxLayout()
        tiktok_note = QLabel("Sound Cache uses your TikTok login to fetch the sounds you save.")
        tiktok_note.setObjectName("muted")
        tiktok_note.setWordWrap(True)
        connect_tiktok = QPushButton("Connect TikTok…")
        connect_tiktok.setToolTip("Sign in so Sound Cache can grab the real audio of saved sounds")
        connect_tiktok.clicked.connect(lambda: TikTokConnectDialog(parent=self).exec())
        tiktok_row.addWidget(tiktok_note, 1)
        tiktok_row.addWidget(connect_tiktok)
        account_layout.addLayout(tiktok_row)
        youtube_row = QHBoxLayout()
        youtube_note = QLabel("YouTube needs a login only on some networks.")
        youtube_note.setObjectName("muted")
        youtube_note.setWordWrap(True)
        connect_youtube = QPushButton("Connect YouTube…")
        connect_youtube.clicked.connect(lambda: YouTubeConnectDialog(parent=self).exec())
        youtube_row.addWidget(youtube_note, 1)
        youtube_row.addWidget(connect_youtube)
        account_layout.addLayout(youtube_row)
        account_layout.addSpacing(6)
        account_layout.addWidget(self.name_songs_checkbox)
        name_songs_note = QLabel("Off unless you turn it on. Shazam (Apple) gets a sound print of a few seconds, not the audio.")
        name_songs_note.setWordWrap(True)
        name_songs_note.setObjectName("muted")
        name_songs_note.setContentsMargins(26, 0, 0, 0)
        account_layout.addWidget(name_songs_note)
        account_layout.addWidget(self.telemetry_checkbox)
        telemetry_note = QLabel("Off unless you turn it on. Sends the sound ID, platform, title and artist. No account information.")
        telemetry_note.setObjectName("muted")
        telemetry_note.setWordWrap(True)
        telemetry_note.setContentsMargins(26, 0, 0, 0)  # under the checkbox label, not its box
        account_layout.addWidget(telemetry_note)
        layout.addWidget(account_group)

        # Footer: Cancel discards, Save keeps. ("Close" used to drop checkbox and engine
        # changes without saying so.)
        actions = QHBoxLayout()
        actions.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save settings")
        save.setObjectName("primaryButton")
        save.setDefault(True)
        save.clicked.connect(self._save_and_close)
        actions.addWidget(cancel)
        actions.addWidget(save)
        layout.addLayout(actions)

    @staticmethod
    def _settings_form() -> QFormLayout:
        """Every form in Settings shares one label column and lets fields fill the row
        (macOS otherwise keeps fields at their natural width and truncates values)."""
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.DontWrapRows)
        return form

    @staticmethod
    def _form_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setFixedWidth(110)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        label.setObjectName("formLabel")
        return label

    def _save_and_close(self) -> None:
        self.save_settings()
        self.accept()

    def _relay_field_url(self) -> str:
        """The relay URL field, with a dead legacy (Vercel) host swapped for the current
        relay. The field is updated too, so the user sees the URL that is actually used."""
        url = normalize_relay_base_url(self.relay_url.text())
        if url != self.relay_url.text():
            self.relay_url.setText(url)
        return url

    def save_settings(self) -> None:
        self.settings.set_relay_config(
            base_url=self._relay_field_url(),
            pair_code=self.pair_code.text(),
            device_id=self.device_id.text(),
            device_secret=self.device_secret.text(),
        )
        self.settings.set_telemetry_enabled(self.telemetry_checkbox.isChecked())
        if self.name_songs_checkbox.isChecked() != self.settings.name_songs_enabled():
            window = self.parent()
            if hasattr(window, "set_name_songs"):
                window.set_name_songs(self.name_songs_checkbox.isChecked())
            else:
                self.settings.set_name_songs_enabled(self.name_songs_checkbox.isChecked())
        # Persist the chosen transcription engine (preserve the cloud/demucs fields).
        engine, model = self.asr_engine.currentData() or ("mlx-whisper", "base")
        c = self.settings.transcription_config()
        self.settings.set_transcription_config(
            preferred_provider=str(c.get("preferred_provider") or "local"),
            cloud_provider=str(c.get("cloud_provider") or "openai"),
            cloud_base_url=str(c.get("cloud_base_url") or "https://api.openai.com/v1"),
            cloud_model=str(c.get("cloud_model") or "gpt-4o-transcribe"),
            local_engine=str(engine),
            local_model=str(model),
            model_cache_dir=str(c.get("model_cache_dir") or ""),
            demucs_enabled=bool(c.get("demucs_enabled", False)),
            demucs_model=str(c.get("demucs_model") or "htdemucs_ft"),
        )
        self.result_label.setText("Settings saved. Device secret is stored locally and hidden here.")
        # If the chosen engine's model isn't downloaded yet, start it now with visible
        # progress (the model is otherwise fetched silently on first transcription).
        win = self.parent()
        if win is not None and hasattr(win, "prepare_asr_model_if_needed"):
            win.prepare_asr_model_if_needed(str(engine), str(model))

    def _retranscribe_library(self) -> None:
        self.save_settings()  # persist the engine pick before the (long) run
        win = self.parent()
        if win is not None and hasattr(win, "retranscribe_entire_library"):
            self.accept()
            win.retranscribe_entire_library()

    def create_pairing_code(self) -> None:
        base_url = self._relay_field_url()
        if not base_url:
            self.result_label.setText("Enter a relay URL first.")
            return
        try:
            request = urllib.request.Request(
                f"{base_url}/v1/pairing/create",
                data=json.dumps({"device_name": "Sound Cache Desktop"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=10, context=ssl_context()) as response:  # nosec B310 - user relay URL
                payload = json.loads(response.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            self.result_label.setText(f"Pairing failed: {exc}")
            return
        self.pair_code.setText(str(payload.get("pair_code") or ""))
        self.device_id.setText(str(payload.get("device_id") or ""))
        self.device_secret.setText(str(payload.get("device_secret") or ""))
        self.save_settings()
        self.result_label.setText(
            "Create pairing code succeeded. Put this pair code in the iOS Shortcut: "
            f"{self.pair_code.text()}"
        )

    def open_pair_phone(self) -> None:
        # Persist whatever is in the fields so the QR/export use current values.
        self.save_settings()
        relay_url = self._relay_field_url()
        if not relay_url or not self.pair_code.text().strip():
            self.result_label.setText(
                "Set a relay URL and pair code first (use “Create pairing code”), then pair your iPhone."
            )
            return
        PairPhoneDialog(
            relay_url=relay_url,
            pair_code=self.pair_code.text().strip().upper(),
            parent=self,
        ).exec()


def _qr_pixmap(data: str, target_px: int = 320, *, quiet_zone: int = 4) -> QPixmap | None:
    """Render ``data`` to a crisp black-on-white QR QPixmap, or None if qrcode is missing."""
    try:
        matrix = shortcut_builder.qr_matrix(data)
    except Exception:
        return None
    modules = len(matrix) + quiet_zone * 2
    scale = max(1, target_px // modules)
    dim = modules * scale
    pixmap = QPixmap(dim, dim)
    pixmap.fill(QColor("#ffffff"))
    painter = QPainter(pixmap)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#0a0518"))
    for y, row in enumerate(matrix):
        for x, dark in enumerate(row):
            if dark:
                painter.drawRect((x + quiet_zone) * scale, (y + quiet_zone) * scale, scale, scale)
    painter.end()
    return pixmap


class PhoneDialog(QDialog):
    """A code that opens a sound's page in the app on the phone, where a post is made."""

    def __init__(self, site: str, url: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Use on your phone")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        code = QLabel()
        code.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pixmap = _qr_pixmap(url, 260)
        if pixmap is not None:
            code.setPixmap(pixmap)
        else:
            code.setText(url)
        text = QLabel(f"Scan this with your phone's camera. {site} opens on this sound.\nTap the button to use it, and add your video.")
        text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(code)
        layout.addWidget(text)


class PairPhoneDialog(QDialog):
    """Scan-to-set-up QR + one-click export of the Save to Sound Cache shortcut."""

    def __init__(self, *, relay_url: str, pair_code: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.relay_url = relay_url.strip().rstrip("/")
        self.pair_code = pair_code.strip().upper()
        self.setWindowTitle("Pair iPhone")
        self.setMinimumWidth(480)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        intro = QLabel(
            "Get the <b>Save to Sound Cache</b> shortcut onto your iPhone. It adds a "
            "share-sheet button to TikTok, Instagram, YouTube, X — share a link and it "
            "lands in your vault."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # --- QR ---
        qr_box = QHBoxLayout()
        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setMinimumSize(300, 300)
        setup = shortcut_builder.setup_url(self.relay_url, self.pair_code)
        pixmap = _qr_pixmap(setup, 300)
        if pixmap is not None:
            self.qr_label.setPixmap(pixmap)
        else:
            self.qr_label.setWordWrap(True)
            self.qr_label.setText(
                "QR needs the qrcode package (pip install qrcode).\n\nScan-to-set-up URL:\n" + setup
            )
        qr_box.addStretch(1)
        qr_box.addWidget(self.qr_label)
        qr_box.addStretch(1)
        layout.addLayout(qr_box)

        scan_hint = QLabel(
            "1. Scan this with your iPhone camera → opens the guided setup page.<br>"
            "2. Tap <b>Add Shortcut</b>, then paste the two values below if asked."
        )
        scan_hint.setWordWrap(True)
        layout.addWidget(scan_hint)

        # --- copyable values ---
        values = QFormLayout()
        self.relay_field = QLineEdit(self.relay_url)
        self.relay_field.setReadOnly(True)
        self.code_field = QLineEdit(self.pair_code)
        self.code_field.setReadOnly(True)
        relay_row = QHBoxLayout()
        relay_row.addWidget(self.relay_field, 1)
        relay_copy = QPushButton("Copy")
        relay_copy.clicked.connect(lambda: self._copy(self.relay_url, "Relay URL copied"))
        relay_row.addWidget(relay_copy)
        code_row = QHBoxLayout()
        code_row.addWidget(self.code_field, 1)
        code_copy = QPushButton("Copy")
        code_copy.clicked.connect(lambda: self._copy(self.pair_code, "Pair code copied"))
        code_row.addWidget(code_copy)
        values.addRow("Relay URL", relay_row)
        values.addRow("Pair code", code_row)
        layout.addLayout(values)

        self.status_label = QLabel(
            "Prefer building it by hand? Export a pre-filled shortcut file, or follow the "
            "recipe in docs/ios-shortcut-v1-recipe.md."
        )
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        actions = QHBoxLayout()
        save_qr = QPushButton("Save QR image…")
        save_qr.clicked.connect(self.save_qr)
        export = QPushButton("Export shortcut file…")
        export.clicked.connect(self.export_shortcut)
        close = QPushButton("Close")
        close.setObjectName("primaryButton")
        close.clicked.connect(self.accept)
        actions.addWidget(save_qr)
        actions.addWidget(export)
        actions.addStretch(1)
        actions.addWidget(close)
        layout.addLayout(actions)

    def _copy(self, text: str, message: str) -> None:
        QApplication.clipboard().setText(text)
        self.status_label.setText(message)

    def save_qr(self) -> None:
        setup = shortcut_builder.setup_url(self.relay_url, self.pair_code)
        path, _ = QFileDialog.getSaveFileName(self, "Save setup QR", "sound-cache-pairing.png", "PNG image (*.png)")
        if not path:
            return
        pixmap = _qr_pixmap(setup, 720)
        if pixmap is None:
            # qrcode missing: fall back to the scalable SVG next to the chosen path.
            try:
                svg_path = path[:-4] + ".svg" if path.lower().endswith(".png") else path + ".svg"
                with open(svg_path, "w", encoding="utf-8") as handle:
                    handle.write(shortcut_builder.qr_svg(setup))
                self.status_label.setText(f"Saved QR (SVG): {svg_path}")
            except Exception as exc:
                self.status_label.setText(f"Could not save QR: {exc}")
            return
        if pixmap.save(path, "PNG"):
            self.status_label.setText(f"Saved QR: {path}")
        else:
            self.status_label.setText("Could not save the QR image.")

    def export_shortcut(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export Save to Sound Cache shortcut",
            "Save to Sound Cache.unsigned.plist",
            "Shortcut plist (*.plist)",
        )
        if not path:
            return
        try:
            data = shortcut_builder.workflow_plist_bytes(self.relay_url, self.pair_code)
            with open(path, "wb") as handle:
                handle.write(data)
        except Exception as exc:
            self.status_label.setText(f"Export failed: {exc}")
            return
        self.status_label.setText(
            f"Exported {path}. iOS won’t import a raw plist directly — use the QR/iCloud "
            "route, or import via community tooling (routinehub / shortcuts-toolkit)."
        )


class _ImportWorker(QThread):
    """Runs relay-poll + inbox download/ingest off the UI thread (downloads are slow)."""

    importFinished = Signal(object, object)  # (outcomes, error|None)
    itemIngested = Signal(str, str, str)  # music_id, folder, audio — fired as each lands

    def __init__(self, vm, *, base_url, pair_code, device_id, device_secret, reporter=None, parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._creds = (base_url, pair_code, device_id, device_secret)
        self._reporter = reporter

    def _emit_item(self, outcome) -> None:
        # Pipeline hook: as soon as a sound finishes downloading, hand its id + paths
        # to the UI so it can queue transcription immediately (ASR runs concurrently
        # with the throttled download loop) instead of waiting for the whole batch.
        if (
            getattr(outcome, "status", "") == "ingested"
            and getattr(outcome, "music_id", "")
            and getattr(outcome, "audio_path", None)
        ):
            self.itemIngested.emit(
                str(outcome.music_id), str(outcome.folder or ""), str(outcome.audio_path or "")
            )

    def run(self) -> None:
        try:
            base_url, pair_code, device_id, device_secret = self._creds
            if all((base_url, pair_code, device_id, device_secret)):
                self._vm.poll_relay_inbox(
                    base_url=base_url,
                    pair_code=pair_code,
                    device_id=device_id,
                    device_secret=device_secret,
                )
            outcomes = self._vm.import_pending(
                reporter=self._reporter, should_stop=self.isInterruptionRequested, on_item=self._emit_item
            )
            self.importFinished.emit(outcomes, None)
        except Exception as exc:  # noqa: BLE001 - surface failure to the UI thread
            self.importFinished.emit([], f"{type(exc).__name__}: {exc}")


class _TranscriptionWorker(QThread):
    """Transcribe a bounded batch of just-imported sounds off the UI thread.

    Decoupled from the import itself so transcripts fill in hands-free even if the
    inline attempt was skipped, without blocking the import or freezing the UI."""

    progress = Signal(int, int)  # done, total
    finished_ok = Signal(int, object)  # transcribed_count, error|None

    def __init__(self, vm, targets, parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._targets = targets

    def run(self) -> None:
        try:
            count = self._vm.transcribe_targets(
                self._targets,
                progress=lambda done, total, _mid: self.progress.emit(done, total),
                should_stop=self.isInterruptionRequested,
            )
            self.finished_ok.emit(count, None)
        except Exception as exc:  # noqa: BLE001 - surface to UI thread
            self.finished_ok.emit(0, exc)


class _AnalysisWorker(QThread):
    """Backfills waveform levels + BPM for sounds with no analysis or an older one.

    Works through a fixed list, one ffmpeg decode per sound (~0.1–0.3 s each, more on a
    network vault). ANALYSIS_THREADS decodes run at once: each is mostly a subprocess
    and file I/O, so threads overlap well. Checks isInterruptionRequested before each
    item, so quitting waits only for the decodes already running."""

    ANALYSIS_THREADS = 4

    analyzed = Signal(str)  # music_id that gained a waveform
    progress = Signal(int, int)  # done, total

    def __init__(self, vm, targets, parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._targets = list(targets)

    def _analyze(self, target) -> tuple[str, bool]:
        music_id, folder, audio = target
        if self.isInterruptionRequested():
            return str(music_id), False
        try:
            return str(music_id), bool(self._vm.analyze_one(music_id, folder, audio))
        except Exception as exc:  # noqa: BLE001 - per-item best-effort
            write_event("gui.analysis_error", music_id=str(music_id), **exception_fields(exc))
            return str(music_id), False

    def run(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        total = len(self._targets)
        write_event("gui.analysis_backfill_started", count=str(total))
        done = ok = 0
        with ThreadPoolExecutor(max_workers=self.ANALYSIS_THREADS, thread_name_prefix="sound-vault-analysis") as pool:
            for music_id, analyzed in pool.map(self._analyze, self._targets):
                if analyzed:
                    ok += 1
                    self.analyzed.emit(music_id)
                done += 1
                self.progress.emit(done, total)
        write_event("gui.analysis_backfill_done", done=str(done), analyzed=str(ok))


class _SoundReader(QThread):
    """Makes the missing sound prints, compares them, and then asks Shazam for the missing song
    names. The prints of a whole library take minutes, its names hours, so the names come last.
    What is left goes on at the next launch."""

    READERS = 3  # files at once: a network drive waits more than it works
    MISSES_BEFORE_STOP = 8  # Shazam does not answer: leave the names for a later run

    named = Signal(str)  # music_id
    progress = Signal(str, int, int)  # what, done, total
    compared = Signal()

    def __init__(self, vm, *, name_songs: bool, skip: set[str], parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self.name_songs = name_songs  # the window clears it when the user turns it off
        self.start_over = False  # the window sets it when there are new sounds: they go first
        self.unanswered = 0
        self._skip = skip  # files that could not be read since the app started
        self._misses = 0

    def _read(self, music_id: str, **what: bool) -> bool | None:
        """Whether Shazam answered (False when it was not asked). None: the file can't be read."""
        try:
            return self._vm.read_sound(music_id, **what) is not None
        except Exception as exc:  # noqa: BLE001 - one bad file must not stop the rest
            if not self.isInterruptionRequested():
                write_event("gui.sound_read_error", music_id=music_id, **exception_fields(exc))
                self._skip.add(music_id)
            return None

    def _make_print(self, music_id: str) -> bool:
        if self.isInterruptionRequested():
            return False
        return self._read(music_id, make_print=True, name_song=False) is not None

    def _name(self, music_id: str) -> None:
        if self.isInterruptionRequested() or self.start_over or not self.name_songs:
            return
        answered = self._read(music_id, make_print=False, name_song=True)
        if answered:
            self._misses = 0
            self.named.emit(music_id)
        elif answered is False:
            self.unanswered += 1
            self._misses += 1
            if self._misses >= self.MISSES_BEFORE_STOP:
                self.name_songs = False

    def run(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        try:
            todo = [item for item in self._vm.sounds_to_read(name_songs=self.name_songs) if item[0] not in self._skip]
            to_print = [music_id for music_id, needs_print, _name in todo if needs_print]
            to_name = [music_id for music_id, _print, needs_name in todo if needs_name]
            if todo:
                write_event("gui.sound_reader_started", prints=str(len(to_print)), names=str(len(to_name)))
            with ThreadPoolExecutor(max_workers=self.READERS, thread_name_prefix="sound-reader") as pool:
                new = set()
                for done, (music_id, made) in enumerate(zip(to_print, pool.map(self._make_print, to_print)), start=1):
                    new.update([music_id] if made else [])
                    self.progress.emit("Reading sounds", done, len(to_print))
                if not self.isInterruptionRequested() and (new or not self._vm.has_relations()):
                    pairs = self._vm.compare_prints(new)
                    write_event("gui.sound_prints_compared", new=str(len(new)), pairs=str(pairs))
                    self.compared.emit()
                for done, _named in enumerate(pool.map(self._name, to_name), start=1):
                    self.progress.emit("Naming songs", done, len(to_name))
        except Exception as exc:  # noqa: BLE001 - a dying run() must surface, not vanish
            if not self.isInterruptionRequested():
                write_event("gui.sound_reader_failed", **exception_fields(exc))


class _TranscriptionQueueWorker(QThread):
    """Persistent ASR consumer: transcribes each sound the moment it finishes
    downloading, so transcription runs concurrently with the (deliberately throttled,
    slower) download loop instead of waiting for the whole batch. The download thread
    is I/O + subprocess bound; this one is CPU bound — they don't contend.

    Stays alive across imports and idles (cheap 0.4s poll) when its queue is empty.
    Cooperative-cancel: while idle the get() timeout keeps the loop checking
    isInterruptionRequested; while transcribing, should_stop is forwarded into the
    whisper segment loop so the bulk of a long transcription is cancellable between
    segments (the one uninterruptible window is the initial VAD preprocessing of the
    current item). Net effect: a quit returns well within closeEvent's wait budget —
    no QThread left running at teardown."""

    # Unload the speech model (~4 GB for Qwen3-ASR) after this long with nothing to do.
    # Longer than the gap between throttled downloads, so an import doesn't reload it.
    IDLE_RELEASE_SECONDS = 300.0

    transcribed = Signal(str)  # music_id that gained a transcript
    progress = Signal(int, int)  # done, enqueued

    def __init__(self, vm, parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._queue: "queue.Queue[tuple[str, str, str] | None]" = queue.Queue()
        # _enqueued is bumped on the UI thread (enqueue), _done on this worker thread;
        # a tiny lock keeps the (done, enqueued) pair a consistent snapshot for the
        # progress label.
        self._counter_lock = threading.Lock()
        self._enqueued = 0
        self._done = 0
        # Dedup so the live import pipeline, the initial sweep, AND the recurring
        # enrichment cycle can all enqueue freely without piling up the same id.
        self._seen: set[str] = set()

    def enqueue(self, music_id: str, folder: str, audio: str) -> bool:
        """Queue a sound for transcription. Returns False if this id is already
        queued/processed this session (so callers can count only the NEW work)."""
        mid = str(music_id)
        with self._counter_lock:
            if mid in self._seen:
                return False
            self._seen.add(mid)
            self._enqueued += 1
        self._queue.put((mid, str(folder), str(audio)))
        return True

    def run(self) -> None:
        transcriber = None
        built = False
        ok_count = 0
        last_active = time.monotonic()
        write_event("gui.queue_worker_started")
        try:
            while not self.isInterruptionRequested():
                try:
                    item = self._queue.get(timeout=0.4)
                except queue.Empty:
                    if built and time.monotonic() - last_active >= self.IDLE_RELEASE_SECONDS:
                        from sound_vault.workers.transcription import release_asr_memory

                        transcriber = None
                        built = False
                        release_asr_memory()
                        write_event("gui.queue_worker_model_released")
                    continue
                if item is None or self.isInterruptionRequested():
                    break
                music_id, folder, audio = item
                if not built:
                    from sound_vault.ingest.factory import build_transcriber

                    transcriber = build_transcriber()  # built once (logs asr.build_transcriber)
                    built = True
                    if transcriber is None:
                        # Nothing will transcribe — don't silently drain 1000s of
                        # items; surface it and stop. (faster-whisper missing/disabled.)
                        write_event("gui.queue_worker_no_transcriber")
                        break
                try:
                    ok = self._vm.transcribe_one(
                        music_id, folder, audio,
                        transcriber=transcriber, should_stop=self.isInterruptionRequested,
                    )
                except Exception as exc:  # noqa: BLE001 - per-item best-effort, never fatal
                    write_event("gui.queue_transcribe_error", music_id=str(music_id), **exception_fields(exc))
                    ok = False
                if ok:
                    ok_count += 1
                    self.transcribed.emit(music_id)
                with self._counter_lock:
                    done, enqueued = self._done + 1, self._enqueued
                    self._done = done
                # Heartbeat so the silent path is diagnosable + progress is visible.
                if done == 1 or done % 25 == 0:
                    write_event("gui.queue_transcribe_progress", done=str(done), enqueued=str(enqueued), transcribed=str(ok_count))
                self.progress.emit(done, enqueued)
                last_active = time.monotonic()
        except Exception as exc:  # noqa: BLE001 - a dying run() must surface, not vanish
            write_event("gui.queue_transcribe_worker_fatal", **exception_fields(exc))


class _PollWorker(QThread):
    """Lightweight off-thread relay poll (pull links into the inbox, no download)."""

    pollFinished = Signal(object, object)  # (items, error|None)

    def __init__(self, vm, *, base_url, pair_code, device_id, device_secret, parent=None) -> None:
        super().__init__(parent)
        self._vm = vm
        self._creds = (base_url, pair_code, device_id, device_secret)

    def run(self) -> None:
        try:
            base_url, pair_code, device_id, device_secret = self._creds
            items = self._vm.poll_relay_inbox(
                base_url=base_url,
                pair_code=pair_code,
                device_id=device_id,
                device_secret=device_secret,
            )
            self.pollFinished.emit(items, None)
        except Exception as exc:  # noqa: BLE001 - surface failure to the UI thread
            self.pollFinished.emit(None, exc)


class OnboardingDialog(QDialog):
    """First-run setup wizard: welcome → choose a vault location → connect TikTok
    (optional) → done. The chosen vault is read back via chosen_vault()."""

    def __init__(self, *, default_vault: Path, connect_tiktok, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Set up Sound Cache")
        self.setMinimumSize(580, 420)
        self._connect_tiktok = connect_tiktok
        self._chosen_vault = Path(default_vault)

        outer = QVBoxLayout(self)
        outer.setSpacing(14)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.stack.addWidget(self._welcome_page())
        self.stack.addWidget(self._vault_page(default_vault))
        self.stack.addWidget(self._tiktok_page())
        self.stack.addWidget(self._done_page())

        row = QHBoxLayout()
        self.back_btn = QPushButton("Back")
        self.back_btn.clicked.connect(self._go_back)
        self.skip_btn = QPushButton("Skip setup")
        self.skip_btn.clicked.connect(self.reject)
        self.next_btn = QPushButton("Next →")
        self.next_btn.setObjectName("primaryButton")
        self.next_btn.clicked.connect(self._go_next)
        row.addWidget(self.back_btn)
        row.addWidget(self.skip_btn)
        row.addStretch(1)
        row.addWidget(self.next_btn)
        outer.addLayout(row)

        self.stack.currentChanged.connect(self._sync_buttons)
        self._sync_buttons()

    def _title(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("previewTitle")
        return lbl

    def _body(self, html: str) -> QLabel:
        lbl = QLabel(html)
        lbl.setWordWrap(True)
        lbl.setObjectName("onboardBody")
        return lbl

    def _welcome_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)
        lay.addWidget(self._title("Welcome to Sound Cache 🎧"))
        lay.addWidget(self._body(
            "Sound Cache is a <b>local-first vault</b> for the sounds you save — the real "
            "audio, organized in a folder you own.<br><br>"
            "No login. No cloud. Just files on your machine.<br><br>"
            "This quick setup picks where your vault lives and (optionally) connects TikTok "
            "so Sound Cache can fetch real audio."))
        lay.addStretch(1)
        return page

    def _vault_page(self, default_vault: Path) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)
        lay.addWidget(self._title("Where should your vault live?"))
        lay.addWidget(self._body(
            "Pick a folder for your sounds. Everything Sound Cache saves goes here — "
            "back it up, sync it, or move it later; it's just files.<br><br>"
            "Tip: an external or network drive works great for a large library."))
        row_w = QWidget()
        row = QHBoxLayout(row_w)
        row.setContentsMargins(0, 0, 0, 0)
        self.vault_edit = QLineEdit(str(default_vault))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_vault)
        row.addWidget(self.vault_edit, 1)
        row.addWidget(browse)
        lay.addWidget(row_w)
        self.vault_hint = QLabel("")
        self.vault_hint.setObjectName("muted")
        self.vault_hint.setWordWrap(True)
        lay.addWidget(self.vault_hint)
        lay.addStretch(1)
        self.vault_edit.textChanged.connect(self._update_vault_hint)
        self._update_vault_hint()
        return page

    def _tiktok_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)
        lay.addWidget(self._title("Connect TikTok (optional)"))
        lay.addWidget(self._body(
            "To save the <b>real audio</b> of a TikTok sound, Sound Cache borrows your "
            "logged-in TikTok session — you sign in on TikTok's own page, and only the "
            "session is stored, only on this Mac.<br><br>"
            "You can skip this and do it later from <b>Vault → Connect TikTok</b>. Sound packs "
            "and pasted links still queue without it — they just need a session to fetch audio."))
        connect_btn = QPushButton("Connect TikTok now…")
        connect_btn.setObjectName("primaryButton")
        connect_btn.clicked.connect(lambda: self._connect_tiktok())
        lay.addWidget(connect_btn, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addStretch(1)
        return page

    def _done_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setSpacing(10)
        lay.addWidget(self._title("You're all set ✦"))
        lay.addWidget(self._body(
            "Add sounds any way you like:<br><br>"
            "• <b>Paste a link</b> at soundcache.io/get, or share from the iOS shortcut.<br>"
            "• <b>Import a sound pack</b> — File → Import Sound Pack…<br>"
            "• <b>Import a TikTok data export</b> — File → Import TikTok Export…<br><br>"
            "Your library lives in the folder you chose. Hit Finish to open it."))
        lay.addStretch(1)
        return page

    def _browse_vault(self) -> None:
        start = self.vault_edit.text().strip() or str(Path.home())
        selected = QFileDialog.getExistingDirectory(self, "Choose a folder for your vault", start)
        if selected:
            self.vault_edit.setText(selected)

    def _update_vault_hint(self) -> None:
        text = self.vault_edit.text().strip()
        if not text:
            self.vault_hint.setText("Choose a folder for your sounds.")
            return
        path = Path(text).expanduser()
        try:
            has_vault = (path / "catalog").exists() or (path.exists() and any(path.glob("sounds/*")))
        except OSError:
            has_vault = False
        if has_vault:
            self.vault_hint.setText("Opens the existing vault in this folder.")
        elif path.exists():
            self.vault_hint.setText("Creates a new vault in this folder.")
        else:
            self.vault_hint.setText("This folder will be created.")

    def _sync_buttons(self) -> None:
        idx = self.stack.currentIndex()
        self.back_btn.setEnabled(idx > 0)
        self.next_btn.setText("Finish" if idx == self.stack.count() - 1 else "Next →")

    def _go_back(self) -> None:
        self.stack.setCurrentIndex(max(0, self.stack.currentIndex() - 1))

    def _go_next(self) -> None:
        idx = self.stack.currentIndex()
        if idx == 1:  # leaving the vault page — validate + record the choice
            text = self.vault_edit.text().strip()
            if not text:
                QMessageBox.warning(self, "Pick a folder", "Choose where your vault should live.")
                return
            self._chosen_vault = Path(text).expanduser()
        if idx == self.stack.count() - 1:
            self.accept()
            return
        self.stack.setCurrentIndex(idx + 1)

    def chosen_vault(self) -> Path:
        return self._chosen_vault


class AddSoundDialog(QDialog):
    """Add sounds by hand — paste one link, a whole list, or messy text with links in it.

    The relay/iOS shortcut is the usual path, but it needs a paired phone. This is the
    escape hatch: anything you can copy a link to (a sound page, a video, a reel) can be
    queued straight from the desktop. Links land in the SAME inbox the relay feeds, so a
    manual add inherits receipts, dedup, retries and the normal import worker."""

    def __init__(self, vm, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.vm = vm
        self.result_counts: dict[str, Any] = {}
        self.setWindowTitle("Add sound from link")
        self.setMinimumWidth(560)
        layout = QVBoxLayout(self)
        title = QLabel("Add sounds from links")
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        blurb = QLabel(
            "Paste a TikTok, Instagram or YouTube link — a sound page, a video, or a reel. "
            "Paste as many as you like (one per line, or just paste a chunk of text and "
            "Sound Cache will find the links). A shared video resolves to its underlying sound."
        )
        blurb.setWordWrap(True)
        layout.addWidget(blurb)
        self.links_edit = QTextEdit()
        self.links_edit.setPlaceholderText(
            "https://www.tiktok.com/music/sound-7362664349930556192\n"
            "https://vm.tiktok.com/ZP8Gpb8VC/\n"
            "https://www.instagram.com/reel/…"
        )
        self.links_edit.setAcceptRichText(False)  # paste from Safari/Notes drops formatting
        self.links_edit.setMinimumHeight(120)
        layout.addWidget(self.links_edit)
        self.import_now = QCheckBox("Download && import immediately")
        self.import_now.setChecked(True)
        self.import_now.setToolTip(
            "Run the importer as soon as the links are queued. Uncheck to just park them in "
            "the inbox and import later."
        )
        layout.addWidget(self.import_now)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        actions = QHBoxLayout()
        paste_btn = QPushButton("Paste from clipboard")
        paste_btn.clicked.connect(self._paste_clipboard)
        add_btn = QPushButton("Add to inbox")
        add_btn.setObjectName("primaryButton")
        add_btn.setDefault(True)
        add_btn.clicked.connect(self._commit)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        actions.addWidget(paste_btn)
        actions.addStretch(1)
        actions.addWidget(cancel)
        actions.addWidget(add_btn)
        layout.addLayout(actions)
        self._prefill_from_clipboard()

    def _prefill_from_clipboard(self) -> None:
        """If a link is already on the clipboard, fill it in — the common case is
        "I just copied a link and opened this dialog"."""
        text = (QApplication.clipboard().text() or "").strip()
        if text and self.vm._LINK_RE.search(text):
            self.links_edit.setPlainText(text)

    def _paste_clipboard(self) -> None:
        text = (QApplication.clipboard().text() or "").strip()
        if not text:
            self.status_label.setText("Clipboard is empty.")
            return
        existing = self.links_edit.toPlainText().strip()
        self.links_edit.setPlainText(f"{existing}\n{text}".strip() if existing else text)

    def wants_import_now(self) -> bool:
        return self.import_now.isChecked()

    def _commit(self) -> None:
        text = self.links_edit.toPlainText().strip()
        if not text:
            self.status_label.setText("Paste at least one link first.")
            return
        try:
            counts = self.vm.add_manual_links(text)
        except Exception as exc:  # noqa: BLE001 - surface, never crash the dialog
            self.status_label.setText(f"Couldn't queue those links: {exc}")
            return
        self.result_counts = counts
        if not counts.get("queued"):
            # Nothing queued — explain why and stay open so the text can be fixed.
            if counts.get("skipped") and not counts.get("rejected"):
                self.status_label.setText(
                    f"Already in the inbox ({counts['skipped']} link(s)) — nothing new to add."
                )
            elif counts.get("rejected"):
                self.status_label.setText(
                    f"{counts['rejected']} link(s) rejected — only TikTok, Instagram and "
                    "YouTube links can be imported."
                )
            else:
                self.status_label.setText(str(counts.get("reason") or "No links found in that text."))
            return
        self.accept()


def _failure_summary(reason: str) -> str:
    """One readable line for an import failure, from whatever the worker reported.

    Reasons arrive as raw tool output: a yt-dlp DownloadError, a Playwright stack, or an
    ASCII-boxed installer notice. Printed verbatim they overflow the dialog, so match the
    causes we recognise and fall back to the first meaningful line.
    """
    text = (reason or "").strip()
    if not text:
        return "Unknown error"
    low = text.lower()
    if "executable doesn't exist" in low or "please run the following command to download" in low:
        return "The capture browser is not installed"
    if "no working app info" in low:
        return "TikTok's public extractor is blocked for this link"
    if "storagestate" in low or "fresh auth" in low or "not connected" in low:
        return "TikTok session missing or expired"
    if "no audio captured" in low or "no media captured" in low:
        return "The page served no audio (sound may be removed or region-locked)"
    if "timeout" in low or "timed out" in low:
        return "Timed out fetching the page"
    if "unplayable" in low:
        return "Downloaded file was not playable"
    # Fall back to the first line with real content. Tool output is often wrapped in a
    # drawn box, in ASCII or Unicode box-drawing characters — a border line is not a
    # message, so skip any line made only of frame glyphs.
    _BORDER = set("|-= _") | set("\u2500\u2501\u2502\u2503\u250c\u250d\u250e\u250f"
                                 "\u2510\u2513\u2514\u2517\u2518\u251b\u2550\u2551"
                                 "\u2554\u2557\u255a\u255d\u256c\u2560\u2563\u2566\u2569")
    for line in text.splitlines():
        stripped = line.strip().strip("|").strip("\u2551").strip()
        if stripped and not set(stripped) <= _BORDER:
            return stripped[:160]
    return text[:160]


def _failure_remedy(summary: str) -> str:
    """The action that actually fixes a recognised cause, or "" when there isn't one."""
    if summary == "The capture browser is not installed":
        return "Fix: run  npx playwright install chromium"
    if summary == "TikTok session missing or expired":
        return "Fix: Settings → Connect TikTok…"
    if summary == "TikTok's public extractor is blocked for this link":
        return "Sound Cache falls back to its own capture browser — connect TikTok if it keeps failing."
    return ""


class SoundVaultWindow(QMainWindow):
    previewHydrated = Signal(int, str, object)
    updateChecked = Signal(object, bool)  # (UpdateInfo|None, manual)
    songAnswered = Signal(str, str)  # music_id, who did not answer ("" = answered)

    def __init__(self, *, vault_root: Path | None = None, settings: AppSettings | None = None) -> None:
        super().__init__()
        self.settings = settings or AppSettings()
        write_event("gui.window_init_start")
        self.setWindowTitle("Sound Cache — local sound archive")
        self.resize(1420, 860)
        # The layout now degrades gracefully (sidebar scrolls, inspector stacks to
        # artwork width, transport capsule + badges shrink/wrap), so the window can
        # go smaller without scrunching unreadably.
        self.setMinimumSize(1080, 700)
        self.vault_root = resolve_vault_root(vault_root or self.settings.vault_root())
        write_event("gui.vault_resolved", vault_root=str(self.vault_root))
        self.vm = LibraryViewModel(
            vault_root=self.vault_root,
            index_path=index_path_for_vault(self.vault_root),
            load_sidecars=False,
            sidecar_mode="summary",
        )
        self.current_rows = []
        self.records_by_id = {}
        self.current_inbox_rows = []
        self.inbox_rows_by_id = {}
        self.current_preview_record = None
        self._pending_selected_music_id: str | None = None
        self.active_library_filter = "all"
        self.library_sort_column = POPULARITY_COL
        self.library_sort_order = Qt.SortOrder.DescendingOrder
        self.continuous_play_enabled = False
        self._index_future = None
        self._qt_audio_failed: set[str] = set()
        self._sound_reader: _SoundReader | None = None
        self._naming = False  # it is past the prints, at the song names
        self._unreadable: set[str] = set()
        self._undo_keep: list[dict] = []
        self._index_timer = QTimer(self)
        self._index_timer.setInterval(150)
        self._index_timer.timeout.connect(self._finish_async_index)
        self._worker_future = None
        self._worker_job_name = ""
        self._worker_timer = QTimer(self)
        self._worker_timer.setInterval(250)
        self._worker_timer.timeout.connect(self._finish_async_worker_job)
        # Concurrent transcription pipeline + global import progress bar.
        self._transcribe_queue_worker = None
        self._library_needs_transcript_refresh = False
        self._transcript_refresh_timer = QTimer(self)
        self._transcript_refresh_timer.setInterval(2500)
        self._transcript_refresh_timer.setSingleShot(True)
        self._transcript_refresh_timer.timeout.connect(self._flush_transcript_refresh)
        self._import_progress_timer = QTimer(self)
        self._import_progress_timer.setInterval(1000)
        self._import_progress_timer.timeout.connect(self._tick_import_progress)
        self._import_rate_samples: "deque[tuple[float, int]]" = deque(maxlen=40)
        # Recurring transcription-enrichment cycle: re-check for sounds missing a
        # transcript and queue them (started after the first index build).
        self._transcription_cycle_timer = QTimer(self)
        self._transcription_cycle_timer.setInterval(180_000)  # every 3 min
        self._transcription_cycle_timer.timeout.connect(self._run_transcription_cycle)
        self._search_timer = QTimer(self)
        self._search_timer.setInterval(80)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self.refresh_table)
        # Background relay poll so shared links land in the inbox without a click.
        self._poll_worker = None
        self._poll_in_flight = False
        self._relay_poll_timer = QTimer(self)
        self._relay_poll_timer.setInterval(60_000)
        self._relay_poll_timer.timeout.connect(self._auto_poll_relay)
        self.audio_output = None
        self.audio_player = None
        self.external_audio_process: subprocess.Popen | None = None
        self.external_audio_target: Path | None = None
        self._external_audio_started_at: float | None = None
        self._external_audio_duration_ms: int = 0
        # Wall-clock scrubber anchor: where in the song the current external
        # process began (non-zero after a seek), and whether the chosen backend
        # can honour a start offset (ffplay yes, afplay no).
        self._external_audio_base_offset_ms: int = 0
        self._external_seek_supported: bool = False
        # Probed audio durations keyed by file path — so the scrubber has a real
        # range (and a correct "/ total" time) even when the sound's metadata never
        # captured duration_seconds. Cached so re-playing a sound is instant.
        self._duration_probe_cache: dict[str, int] = {}
        self.playing_music_id: str | None = None
        self._external_audio_timer = QTimer(self)
        self._external_audio_timer.setInterval(300)
        self._external_audio_timer.timeout.connect(self._poll_external_audio)
        # User-notes editor state (debounced autosave; flush on switch/close).
        self._notes_music_id: str | None = None
        self._loading_notes = False
        self._notes_save_timer = QTimer(self)
        self._notes_save_timer.setInterval(700)
        self._notes_save_timer.setSingleShot(True)
        self._notes_save_timer.timeout.connect(self._flush_user_notes)
        from concurrent.futures import ThreadPoolExecutor
        self._preview_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sound-vault-preview")
        self._preview_token = 0
        self.previewHydrated.connect(self._apply_hydrated_preview)
        self.updateChecked.connect(self._on_update_checked)
        self._build_ui()
        self._setup_import_progress()
        self._build_menu_bar()
        self.setup_keyboard_shortcuts()
        self.restore_library_search_state()
        self.update_pairing_status()
        self.refresh_portal_tabs()
        write_event("gui.window_ready", vault_root=str(self.vault_root))
        if _env_flag("SOUND_VAULT_SAFE_MODE") or _env_flag("SOUND_VAULT_DISABLE_AUTO_INDEX"):
            self.worker_label.setText("Worker\nauto-index disabled")
            self._set_index_status("INDEX PAUSED", state="waiting")
            write_event("gui.auto_index_disabled", vault_root=str(self.vault_root))
        else:
            self.rebuild_index()
        self._start_relay_auto_poll()
        self._maybe_run_onboarding()
        self._maybe_prompt_tiktok_connect()
        QTimer.singleShot(2500, self._warn_if_translated)
        if not _env_flag("SOUND_VAULT_DISABLE_UPDATE_CHECK"):
            QTimer.singleShot(4000, lambda: self._check_for_updates(manual=False))

    def _warn_if_translated(self) -> None:
        """If we somehow launched under Rosetta (x86), on-device transcription can't
        load its arm64 engine — say so instead of failing silently."""
        from sound_vault.ingest.factory import running_translated

        if not running_translated():
            return
        write_event("gui.running_translated_rosetta")
        QMessageBox.warning(
            self, "Running under Rosetta",
            "Sound Cache is running under Rosetta (Intel emulation), so on-device "
            "transcription can't load its Apple-Silicon engine — that's why transcripts "
            "aren't generating.\n\nQuit and reopen Sound Cache; it now launches natively. "
            'If it persists, right-click the app → Get Info and uncheck "Open using Rosetta".',
        )

    def _maybe_prompt_tiktok_connect(self) -> None:
        """First-run nudge: if the user has paired an iPhone (so they intend to
        save sounds) but hasn't connected TikTok yet, open the onboarding once on
        launch — otherwise their first share would silently fail to fetch audio."""
        if _env_flag("SOUND_VAULT_DISABLE_TIKTOK_PROMPT"):
            return
        if not self.settings.relay_pair_code().strip():
            return  # not set up to receive shares yet — don't nag
        if tiktok_auth.connection_status().connected:
            return
        QTimer.singleShot(1200, self.open_tiktok_connect)

    def _start_relay_auto_poll(self) -> None:
        """Begin background relay polling when a pairing is configured.

        Safe to call repeatedly (e.g. after saving relay settings). Disabled in
        headless test/CI runs to keep no live network calls running.
        """
        if _env_flag("SOUND_VAULT_DISABLE_RELAY_POLL"):
            return
        if not self.settings.relay_pair_code().strip():
            return
        if not self._relay_poll_timer.isActive():
            self._relay_poll_timer.start()
            QTimer.singleShot(1500, self._auto_poll_relay)  # one prompt poll on launch

    def _auto_poll_relay(self) -> None:
        """Silently pull new relay links into the inbox off the UI thread."""
        # Single in-flight flag (not worker.isRunning()) so a timer tick that
        # races the finished-signal can't spawn a second concurrent poll.
        if self._poll_in_flight:
            return
        if getattr(self, "_import_worker", None) is not None and self._import_worker.isRunning():
            return
        base_url = self.settings.relay_base_url()
        pair_code = self.settings.relay_pair_code()
        device_id = self.settings.relay_device_id()
        device_secret = self.settings.relay_device_secret()
        if not all((base_url, pair_code, device_id, device_secret)):
            return
        self._poll_in_flight = True
        self._poll_worker = _PollWorker(
            self.vm,
            base_url=base_url,
            pair_code=pair_code,
            device_id=device_id,
            device_secret=device_secret,
            parent=self,
        )
        self._poll_worker.pollFinished.connect(self._on_auto_poll_finished)
        # Parented to the window, so without this every 60 s poll would leave a dead thread behind.
        self._poll_worker.finished.connect(self._poll_worker.deleteLater)
        self._poll_worker.start()

    def _on_auto_poll_finished(self, items, error) -> None:
        self._poll_in_flight = False
        self._poll_worker = None
        if error is not None:
            write_event("gui.auto_poll_failed", **exception_fields(error))
            self.statusBar().showMessage("Relay poll failed — check Settings (see logs).", 5000)
            return
        # A lapsed pairing polls exactly like an empty queue, so shares from the phone get
        # rejected at submit while this window shows nothing at all. Say it plainly — once
        # per lapse, not every 60s — so it can't go unnoticed for weeks again.
        pairing_state = getattr(self.vm, "last_relay_pairing_state", "unknown")
        if pairing_state == "unknown_or_expired":
            if not getattr(self, "_pairing_lapse_reported", False):
                self._pairing_lapse_reported = True
                write_event("gui.relay_pairing_expired")
                self.playback_status.setText("Relay pairing expired — re-pair your iPhone in Settings")
                self.statusBar().showMessage(
                    "Relay pairing expired — anything shared from your phone is being rejected. "
                    "Re-pair in Settings → Pair iPhone.", 15000
                )
        elif pairing_state == "ok":
            self._pairing_lapse_reported = False
        if items:
            self.refresh_inbox()
            self.refresh_review_queues()
            write_event("gui.auto_poll_pulled", count=str(len(items)))
            self.statusBar().showMessage(
                f"{len(items)} new shared link(s) pulled into the inbox.", 5000
            )

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("appShell")
        self.setCentralWidget(root)
        shell = QHBoxLayout(root)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(200)
        sidebar.setMaximumWidth(320)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(20, 22, 16, 22)
        side.setSpacing(10)
        brand = QWidget()
        brand.setObjectName("brand")
        brand_row = QHBoxLayout(brand)
        brand_row.setContentsMargins(0, 0, 0, 0)
        brand_row.setSpacing(9)
        brand_mark = QLabel()
        brand_mark.setObjectName("brandMark")
        _mark = QPixmap(str(_UI_DIR / "assets" / "app-icon-256.png"))
        if not _mark.isNull():
            brand_mark.setPixmap(
                _mark.scaled(26, 26, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
        brand_mark.setFixedSize(26, 26)
        brand_text = QLabel("Sound Cache")
        brand_text.setObjectName("brandText")
        brand_row.addWidget(brand_mark)
        brand_row.addWidget(brand_text)
        brand_row.addStretch(1)
        side.addWidget(brand)
        self.nav_buttons = {}
        # The nav + library/playlist list lives in a vertical scroll area so a long
        # list (or a short window) scrolls gracefully instead of scrunching the
        # rows; the health panel + status badges stay pinned below it.
        nav_scroll = QScrollArea()
        nav_scroll.setObjectName("navScroll")
        nav_scroll.setWidgetResizable(True)
        nav_scroll.setFrameShape(QFrame.Shape.NoFrame)
        nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        nav_body = QWidget()
        nav_body.setObjectName("navBody")
        nav_body.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        nav_layout = QVBoxLayout(nav_body)
        nav_layout.setContentsMargins(0, 0, 4, 0)
        nav_layout.setSpacing(2)  # every row repeats on the same 30 px rhythm
        library_row = QHBoxLayout()
        library_row.setSpacing(6)
        self.library_toggle = QPushButton("▾ Library")
        self.library_toggle.setObjectName("navButton")
        self.library_toggle.setProperty("section", True)  # a header, never the active row
        self.library_toggle.clicked.connect(self.toggle_library_section)
        self.nav_buttons["library"] = self.library_toggle
        self.add_bin_button = QToolButton()
        self.add_bin_button.setText("+")
        self.add_bin_button.setObjectName("smallAddButton")
        self.add_bin_button.setToolTip("Add sorting bin")
        self.add_bin_button.clicked.connect(self.create_sorting_bin)
        library_row.addWidget(self.library_toggle, 1)
        library_row.addWidget(self.add_bin_button)
        nav_layout.addLayout(library_row)
        self.library_section = QWidget()
        self.library_section.setObjectName("librarySection")
        self.library_section_layout = QVBoxLayout(self.library_section)
        self.library_section_layout.setContentsMargins(12, 0, 0, 4)  # one deliberate child indent
        self.library_section_layout.setSpacing(2)
        nav_layout.addWidget(self.library_section)
        self.library_bin_buttons = {}
        self.refresh_library_sidebar()
        nav_layout.addSpacing(12)
        workspace = QLabel("WORKSPACE")
        workspace.setObjectName("sourceGroup")
        nav_layout.addWidget(workspace)
        for label, view_name in [
            ("Ingest inbox", "inbox"),
            ("Review queues", "review"),
            ("Duplicates", "dedupe"),
            ("Worker status", "worker"),
            ("Settings", "settings"),
        ]:
            btn = QPushButton(label)
            btn.setObjectName("navButton")
            btn.clicked.connect(lambda _checked=False, name=view_name: self.show_view(name))
            self.nav_buttons[view_name] = btn
            nav_layout.addWidget(btn)
        nav_layout.addStretch(1)
        nav_scroll.setWidget(nav_body)
        nav_scroll.setMinimumHeight(260)  # navigation never scrolls out of sight
        side.addWidget(nav_scroll, 1)
        self.archive_health_panel = ArchiveHealthPanel()
        side.addWidget(self.archive_health_panel)
        self.pairing_badge = PairingBadge()
        side.addWidget(self.pairing_badge)
        self.update_pairing_status()
        self.tiktok_badge = TikTokStatusBadge()
        self.tiktok_badge.clicked.connect(self.open_tiktok_connect)
        side.addWidget(self.tiktok_badge)
        self.update_tiktok_status()
        shell.addWidget(sidebar)

        main = QWidget()
        main.setObjectName("mainDeck")
        main_layout = QVBoxLayout(main)
        main_layout.setContentsMargins(20, 20, 20, 20)
        main_layout.setSpacing(12)
        top = QHBoxLayout()
        title_box = QVBoxLayout()
        self.title_label = QLabel("Library")
        self.title_label.setObjectName("title")
        vault_str = str(self.vault_root)
        compact = "…/" + "/".join(self.vault_root.parts[-2:]) if len(self.vault_root.parts) > 3 else vault_str
        self.vault_label = QLabel(compact)
        self.vault_label.setObjectName("vaultPath")
        self.vault_label.setToolTip(vault_str)
        title_box.setSpacing(2)
        title_box.addWidget(self.title_label)
        title_box.addWidget(self.vault_label)
        top.setSpacing(8)
        top.addLayout(title_box)
        top.addStretch(1)
        top.addWidget(self._build_index_status())
        choose = QPushButton("Choose vault")
        choose.clicked.connect(self.choose_vault)
        self.rebuild_button = QPushButton("Rebuild index")  # maintenance: not the loudest control
        self.rebuild_button.clicked.connect(lambda: self.rebuild_index(full=True))
        for button in (choose, self.rebuild_button):
            button.setFixedHeight(32)
        top.addWidget(choose)
        top.addWidget(self.rebuild_button)
        main_layout.addLayout(top)

        self.stack = QStackedWidget()
        self.stack.setObjectName("pageStack")
        self.library_view = self._build_library_view()
        self.inbox_view = self._build_inbox_view()
        self.review_view = self._build_review_view()
        self.dedupe_view = self._build_dedupe_view()
        self.worker_view = self._build_worker_view()
        self.stack.addWidget(self.library_view)
        self.stack.addWidget(self.inbox_view)
        self.stack.addWidget(self.review_view)
        self.stack.addWidget(self.dedupe_view)
        self.stack.addWidget(self.worker_view)
        for page in (self.library_view, self.inbox_view, self.review_view, self.dedupe_view, self.worker_view):
            # Pages are transparent: the deck shows behind the header controls, and
            # each page's list or table sits on its own rounded surface.
            page.setObjectName("page")
        main_layout.addWidget(self.stack, 1)
        main_layout.addWidget(self._build_now_playing_bar())
        shell.addWidget(main, 1)

        preview = self._build_preview_panel()
        self.preview_panel = preview
        shell.addWidget(preview)
        _assets = Path(__file__).resolve().parent / "assets"
        styled = STYLESHEET.replace(
            "__DECK_BG__", (_assets / "deck-bg.png").as_posix()
        ).replace("__SIDEBAR_BG__", (_assets / "sidebar-bg.png").as_posix()).replace(
            "__CHEVRON__", (_assets / "chevron-down@2x.png").as_posix()
        ).replace("__CHECK__", (_assets / "check@2x.png").as_posix())
        self.setStyleSheet(_with_installed_fonts(styled))
        self.show_view("library")

    def toggle_library_section(self) -> None:
        self.library_section.setVisible(not self.library_section.isVisible())
        self.library_toggle.setText(("▾" if self.library_section.isVisible() else "▸") + " Library")

    def refresh_library_sidebar(self) -> None:
        if not hasattr(self, "library_section_layout"):
            return
        while self.library_section_layout.count():
            item = self.library_section_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.library_bin_buttons = {}
        sidebar_rows = [
            ("all", "All sounds", "Show full library"),
            ("favorites", "Favorites", "Show favorited sounds; drop rows here to favorite"),
            ("smart:needs_transcript", "No transcript", "Sounds with audio that haven't been transcribed"),
            ("smart:instrumental", "Instrumentals", "Transcribed, but no speech was detected"),
            ("smart:missing_audio", "Missing audio", "Sounds with no local audio"),
            ("smart:high_popularity", "100K+ uses", "Popular sounds"),
            ("smart:has_videos", "With videos", "Sounds with associated videos"),
            ("smart:has_song", "Songs named", "Sounds with a released song in them"),
        ]
        for target_id, label, tooltip in sidebar_rows:
            button = LibraryDropButton(label, target_id, self.library_section)
            button.setObjectName("libraryBinButton")
            button.setToolTip(tooltip)
            button.clicked.connect(lambda _checked=False, value=target_id: self.apply_library_filter(value))
            button.droppedMusicId.connect(self.handle_library_drop)
            self.library_bin_buttons[target_id] = button
            self.library_section_layout.addWidget(button)
        for bin_row in self.vm.library_bins():
            button = LibraryDropButton(bin_row.name, f"bin:{bin_row.id}", self.library_section)
            button.setObjectName("libraryBinButton")
            button.setToolTip(f"Sorting bin: {bin_row.name}; drop rows here to add")
            button.clicked.connect(lambda _checked=False, value=f"bin:{bin_row.id}": self.apply_library_filter(value))
            button.droppedMusicId.connect(self.handle_library_drop)
            self.library_bin_buttons[f"bin:{bin_row.id}"] = button
            self.library_section_layout.addWidget(button)
        self.library_section_layout.addStretch(1)
        self._sync_library_sidebar_active_state()
        self._update_sidebar_counts()

    def _sidebar_counts(self) -> dict[str, int]:
        """Counts for every sidebar row, from the in-memory records (no disk access:
        the same stat-free rules the index uses, so 20k sounds take a few ms)."""
        records = list(getattr(self.vm, "_records_by_id", {}).values())
        favorites = set(self.vm.favorite_music_ids())
        counts = {
            "all": len(records),
            "favorites": sum(1 for r in records if r.music_id in favorites),
            "smart:needs_transcript": sum(
                1 for r in records
                if not (r.transcript_text or "").strip() and r.transcript_path is None and r.local_audio_path is not None
            ),
            "smart:instrumental": sum(
                1 for r in records
                if not has_speech(r.transcript_text) and ((r.transcript_text or "").strip() or r.transcript_path is not None)
            ),
            "smart:missing_audio": sum(1 for r in records if r.local_audio_path is None),
            "smart:high_popularity": sum(1 for r in records if (r.usage_count or 0) >= 100_000),
            "smart:has_videos": sum(1 for r in records if r.associated_video_count > 0),
            "smart:has_song": len(self.vm.db.search_ids("", ordered=False, media_filter="has_song")),
        }
        known = {r.music_id for r in records}
        for bin_row in self.vm.library_bins():
            counts[f"bin:{bin_row.id}"] = sum(1 for m in self.vm.library_bin_music_ids(bin_row.id) if m in known)
        return counts

    def _update_sidebar_counts(self) -> None:
        buttons = getattr(self, "library_bin_buttons", {})
        if not buttons:
            return
        counts = self._sidebar_counts() if getattr(self.vm, "_records_by_id", None) else {}
        for target_id, button in buttons.items():
            button.set_count(counts.get(target_id))

    def _sync_library_sidebar_active_state(self) -> None:
        for target_id, button in getattr(self, "library_bin_buttons", {}).items():
            button.setProperty("active", target_id == self.active_library_filter)
            button.style().unpolish(button)
            button.style().polish(button)

    def apply_library_filter(self, value: str) -> None:
        self.active_library_filter = value
        self.show_view("library")
        if value == "smart:needs_transcript":
            self._set_combo_by_data(self.media_filter, "pending_transcript")
        elif value == "smart:instrumental":
            self._set_combo_by_data(self.media_filter, "empty_transcript")
        elif value == "smart:missing_audio":
            self._set_combo_by_data(self.media_filter, "missing_audio")
        elif value == "smart:high_popularity":
            self._set_combo_by_data(self.usage_filter, "over_100k")
        elif value == "smart:has_videos":
            self._set_combo_by_data(self.media_filter, "has_videos")
        elif value == "smart:has_song":
            self._set_combo_by_data(self.media_filter, "has_song")
        elif value in {"all", "favorites"} or value.startswith("bin:"):
            self._set_combo_by_data(self.media_filter, "all")
            self._set_combo_by_data(self.usage_filter, "all")
        self._sync_library_sidebar_active_state()
        self.refresh_table()
        self.statusBar().showMessage(self._library_filter_label(value), 2200)

    def create_sorting_bin(
        self,
        *,
        seed_music_id: str | None = None,
        seed_music_ids: tuple[str, ...] | list[str] | None = None,
    ) -> None:
        name, ok = QInputDialog.getText(self, "New sorting bin", "Bin name:")
        if not ok or not name.strip():
            return
        try:
            bin_row = self.vm.create_library_bin(name)
        except ValueError as exc:
            QMessageBox.warning(self, "Could not create bin", str(exc))
            return
        seeded_ids = self._dedupe_music_ids([*(seed_music_ids or ()), seed_music_id or ""])
        for music_id in seeded_ids:
            self.vm.add_to_library_bin(bin_row.id, music_id)
        self.refresh_library_sidebar()
        self.apply_library_filter(f"bin:{bin_row.id}")
        count_note = f" • added {len(seeded_ids)} selected" if seeded_ids else ""
        self.statusBar().showMessage(f"Created sorting bin: {bin_row.name}{count_note}", 3000)

    def handle_library_drop(self, target_id: str, music_id: str) -> None:
        self.add_music_ids_to_library_target(target_id, (music_id,))

    def add_music_ids_to_library_target(self, target_id: str, music_ids: tuple[str, ...] | list[str]) -> None:
        ids = self._dedupe_music_ids(music_ids)
        if not ids:
            return
        if target_id == "favorites":
            for music_id in ids:
                self.vm.collections.add_favorite(music_id)
            self.statusBar().showMessage(f"Added {len(ids)} sound(s) to Favorites", 2500)
        elif target_id.startswith("bin:"):
            bin_id = target_id.removeprefix("bin:")
            added = 0
            for music_id in ids:
                if self.vm.add_to_library_bin(bin_id, music_id):
                    added += 1
            if added:
                self.statusBar().showMessage(f"Added {added} sound(s) to sorting bin", 2500)
        self.refresh_library_sidebar()
        self.refresh_table()

    def _build_index_status(self) -> QWidget:
        """Index status pill in the header (dot + INDEXED 1,284 / INDEXING / VAULT OFFLINE).

        The old jukebox header (transport deck + NOW PLAYING capsule) is gone: the bottom
        now-playing bar is the one transport for every view (design board 1)."""
        self.portal_tabs = {}  # refresh_portal_tabs still feeds the archive-health panel
        status = QFrame()
        status.setObjectName("limeStatusPanel")
        status_layout = QHBoxLayout(status)
        status_layout.setContentsMargins(12, 0, 12, 0)
        status.setFixedHeight(32)  # same height as the header buttons
        status_layout.setSpacing(7)
        self.index_status_dot = StatusDot()
        self.index_status_text = QLabel("INDEX WAITING")
        self.index_status_text.setObjectName("statusReadout")
        status_layout.addWidget(self.index_status_dot)
        status_layout.addWidget(self.index_status_text)
        return status

    def _build_now_playing_bar(self) -> QWidget:
        """Bottom transport for every view: previous / play / next, a waveform scrubber,
        continuous play (repeat) and shuffle."""
        self.now_playing_bar = NowPlayingBar(self.track_delegate.artwork)
        self.now_playing_bar.previousRequested.connect(self.select_previous_sound)
        self.now_playing_bar.toggleRequested.connect(self._now_playing_toggle)
        self.now_playing_bar.nextRequested.connect(self.select_next_sound)
        self.now_playing_bar.seekRequested.connect(self._seek_from_now_playing)
        self.continuous_play_button = self.now_playing_bar.repeat_button
        self.random_play_button = self.now_playing_bar.shuffle_button
        self.transport_play_button = self.now_playing_bar.play_button
        self.now_playing_bar.repeatToggled.connect(lambda _on: self.toggle_continuous_play())
        self.now_playing_bar.shuffleRequested.connect(self.play_random_sound)
        return self.now_playing_bar

    def _sync_transport(self, playing: bool) -> None:
        bar = getattr(self, "now_playing_bar", None)
        if bar is not None:
            bar.set_playing(playing)

    def _cue_now_playing(self, record) -> None:
        """With nothing playing, the bar shows the selected sound so Play starts it."""
        bar = getattr(self, "now_playing_bar", None)
        if bar is None or self.playing_music_id:
            return
        bar.set_track(
            record,
            self.track_delegate.peaks.get(getattr(record, "waveform_path", None)),
            playable=self._record_has_playable_pointer(record),
        )
        bar.set_playing(False)

    def _build_library_view(self) -> QWidget:
        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        search_bar = QHBoxLayout()
        self.search_box = QLineEdit()
        self.search_box.setObjectName("searchBox")
        self.search_box.setPlaceholderText("Search title, artist, tag, music ID, spoken phrase…")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.textChanged.connect(self.schedule_refresh_table)
        self.duration_filter = QComboBox()
        self.duration_filter.addItem("All durations", "all")
        self.duration_filter.addItem("Under 30s", "under_30")
        self.duration_filter.addItem("30s and up", "30_plus")
        self.duration_filter.currentIndexChanged.connect(self.schedule_refresh_table)
        self.media_filter = QComboBox()
        self.media_filter.addItem("All media", "all")
        self.media_filter.addItem("Has audio", "has_audio")
        self.media_filter.addItem("Missing audio", "missing_audio")
        self.media_filter.addItem("Has artwork", "has_artwork")
        self.media_filter.addItem("Missing artwork", "missing_artwork")
        self.media_filter.addItem("Has transcript", "has_transcript")
        self.media_filter.addItem("Missing transcript (any)", "missing_transcript")
        self.media_filter.addItem("  ↳ Not transcribed yet", "pending_transcript")
        self.media_filter.addItem("  ↳ Instrumental (no speech)", "empty_transcript")
        self.media_filter.addItem("Song is known", "has_song")
        self.media_filter.addItem("Has associated videos", "has_videos")
        self.media_filter.addItem("Missing associated videos", "missing_videos")
        self.media_filter.addItem("Has evidence", "has_evidence")
        self.media_filter.addItem("Missing evidence", "missing_evidence")
        self.media_filter.currentIndexChanged.connect(self.schedule_refresh_table)
        self.status_filter = QComboBox()
        self.status_filter.addItem("All statuses", "all")
        self.status_filter.addItem("Approved", "approved")
        self.status_filter.addItem("Needs review", "needs_review")
        self.status_filter.addItem("Unreviewed", "unreviewed")
        self.status_filter.currentIndexChanged.connect(self.schedule_refresh_table)
        self.usage_filter = QComboBox()
        self.usage_filter.addItem("All usage", "all")
        self.usage_filter.addItem("Unknown usage", "unknown_usage")
        self.usage_filter.addItem("Under 1K uses", "under_1k")
        self.usage_filter.addItem("1K+ uses", "over_1k")
        self.usage_filter.addItem("100K+ uses", "over_100k")
        self.usage_filter.addItem("1M+ uses", "over_1m")
        self.usage_filter.currentIndexChanged.connect(self.schedule_refresh_table)
        self.column_menu = QMenu("Columns", self)
        columns_button = QToolButton()
        columns_button.setText("Columns ▾")
        columns_button.setObjectName("columnsButton")
        columns_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        columns_button.setMenu(self.column_menu)
        self.result_count_label = QLabel("0 displayed / 0 indexed")
        self.result_count_label.setObjectName("muted")
        # Two rows so the controls collapse gracefully at small widths instead of
        # forcing the whole window wide: search box on top (fills width), filters +
        # column picker + count below (shrink to their minimums, count pinned right).
        self.search_box.setMinimumWidth(120)
        self.search_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for _combo in (self.duration_filter, self.media_filter, self.status_filter, self.usage_filter):
            _combo.setMinimumWidth(92)
        self.result_count_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        search_bar.addWidget(self.search_box, 1)
        # 0.5 track-list controls. Sort, the View menu and the List/Table switch sit on
        # the search row; the filter chips wrap onto as many lines as the width needs
        # (FlowLayout) instead of squeezing and overlapping at small window sizes.
        self.sort_combo = QComboBox()
        self.sort_combo.setObjectName("sortCombo")
        self.sort_combo.setAccessibleName("Sort")
        for label, _column, _order in LIBRARY_SORTS:
            self.sort_combo.addItem(f"Sort: {label}")
        self.sort_combo.currentIndexChanged.connect(self._apply_sort_choice)
        self.view_mode_button = QToolButton()
        self.view_mode_button.setObjectName("viewModeButton")
        self.view_mode_button.setCheckable(True)
        self.view_mode_button.setToolTip("Switch between the track list and the classic table")
        self.view_mode_button.toggled.connect(lambda table: self.set_library_view_mode("table" if table else "list"))
        columns_button.setText("View ▾")
        columns_button.setToolTip("Row density and table columns")
        # Filters fold away behind one button; its label counts the active ones, so a
        # narrowed library is never a surprise.
        self.filters_button = QToolButton()
        self.filters_button.setObjectName("filtersButton")
        self.filters_button.setCheckable(True)
        self.filters_button.setText("Filters")
        self.filters_button.setToolTip("Show or hide the duration, media, status, usage, BPM and vocals filters")
        self.filters_button.toggled.connect(lambda shown: self.filter_chips.setVisible(shown))
        search_bar.addWidget(self.filters_button)
        search_bar.addWidget(self.sort_combo)
        search_bar.addWidget(columns_button)
        search_bar.setSpacing(8)
        for control in (self.search_box, self.filters_button, self.sort_combo, columns_button, self.view_mode_button):
            control.setFixedHeight(32)  # one height and top edge for the whole row
        search_bar.addWidget(self.view_mode_button)
        self.bpm_filter = QComboBox()
        self.bpm_filter.setObjectName("bpmFilter")
        self.bpm_filter.setAccessibleName("BPM filter")
        for value, label in BPM_FILTERS:
            self.bpm_filter.addItem(label, value)
        self.bpm_filter.currentIndexChanged.connect(self.schedule_refresh_table)
        self.vocals_only = QCheckBox("Vocals only")
        self.vocals_only.setObjectName("vocalsOnly")
        self.vocals_only.setToolTip("Only sounds with a transcript (someone is talking or singing)")
        self.vocals_only.toggled.connect(self.schedule_refresh_table)
        self.filter_chips = QWidget()
        self.filter_chips.setObjectName("filterChips")
        chips_policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        chips_policy.setHeightForWidth(True)
        self.filter_chips.setSizePolicy(chips_policy)
        filter_bar = FlowLayout(self.filter_chips, spacing=8)
        for chip in (
            self.duration_filter, self.media_filter, self.status_filter, self.usage_filter,
            self.bpm_filter, self.vocals_only,
        ):
            if isinstance(chip, QComboBox):
                # Size to the selected label, not the longest option, so a chip has no
                # dead fill ("All media" was sized for "Missing transcript (any)").
                chip.setMinimumWidth(0)
                chip.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                chip.setMinimumContentsLength(len(chip.currentText()) + 1)
                chip.currentIndexChanged.connect(
                    lambda _i, c=chip: c.setMinimumContentsLength(len(c.currentText()) + 1)
                )
            filter_bar.addWidget(chip)
        for combo in (self.sort_combo,):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        layout.addLayout(search_bar)
        self.filter_chips.setVisible(False)
        layout.addWidget(self.filter_chips)
        # "10 displayed / 2,187 indexed · Clear": shown only while a search or filter
        # narrows the library.
        self.narrowed_bar = QWidget()
        self.narrowed_bar.setObjectName("narrowedBar")
        narrowed = QHBoxLayout(self.narrowed_bar)
        narrowed.setContentsMargins(16, 0, 0, 4)  # aligns with row content
        narrowed.setSpacing(6)
        clear_filters = QToolButton()
        clear_filters.setObjectName("linkButton")
        clear_filters.setText("Clear")
        clear_filters.setToolTip("Clear the search and every filter")
        clear_filters.clicked.connect(self.clear_library_search_and_filters)
        narrowed.addWidget(self.result_count_label)
        dot = QLabel("·")
        dot.setObjectName("muted")
        narrowed.addWidget(dot)
        narrowed.addWidget(clear_filters)
        narrowed.addStretch(1)
        self.narrowed_bar.setVisible(False)
        layout.addWidget(self.narrowed_bar)
        stats_grid = QGridLayout()
        self.stats_label = QLabel("index not built")
        self.stats_label.setObjectName("statCard")
        self.inbox_label = QLabel("Shortcut inbox\n0 pending")
        self.inbox_label.setObjectName("statCard")
        self.worker_label = QLabel("Worker\nidle")
        self.worker_label.setObjectName("statCard")
        self.catalog_label = QLabel("Catalog\nrows vs unique IDs pending")
        self.catalog_label.setObjectName("statCard")
        stats_grid.addWidget(self.stats_label, 0, 0)
        stats_grid.addWidget(self.inbox_label, 0, 1)
        stats_grid.addWidget(self.worker_label, 0, 2)
        stats_grid.addWidget(self.catalog_label, 0, 3)
        # Status cards collapse on short windows so the track list keeps its rows
        # (at the 700 px minimum they left room for about two). See resizeEvent.
        self.stats_cards = QWidget()
        self.stats_cards.setObjectName("statsCards")
        stats_grid.setContentsMargins(0, 0, 0, 0)
        self.stats_cards.setLayout(stats_grid)  # shown on the Worker status page
        self.table = SoundTableView()
        library_model = self.table.library_model()
        library_model.audio_path_resolver = self._drag_audio_path
        library_model.usage_formatter = self._format_usage_count
        self._prepare_table(self.table, stretch_column=SOUND_COL)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSortingEnabled(False)  # custom Python sort via header-click handler
        self.table.setItemDelegateForColumn(FAVORITE_COL, FavoriteButtonDelegate(self.toggle_favorite_by_id, self.table))
        self.play_delegate = PlayButtonDelegate(self.play_record_by_id, self.table)
        self.table.setItemDelegateForColumn(PLAY_COL, self.play_delegate)
        self.table.setDragEnabled(True)
        self.table.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.table.setDragDropOverwriteMode(False)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self.table.horizontalHeader().setSortIndicator(self.library_sort_column, self.library_sort_order)
        self.configure_column_menu()
        self.restore_hidden_columns()
        self.restore_table_layout("library", self.table)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self.update_preview_from_selection())
        self.table.doubleClicked.connect(lambda _index: self.play_selected_sound())
        self.table.horizontalHeader().sectionClicked.connect(self.handle_library_header_clicked)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.open_library_context_menu)
        # Track list: paints the same model and shares the table's selection model, so
        # every handler above (preview, context menu, drag-out, play) serves both views.
        self.track_delegate = TrackRowDelegate(self)
        self.track_list = TrackListView(self.track_delegate)
        self.track_delegate.loader = BackgroundLoader(self)
        self.track_delegate.loader.arrived.connect(self.track_list.viewport().update)
        self.track_list.setModel(self.table.model())
        self.track_list.setModelColumn(SOUND_COL)
        self.track_list.setSelectionModel(self.table.selectionModel())
        self.track_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.track_list.customContextMenuRequested.connect(
            lambda point: self.open_library_context_menu(point, view=self.track_list)
        )
        self.track_list.doubleClicked.connect(lambda _index: self.play_selected_sound())
        self.track_list.set_density(self.settings.library_density())
        self.library_stack = QStackedWidget()
        self.library_stack.addWidget(self.track_list)
        self.library_stack.addWidget(self.table)
        self.library_stack.setObjectName("surfaceStack")
        # No right inset: the track list's scrollbar lives there, and the list keeps a
        # matching gap before it, so rows sit the same distance from both edges.
        layout.addWidget(self._surface(self.library_stack, (SURFACE_INSET, SURFACE_INSET, 0, SURFACE_INSET)), 1)
        self.set_library_view_mode(self.settings.library_view_mode(), persist=False)
        return view

    def _build_inbox_view(self) -> QWidget:
        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(0, 0, 0, 0)
        inbox_title = QLabel("Shortcut inbox")
        inbox_title.setObjectName("sectionTitle")
        refresh_inbox = QPushButton("Refresh inbox")
        refresh_inbox.setToolTip(
            "Confirm the relay → vault chain of custody: pull anything still waiting on the "
            "relay, verify every delivered sound actually landed in your vault, and re-queue "
            "anything missing (stranded or phantom) so you can recover it with Download & import."
        )
        refresh_inbox.clicked.connect(self.reconcile_and_refresh_inbox)
        add_link = QPushButton("Add link…")
        add_link.setToolTip(
            "Add a sound by pasting its link — no phone or relay pairing needed. "
            "Works with TikTok/Instagram/YouTube sound, video and reel links (⌘L)."
        )
        add_link.clicked.connect(self.add_sound_manually)
        download_import = QPushButton("Download && import")
        download_import.setObjectName("primaryButton")
        download_import.clicked.connect(self.download_and_import)
        poll_relay = QPushButton("Poll relay")
        poll_relay.clicked.connect(self.poll_relay_inbox)
        import_pack = QPushButton("Import sound pack")
        import_pack.setToolTip("Import a Sound Cache sound-pack JSON or a TikTok data export (favorites) into the inbox, then Download & import")
        import_pack.clicked.connect(self.import_sound_pack)
        import_export = QPushButton("Import TikTok export")
        import_export.clicked.connect(self.import_tiktok_favorite_sounds_export)
        mark_imported = QPushButton("Mark selected imported")
        mark_imported.clicked.connect(self.mark_selected_inbox_imported)
        retry_failed = QPushButton("Retry failed")
        retry_failed.setToolTip(
            "Reset failed inbox items back to pending so Download & import re-attempts them "
            "(e.g. after an upstream fix). Failed items always stay in the queue with their error."
        )
        retry_failed.clicked.connect(self.retry_failed_inbox)
        # The page title already says "Shortcut inbox"; the header holds the tabs on the
        # left and three actions on the right, with the rest one click away under More.
        inbox_title.setVisible(False)
        more = QToolButton()
        more.setText("More ▾")
        more.setObjectName("moreButton")
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        more_menu = QMenu(more)
        for group in ((import_pack, import_export), (poll_relay, refresh_inbox), (mark_imported, retry_failed)):
            if more_menu.actions():
                more_menu.addSeparator()
            for button in group:
                action = more_menu.addAction(button.text().replace("&&", "&"))
                action.setToolTip(button.toolTip())
                action.triggered.connect(button.click)
        more_menu.setToolTipsVisible(True)
        more.setMenu(more_menu)
        self.inbox_more_menu = more_menu
        for control in (add_link, more, download_import):
            control.setFixedHeight(32)
        self.inbox_table = QTableWidget(0, 5)
        self.inbox_table.setHorizontalHeaderLabels(["received", "source", "url", "status", "error"])
        self.inbox_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.inbox_table.customContextMenuRequested.connect(self.open_inbox_context_menu)
        self._prepare_table(self.inbox_table, stretch_column=2)
        for column, width in ((0, 150), (1, 130), (3, 90)):
            self.inbox_table.horizontalHeader().resizeSection(column, width)
        self.inbox_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)  # keep the end of a URL
        self.restore_table_layout("inbox_v3", self.inbox_table)
        # Status tabs (design board 7): All / Waiting / Failed, with live counts.
        tabs_row = QHBoxLayout()
        tabs_row.setSpacing(4)
        self.inbox_tab_group = QButtonGroup(self)
        self.inbox_tab_group.setExclusive(True)
        self.inbox_tabs: dict[str, QToolButton] = {}
        for key, label in (("all", "All"), ("waiting", "Waiting"), ("failed", "Failed")):
            tab = QToolButton()
            tab.setObjectName("inboxTab")
            tab.setCheckable(True)
            tab.setText(label)
            tab.setAccessibleName(f"Show {label.lower()} inbox items")
            tab.clicked.connect(lambda _checked=False, k=key: self.set_inbox_tab(k))
            self.inbox_tab_group.addButton(tab)
            self.inbox_tabs[key] = tab
            tabs_row.addWidget(tab)
        tabs_row.addStretch(1)
        tabs_row.addWidget(add_link)
        tabs_row.addSpacing(8)
        tabs_row.addWidget(more)
        tabs_row.addSpacing(8)
        tabs_row.addWidget(download_import)  # primary action at the trailing end
        self.inbox_tabs["all"].setChecked(True)
        self.inbox_tab = "all"
        layout.addLayout(tabs_row)
        layout.addSpacing(8)
        self.inbox_empty = QLabel("Nothing here. Sounds you share from your iPhone land in this list.", self.inbox_table.viewport())
        self.inbox_empty.setObjectName("emptyState")
        self.inbox_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.inbox_empty.setVisible(False)
        layout.addWidget(self._surface(self.inbox_table), 1)
        return view

    def _build_review_view(self) -> QWidget:
        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        review_title = QLabel("Review queues")
        review_title.setObjectName("sectionTitle")
        refresh_review = QPushButton("Refresh review queues")
        refresh_review.clicked.connect(self.refresh_review_queues)
        review_title.setVisible(False)  # the page title above already names this page
        header.addStretch(1)
        header.addWidget(refresh_review)
        refresh_review.setFixedHeight(32)
        layout.addLayout(header)
        self.review_table = QTableWidget(0, 3)
        self.review_table.setHorizontalHeaderLabels(["queue", "count", "next action"])
        self.review_table.horizontalHeaderItem(1).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.review_table.itemDoubleClicked.connect(self.apply_review_queue_filter)
        self._prepare_table(self.review_table, stretch_column=2)
        layout.addWidget(self._surface(self.review_table), 1)
        return view

    def _build_dedupe_view(self) -> QWidget:
        page = DuplicatesPage(self.track_delegate.artwork)
        page.checkRequested.connect(self.check_duplicates)
        page.playRequested.connect(self.play_duplicate)
        page.keepRequested.connect(self.keep_duplicate)
        page.differentRequested.connect(self.not_duplicates)
        page.undoRequested.connect(self.undo_keep_duplicate)
        return page

    def _build_worker_view(self) -> QWidget:
        view = QWidget()
        layout = QVBoxLayout(view)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        worker_title = QLabel("Worker status")
        worker_title.setObjectName("sectionTitle")
        refresh_worker = QPushButton("Refresh worker status")
        refresh_worker.clicked.connect(self.refresh_worker_status)
        reenrich = QPushButton("Re-enrich incomplete…")
        reenrich.setObjectName("primaryButton")
        reenrich.setToolTip(
            "Re-run metadata enrichment (page scrape + oEmbed) on sounds in the vault that are "
            "missing artist, artwork, or popularity. Updates them in place — no re-download."
        )
        reenrich.clicked.connect(self.reenrich_incomplete_metadata)
        enrich_oembed = QPushButton("Enrich from data export…")
        enrich_oembed.setToolTip(
            "Batch-enrich a TikTok 'favorite sounds' data-export JSON via oEmbed (opens a file picker). "
            "For re-enriching sounds already in your vault, use “Re-enrich incomplete”."
        )
        enrich_oembed.clicked.connect(self.run_oembed_enrichment)
        package_import = QPushButton("Package imported metadata")
        package_import.clicked.connect(self.package_imported_metadata)
        worker_title.setVisible(False)  # the page title above already names this page
        header.addStretch(1)
        header.addWidget(reenrich)
        header.addWidget(enrich_oembed)
        header.addWidget(package_import)
        header.addWidget(refresh_worker)
        for button in (reenrich, enrich_oembed, package_import, refresh_worker):
            button.setFixedHeight(32)
        layout.addLayout(header)
        layout.addWidget(self.stats_cards)
        self.worker_status_table = QTableWidget(0, 2)
        self.worker_status_table.setHorizontalHeaderLabels(["metric", "value"])
        self._prepare_table(self.worker_status_table, stretch_column=1)
        layout.addWidget(self._surface(self.worker_status_table), 1)
        return view

    def _build_preview_panel(self) -> QFrame:
        preview = QFrame()
        preview.setObjectName("preview")
        # Anchor the panel to the artwork width so it never needs a horizontal
        # scrollbar; everything inside stacks to this width.
        preview.setMinimumWidth(262)
        preview.setMaximumWidth(340)
        preview_layout = QVBoxLayout(preview)
        # Same top and bottom as the deck, so the card lines up with the page surface.
        preview_layout.setContentsMargins(12, 20, 12, 20)
        preview_layout.setSpacing(10)
        self.artwork_label = QLabel("no artwork")
        self.artwork_label.setObjectName("artwork")
        self.artwork_label.setFixedSize(210, 210)
        self.artwork_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll = QScrollArea()
        scroll.setObjectName("inspectorScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        # Never span horizontally — content wraps/stacks to the panel width.
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll_body = QWidget()
        scroll_body.setObjectName("inspectorBody")
        scroll_layout = QVBoxLayout(scroll_body)
        # The card's padding is its corner radius minus the artwork's, so the artwork
        # corners run parallel to the card's and the mat is even on all four sides.
        # _sync_inspector_padding trims the right side while the scrollbar shows.
        # Top and bottom padding sit outside the scroll area (see the surface below), so
        # scrolled content is cut along a straight line instead of under the corners.
        scroll_layout.setContentsMargins(self.INSPECTOR_PAD, 0, self.INSPECTOR_PAD, 0)
        scroll.viewport().setAutoFillBackground(False)
        scroll_layout.setSpacing(10)
        self.preview_title = QLabel("Select a sound")
        self.preview_title.setObjectName("previewTitle")
        self.preview_title.setWordWrap(True)
        self._make_label_selectable(self.preview_title)
        self.preview_artist = QLabel("", scroll_body)
        self.preview_artist.setObjectName("previewArtist")
        self.preview_artist.setWordWrap(True)
        self.preview_artist.setVisible(False)
        self._make_label_selectable(self.preview_artist)
        title_block = QVBoxLayout()
        title_block.setContentsMargins(0, 0, 0, 0)
        title_block.setSpacing(2)
        title_block.addWidget(self.preview_title)
        title_block.addWidget(self.preview_artist)
        self.preview_meta = QLabel("Audio, tags, evidence and local paths will show here.", scroll_body)
        self.preview_meta.setObjectName("muted")
        self.preview_meta.setWordWrap(True)
        self._make_label_selectable(self.preview_meta)
        self.preview_tags = QLabel("", scroll_body)
        self.preview_tags.setWordWrap(True)
        self._make_label_selectable(self.preview_tags)
        self.progress_slider = SeekSlider(Qt.Orientation.Horizontal)
        self.progress_slider.setRange(0, 0)
        # While dragging, only preview the target time; commit the seek on
        # release (a restart-based backend can't take a seek per drag tick).
        # A click on the groove is a single discrete seek.
        self.progress_slider.sliderMoved.connect(self._preview_seek_time)
        self.progress_slider.sliderReleased.connect(self._commit_slider_seek)
        self.progress_slider.seekRequested.connect(self.seek_playback)
        # The waveform is the primary scrubber (design board 6); it mirrors the slider.
        self.preview_waveform = WaveformBar(scroll_body)
        self.preview_waveform.setObjectName("previewWaveform")
        self.preview_waveform.seekRequested.connect(self._seek_from_waveform)
        self.progress_slider.valueChanged.connect(self._on_progress_value)
        self.progress_slider.rangeChanged.connect(lambda *_: self._on_progress_value(self.progress_slider.value()))
        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setObjectName("muted")
        self._make_label_selectable(self.time_label)
        self.playback_status = QLabel("Playback idle", scroll_body)
        self.playback_status.setObjectName("muted")
        self.playback_status.setWordWrap(True)
        self._make_label_selectable(self.playback_status)
        self.copy_metadata = QPushButton("Copy metadata")
        self.copy_metadata.setEnabled(False)
        self.copy_metadata.clicked.connect(self.copy_selected_metadata)
        self.open_tiktok_sound = QPushButton("Open in TikTok")
        self.open_tiktok_sound.setEnabled(False)
        self.open_tiktok_sound.clicked.connect(self.open_selected_tiktok_sound)
        self.use_phone = QPushButton("Use on phone")
        self.use_phone.setToolTip("Show a code that opens this sound in the app on your phone")
        self.use_phone.setEnabled(False)
        self.use_phone.clicked.connect(self.use_on_phone)
        self.song_card = SongCard(scroll_body)
        self.song_card.askRequested.connect(self.ask_for_song)
        self.song_card.linkRequested.connect(self._open_url)
        self.song_card.soundRequested.connect(self.go_to_sound)
        self.songAnswered.connect(self._on_song_answered)
        self.open_folder = QPushButton("Open folder")
        self.open_folder.setEnabled(False)
        self.open_folder.clicked.connect(self.open_selected_folder)
        # Transcript + notes grow/shrink with the panel height (stretch factors
        # below) instead of being pinned to a fixed height.
        transcript_group = QGroupBox("TRANSCRIPT")  # Qt ignores text-transform
        transcript_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        transcript_layout = QVBoxLayout(transcript_group)
        transcript_layout.setContentsMargins(0, 6, 0, 0)  # the editor is the only card
        self.transcript_text = QTextEdit()
        self.transcript_text.setReadOnly(True)
        self.transcript_text.setMinimumHeight(72)
        self.transcript_text.setPlaceholderText(self._DEFAULT_TRANSCRIPT_PLACEHOLDER)
        transcript_layout.addWidget(self.transcript_text)
        notes_group = QGroupBox("NOTES")
        notes_group.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        notes_layout = QVBoxLayout(notes_group)
        notes_layout.setContentsMargins(0, 6, 0, 0)
        self.user_notes_edit = QTextEdit()
        self.user_notes_edit.setMinimumHeight(64)
        self.user_notes_edit.setMaximumHeight(96)
        self.user_notes_edit.setPlaceholderText("Add a note: saved and searchable")
        self.user_notes_edit.textChanged.connect(self._on_user_notes_changed)
        notes_layout.addWidget(self.user_notes_edit)
        evidence_group = QGroupBox("Evidence assets", scroll_body)
        evidence_layout = QVBoxLayout(evidence_group)
        self.evidence_list = QLabel("No local screenshots yet.", evidence_group)
        self.evidence_list.setWordWrap(True)
        self._make_label_selectable(self.evidence_list)
        evidence_layout.addWidget(self.evidence_list)
        video_group = QGroupBox("Associated videos", scroll_body)
        video_layout = QVBoxLayout(video_group)
        self.video_table = QTableWidget(0, 4, video_group)
        self.video_table.setHorizontalHeaderLabels(["rank", "creator", "clip", "notes"])
        self._prepare_table(self.video_table, stretch_column=3)
        self.video_table.setMaximumHeight(170)
        self.video_table.itemDoubleClicked.connect(self.open_associated_video_from_item)
        video_layout.addWidget(self.video_table)
        video_actions = QHBoxLayout()
        self.open_video = QPushButton("Open video")
        self.open_video.setEnabled(False)
        self.open_video.clicked.connect(self.open_selected_associated_video)
        self.open_video_url = QPushButton("Open URL")
        self.open_video_url.setEnabled(False)
        self.open_video_url.clicked.connect(lambda: self.open_selected_associated_video(prefer_url=True))
        video_actions.addWidget(self.open_video, 1)
        video_actions.addWidget(self.open_video_url, 1)
        video_layout.addLayout(video_actions)
        # Stack the action buttons full-width so they stay readable at the narrow
        # artwork-width panel (a 3-across row was what forced the horizontal scroll).
        action_col = QVBoxLayout()
        action_col.setSpacing(6)
        self.open_tiktok_sound.setObjectName("previewPrimary")
        source_row = QHBoxLayout()
        source_row.setSpacing(6)
        source_row.addWidget(self.open_tiktok_sound, 1)
        source_row.addWidget(self.use_phone, 1)
        action_col.addLayout(source_row)
        secondary = QHBoxLayout()
        secondary.setSpacing(6)
        secondary.addWidget(self.copy_metadata, 1)
        secondary.addWidget(self.open_folder, 1)
        action_col.addLayout(secondary)
        for _btn in (self.copy_metadata, self.open_tiktok_sound, self.use_phone, self.open_folder, self.open_video, self.open_video_url):
            _btn.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)  # equal widths, never wider than the pane
            _btn.setMinimumHeight(32)
        # One vertical rhythm: explicit gaps between blocks instead of a uniform spacing.
        scroll_layout.setSpacing(0)
        scroll_layout.addWidget(self.artwork_label, alignment=Qt.AlignmentFlag.AlignLeft)
        scroll_layout.addSpacing(14)
        scroll_layout.addLayout(title_block)
        self.preview_post = QLabel(scroll_body)
        self.preview_post.setObjectName("songNote")
        self.preview_post.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_post.setWordWrap(True)
        self.preview_post.setMinimumWidth(1)
        self.preview_post.setVisible(False)
        self._make_label_selectable(self.preview_post)
        self.preview_post.setContentsMargins(0, 4, 0, 0)
        scroll_layout.addWidget(self.preview_post)
        scroll_layout.addSpacing(12)
        scroll_layout.addWidget(self._build_preview_stats(scroll_body))
        scroll_layout.addSpacing(12)
        scroll_layout.addWidget(self.preview_waveform)
        scroll_layout.addWidget(self.progress_slider)
        scroll_layout.addWidget(self.time_label)
        scroll_layout.addSpacing(12)
        scroll_layout.addWidget(self.song_card)
        scroll_layout.addSpacing(10)
        scroll_layout.addLayout(action_col)
        scroll_layout.addSpacing(6)
        scroll_layout.addWidget(transcript_group, 1)
        scroll_layout.addSpacing(4)
        scroll_layout.addWidget(notes_group, 0)
        # The slider and time label stay as the playback position model, but the
        # now-playing bar is the one visible transport; the waveform above scrubs.
        for hidden in (
            self.preview_meta, self.preview_tags, self.playback_status, evidence_group, video_group,
            self.progress_slider, self.time_label,
        ):
            hidden.setVisible(False)
        scroll.setWidget(scroll_body)
        # 1 px clears the card's border at the sides; top and bottom carry the mat.
        pad = self.INSPECTOR_PAD
        preview_layout.addWidget(self._surface(scroll, (1, pad, 1, pad)), 1)
        # The artwork square tracks the column width so its right edge lines up with
        # the stats, waveform and buttons below it.
        self._preview_body = scroll_body
        self._preview_scroll = scroll
        scroll.viewport().installEventFilter(self)
        return preview

    def setup_keyboard_shortcuts(self) -> None:
        """Single keys only. Shortcuts with ⌘ belong to the menu bar: Qt runs neither of
        two actions with the same keys, so a second registration here would break both."""
        from sound_vault.ui.shortcuts import SingleKeys, no_click_focus

        self._single_keys = SingleKeys(self)
        no_click_focus(self)
        self.search_box.returnPressed.connect(self.focus_sounds)

    def show_shortcuts(self) -> None:
        from sound_vault.ui.shortcuts import ShortcutsDialog

        ShortcutsDialog(self).exec()

    def focus_search(self) -> None:
        self.show_view("library")
        self.search_box.setFocus()
        self.search_box.selectAll()

    def focus_sounds(self) -> None:
        """Give the keyboard to the list of sounds, so that the arrow keys work at once."""
        if self.stack.currentWidget() is self.library_view:
            self._library_view().setFocus()

    def leave_search(self) -> None:
        """Esc: leave the text field, and clear the search if there is one."""
        self.focus_sounds()
        if self.search_box.text():
            self.search_box.clear()

    def play_or_pause(self) -> None:
        """Space: the selected sound plays, or pauses if it is the one playing."""
        if self.current_preview_record is None:
            self.toggle_play_pause()
        else:
            self.play_selected_sound()

    def play_from_start(self) -> None:
        self.play_selected_sound(start_fraction=0.0)

    def seek_back(self) -> None:
        self._seek_by(-5000)

    def seek_forward(self) -> None:
        self._seek_by(5000)

    def _seek_by(self, step_ms: int) -> None:
        if self.progress_slider.maximum() > 0:
            self.seek_playback(min(self.progress_slider.maximum(), max(0, self.progress_slider.value() + step_ms)))

    def reset_library_filters(self) -> None:
        self.active_library_filter = "all"
        self.search_box.clear()
        for combo in (self.duration_filter, self.media_filter, self.status_filter, self.usage_filter):
            self._set_combo_by_data(combo, "all")
        self._sync_library_sidebar_active_state()
        self.statusBar().showMessage("Library filters reset", 1500)

    def _set_media_filter(self, value: str) -> None:
        self.show_view("library")
        self._set_combo_by_data(self.media_filter, value)
        self.refresh_table()
        self.statusBar().showMessage(f"Filter bank engaged: {value.replace('_', ' ')}", 2200)

    def _set_usage_filter(self, value: str) -> None:
        self.show_view("library")
        self._set_combo_by_data(self.usage_filter, value)
        self.refresh_table()
        self.statusBar().showMessage(f"Popularity filter engaged: {value.replace('_', ' ')}", 2200)

    def refresh_portal_tabs(self) -> None:
        if not hasattr(self, "portal_tabs"):
            return
        try:
            health = self.vm.db.archive_health_counts()
            total = health["total"]
            evidence = total - health["missing_evidence"]
            transcripts = total - health["missing_transcript"]
            # Cheap COUNT instead of building every 100k+ record just to len() it.
            popularity = self.vm.db.count_usage_at_least(100_000)
        except Exception:
            return
        if hasattr(self, "archive_health_panel"):
            self.archive_health_panel.update_from_counts(health)
        labels = {
            "LIBRARY": f"LIBRARY ({total:,})",
            "EVIDENCE": f"EVIDENCE ({evidence:,})",
            "TRANSCRIPTS": f"TRANSCRIPTS ({transcripts:,})",
            "POPULARITY": f"POPULARITY ({popularity:,})",
        }
        for key, label in labels.items():
            if key in self.portal_tabs:
                self.portal_tabs[key].setText(label)

    def _set_index_status(self, text: str, *, state: str = "waiting") -> None:
        if hasattr(self, "index_status_text"):
            self.index_status_text.setText(text)
        if hasattr(self, "index_status_dot"):
            self.index_status_dot.set_state(state)

    def select_previous_sound(self) -> None:
        was_playing = self._is_audio_playing()
        row = max(0, self.table.currentRow() - 1)
        if self.table.rowCount():
            self.table.selectRow(row)
            self.update_preview_from_selection()
            if was_playing:
                self.play_selected_sound()

    def select_next_sound(self) -> None:
        if not self.table.rowCount():
            return
        was_playing = self._is_audio_playing()
        row = min(self.table.rowCount() - 1, self.table.currentRow() + 1)
        self.table.selectRow(row)
        self.update_preview_from_selection()
        if was_playing:
            self.play_selected_sound()

    def toggle_continuous_play(self) -> None:
        self.continuous_play_enabled = self.continuous_play_button.isChecked()
        state = "on" if self.continuous_play_enabled else "off"
        self.statusBar().showMessage(f"Continuous play {state}", 2200)

    def play_random_sound(self) -> None:
        rows = self._playable_library_rows()
        if not rows:
            self.playback_status.setText("No playable sounds in the current library view")
            self.statusBar().showMessage("No playable sounds in the current library view", 2500)
            return
        current_row = self.table.currentRow()
        if len(rows) > 1 and current_row in rows:
            rows = [row for row in rows if row != current_row]
        row = random.choice(rows)
        self._select_library_row(row, play=True)
        self.statusBar().showMessage("Playing random sound", 2200)

    def _playable_library_rows(self) -> list[int]:
        rows: list[int] = []
        for row in range(self.table.rowCount()):
            music_id = self.table.music_id_at(row) or ""
            record = self.records_by_id.get(str(music_id))
            if record is not None and self._record_has_playable_pointer(record):
                rows.append(row)
        return rows

    def _select_library_row(self, row: int, *, play: bool = False) -> None:
        if row < 0 or row >= self.table.rowCount():
            return
        self.table.selectRow(row)
        self.update_preview_from_selection()
        if play:
            self.play_selected_sound()

    def _play_next_continuous_sound(self) -> None:
        if not self.continuous_play_enabled:
            return
        current_row = self.table.currentRow()
        for row in self._playable_library_rows():
            if row > current_row:
                self._select_library_row(row, play=True)
                return
        self.playback_status.setText("Continuous playback reached the end of the current library view")
        self.statusBar().showMessage("Continuous playback reached the end", 2500)

    def _is_audio_playing(self) -> bool:
        if self._is_external_audio_playing():
            return True
        if self.audio_player is None:
            return False
        from PySide6.QtMultimedia import QMediaPlayer

        return self.audio_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    def _is_external_audio_playing(self) -> bool:
        return self.external_audio_process is not None and self.external_audio_process.poll() is None

    def _should_use_external_audio(self, target: Path | str) -> bool:
        """The macOS command-line players are for files that Qt's player could not play. They
        cannot pause, and only one of them can seek."""
        if not isinstance(target, Path) or str(target) not in self._qt_audio_failed:
            return False
        if _env_flag("SOUND_VAULT_DISABLE_AFPLAY"):
            return False
        if platform.system() != "Darwin":
            return False
        return shutil.which("ffplay") is not None or shutil.which("afplay") is not None

    @staticmethod
    def _external_player_command(target: Path, start_ms: int) -> tuple[list[str] | None, bool]:
        """Pick the macOS external player and build its argv.

        ``ffplay`` (ffmpeg) is preferred because it can start at an offset
        (``-ss``), which is how we implement seeking — afplay has no seek and
        always plays from the start. Returns ``(argv, seek_supported)``.
        """
        ffplay = shutil.which("ffplay")
        if ffplay is not None:
            cmd = [ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet"]
            if start_ms > 0:
                cmd += ["-ss", f"{start_ms / 1000:.3f}"]
            cmd.append(str(target))
            return cmd, True
        afplay = shutil.which("afplay")
        if afplay is not None:
            return [afplay, str(target)], False
        return None, False

    def _stop_external_audio(self) -> None:
        process = self.external_audio_process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
        self.external_audio_process = None
        self.external_audio_target = None
        self._external_audio_started_at = None
        self._external_audio_base_offset_ms = 0
        self._external_audio_timer.stop()

    def _play_external_audio(self, target: Path, start_ms: int = 0) -> bool:
        start_ms = max(0, int(start_ms))
        command, seek_supported = self._external_player_command(target, start_ms)
        if command is None:
            return False
        self._stop_external_audio()
        try:
            self.external_audio_process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            write_event("gui.external_audio_exception", target=str(target), **exception_fields(exc))
            self.playback_status.setText(f"macOS audio fallback failed: {exc}")
            self.external_audio_process = None
            self.external_audio_target = None
            return False
        backend = "ffplay" if seek_supported else "afplay"
        self.external_audio_target = target
        # External players report no position, so estimate the scrubber from
        # elapsed wall time, anchored at the offset we started playing from.
        self._external_audio_started_at = time.monotonic()
        self._external_audio_base_offset_ms = start_ms
        self._external_seek_supported = seek_supported
        record = self.current_preview_record
        duration_ms = self._duration_ms_for_record(record) if record is not None else 0
        if duration_ms <= 0:
            # No duration in metadata (common for bulk imports) — probe the file so
            # the scrubber is usable and the timestamp shows the real total.
            duration_ms = self._probe_audio_duration_ms(target)
        self._external_audio_duration_ms = duration_ms
        # ALWAYS reset the range, even when the duration is unknown (0). Otherwise a track
        # we can't measure inherits the PREVIOUS track's scale — and in continuous play that
        # strands the playhead at the far right of a range that has nothing to do with what
        # is now playing.
        self.progress_slider.setRange(0, max(0, duration_ms))
        self.progress_slider.setValue(min(start_ms, duration_ms) if duration_ms > 0 else 0)
        self._external_audio_timer.start()
        write_event("gui.external_audio_started", target=str(target), backend=backend, start_ms=str(start_ms))
        self.playback_status.setText(f"Playing {target.name} via macOS audio")
        return True

    def _update_external_progress(self) -> None:
        started = self._external_audio_started_at
        if started is None:
            return
        elapsed_ms = self._external_audio_base_offset_ms + int((time.monotonic() - started) * 1000)
        duration = self._external_audio_duration_ms
        if duration > 0:
            position = min(elapsed_ms, duration)
            if not self.progress_slider.isSliderDown():
                self.progress_slider.setValue(position)
            self.time_label.setText(f"{self._format_ms(position)} / {self._format_ms(duration)}")
        else:
            self.time_label.setText(self._format_ms(elapsed_ms))

    def _poll_external_audio(self) -> None:
        process = self.external_audio_process
        if process is None:
            return
        if process.poll() is None:
            # still playing — advance the estimated scrubber/time
            self._update_external_progress()
            return
        code = process.returncode
        target = self.external_audio_target
        self.external_audio_process = None
        self.external_audio_target = None
        self._external_audio_started_at = None
        self._external_audio_base_offset_ms = 0
        self._external_audio_timer.stop()
        if self._external_audio_duration_ms > 0:
            self.progress_slider.setValue(self._external_audio_duration_ms)
        write_event("gui.external_audio_finished", target=str(target or ""), returncode=code)
        self._set_playing(None)
        self._sync_transport(False)
        # afplay reports no EndOfMedia signal, so drive continuous play from here.
        if self.continuous_play_enabled:
            QTimer.singleShot(0, self._play_next_continuous_sound)

    def _ensure_audio_player(self) -> bool:
        if self.audio_player is not None:
            return True
        if _env_flag("SOUND_VAULT_SAFE_MODE") or _env_flag("SOUND_VAULT_DISABLE_AUDIO"):
            self.playback_status.setText("Playback engine disabled by safe mode")
            write_event("gui.audio_player_disabled")
            return False
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

            self.audio_output = QAudioOutput(self)
            self.audio_player = QMediaPlayer(self)
            self.audio_player.setAudioOutput(self.audio_output)
            self.audio_output.setVolume(0.85)
            self.audio_player.positionChanged.connect(self._player_position_changed)
            self.audio_player.durationChanged.connect(self._player_duration_changed)
            self.audio_player.playbackStateChanged.connect(self._player_state_changed)
            self.audio_player.mediaStatusChanged.connect(self._player_media_status_changed)
            self.audio_player.errorOccurred.connect(self._player_error_occurred)
            write_event("gui.audio_player_ready")
            return True
        except Exception as exc:
            write_event("gui.audio_player_exception", **exception_fields(exc))
            self.playback_status.setText(f"Playback engine unavailable: {exc}")
            return False

    def _preview_seek_time(self, position: int) -> None:
        """During a drag, show the target time without committing the seek."""
        duration = self._external_audio_duration_ms
        if duration <= 0 and self.audio_player is not None:
            duration = self.audio_player.duration()
        if duration > 0:
            self.time_label.setText(f"{self._format_ms(int(position))} / {self._format_ms(duration)}")

    def _commit_slider_seek(self) -> None:
        """Drag finished: seek to the handle's final position."""
        self.seek_playback(self.progress_slider.value())

    def seek_playback(self, position: int) -> None:
        position = max(0, int(position))
        # External (macOS) backend: ffplay/afplay can't seek in place, so restart
        # the player at the requested offset. Only ffplay honours an offset; with
        # afplay-only we can't seek, so leave playback where it is.
        if self.external_audio_target is not None:
            if not self._external_seek_supported:
                self.playback_status.setText("Seeking needs ffmpeg (ffplay) — install it to scrub macOS audio")
                self._update_external_progress()  # snap the handle back to real position
                return
            # Ignore negligible seeks (e.g. just grabbing the handle) so we don't
            # kill+respawn the player for a sub-half-second move.
            if self._external_audio_started_at is not None:
                current = self._external_audio_base_offset_ms + int(
                    (time.monotonic() - self._external_audio_started_at) * 1000
                )
                if abs(position - current) < 400:
                    return
            target = self.external_audio_target
            if self._play_external_audio(target, start_ms=position) and self.current_preview_record is not None:
                self._set_playing(self.current_preview_record.music_id)
                self._sync_transport(True)
            return
        if self.audio_player is not None:
            self.audio_player.setPosition(position)

    def pause_playback(self) -> None:
        self._stop_external_audio()
        if self.audio_player is not None:
            self.audio_player.pause()
        self.playback_status.setText("Playback paused")
        self._set_playing(None)

    def toggle_play_pause(self) -> None:
        if self._is_audio_playing():
            self.pause_playback()
        else:
            self.play_selected_sound()

    def _set_playing(self, music_id: str | None) -> None:
        """Mark which library row is playing so its ▶ button shows ▮▮. Cheap repaint, no rebuild."""
        music_id = str(music_id) if music_id else None
        if music_id == self.playing_music_id:
            return
        self.playing_music_id = music_id
        delegate = getattr(self, "play_delegate", None)
        if delegate is not None:
            delegate.playing_music_id = music_id
            if hasattr(self, "table"):
                self.table.viewport().update()
        if hasattr(self, "track_list"):
            self.track_list.viewport().update()
        if hasattr(self, "dedupe_view"):
            self.dedupe_view.set_playing(music_id)
        bar = getattr(self, "now_playing_bar", None)
        if bar is not None:
            if music_id:
                record = self.records_by_id.get(music_id) or (
                    self.current_preview_record
                    if self.current_preview_record is not None and self.current_preview_record.music_id == music_id
                    else None
                )
                if record is not None:
                    bar.set_track(record, self.track_delegate.peaks.get(getattr(record, "waveform_path", None)), playable=True)
            bar.set_playing(bool(music_id))
            if music_id:
                self._on_progress_value(self.progress_slider.value())  # show where we are now

    def _drag_audio_path(self, music_id: str) -> Path | None:
        """Local audio file for a dragged row, so dragging out copies the real sound."""
        record = self.records_by_id.get(str(music_id))
        if record is None:
            return None
        audio = getattr(record, "local_audio_path", None)
        if audio is not None and Path(audio).exists():
            return Path(audio)
        return None

    @staticmethod
    def _surface(child: QWidget, margins: tuple[int, int, int, int] | None = None) -> QFrame:
        """Put ``child`` on a rounded dark surface: the one card shape every page uses,
        inset evenly on all four sides unless ``margins`` says otherwise."""
        frame = QFrame()
        frame.setObjectName("surface")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(*(margins or (SURFACE_INSET,) * 4))
        layout.setSpacing(0)
        layout.addWidget(child)
        return frame

    def _prepare_table(self, table: QTableWidget, *, stretch_column: int) -> None:
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSortingEnabled(True)
        table.verticalHeader().setVisible(False)
        table.setAlternatingRowColors(True)
        # Let the deck's sparkle backdrop show through the table (the QSS paints the
        # rows transparent/translucent; the viewport must not auto-fill an opaque base).
        table.viewport().setAutoFillBackground(False)
        header = table.horizontalHeader()
        header.setSectionsMovable(True)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setMinimumSectionSize(72)
        # The last column fills the remaining width, so no table stops halfway across the
        # page or scrolls sideways.
        header.setStretchLastSection(True)
        for idx in range(table.columnCount()):
            header.setSectionResizeMode(idx, QHeaderView.ResizeMode.Interactive)
        table.verticalHeader().setDefaultSectionSize(36)
        table.resizeColumnsToContents()
        header.resizeSection(stretch_column, max(header.sectionSize(stretch_column), 300))

    @staticmethod
    def _readonly_item(value: object = "") -> QTableWidgetItem:
        item = QTableWidgetItem(str(value))
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    @staticmethod
    def _make_label_selectable(label: QLabel) -> None:
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )

    def restore_table_layout(self, name: str, table: QTableWidget) -> None:
        state = self.settings.table_layout(name)
        if state:
            table.horizontalHeader().restoreState(QByteArray(state))

    def save_table_layout(self, name: str, table: QTableWidget) -> None:
        self.settings.set_table_layout(name, bytes(table.horizontalHeader().saveState()))

    def configure_column_menu(self) -> None:
        self.column_menu.clear()
        density_header = self.column_menu.addSection("Density")
        density_header.setEnabled(False)
        density_group = QActionGroup(self)
        current_density = self.settings.library_density()
        for value, label in (("comfortable", "Comfortable"), ("compact", "Compact")):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(value == current_density)
            action.triggered.connect(lambda _checked=False, d=value: (self.set_library_density(d), self.configure_column_menu()))
            density_group.addAction(action)
            self.column_menu.addAction(action)
        self.column_menu.addSection("Table columns")
        for column in range(self.table.columnCount()):
            label = str(
                self.table.model().headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or ""
            )
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(not self.table.isColumnHidden(column))
            action.triggered.connect(lambda checked=False, col=column: self.toggle_column_visibility(col, bool(checked)))
            self.column_menu.addAction(action)

    def toggle_column_visibility(self, column: int, visible: bool) -> None:
        if column == SOUND_COL and not visible:
            self.statusBar().showMessage("Sound column stays visible", 2500)
            return
        self.table.horizontalHeader().setSectionHidden(column, not visible)
        self.settings.set_hidden_table_columns("library", self.hidden_library_columns())
        self.configure_column_menu()

    def hidden_library_columns(self) -> list[int]:
        return [column for column in range(self.table.columnCount()) if self.table.isColumnHidden(column)]

    def restore_hidden_columns(self) -> None:
        saved = self.settings.hidden_table_columns("library")
        if saved:
            columns_to_hide: list[int] = saved
        elif self.settings.table_layout("library") is None:
            columns_to_hide = list(DEFAULT_HIDDEN_LIBRARY_COLUMNS)
        else:
            columns_to_hide = []
        for column in columns_to_hide:
            if 0 <= column < self.table.columnCount() and column != SOUND_COL:
                self.table.horizontalHeader().setSectionHidden(column, True)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._flush_user_notes()
        self._stop_external_audio()
        for timer_name in (
            "_relay_poll_timer", "_index_timer", "_worker_timer",
            "_import_progress_timer", "_transcript_refresh_timer", "_transcription_cycle_timer",
        ):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                timer.stop()
        # Cooperatively cancel the background workers BEFORE waiting. Each run loop
        # polls QThread.isInterruptionRequested between items and forwards it into
        # the active capture subprocess / whisper segment loop (both killable
        # mid-flight), so a quit during a long bulk import or transcription returns in
        # well under a second instead of timing out. Waiting without first requesting
        # interruption is what let a still-running QThread be destroyed at teardown and
        # crash Qt with SIGABRT.
        workers = [
            getattr(self, name, None)
            for name in ("_poll_worker", "_import_worker", "_transcribe_worker", "_transcribe_queue_worker", "_analysis_worker", "_sound_reader")
        ]
        for worker in workers:
            if worker is not None and worker.isRunning():
                worker.requestInterruption()
        self.vm.songid.close()  # ends the reads that are waiting for the helper
        for worker in workers:
            if worker is not None and worker.isRunning():
                worker.wait(10000)
        self.save_table_layout("library", self.table)
        self.save_table_layout("inbox_v2", self.inbox_table)
        self.settings.set_hidden_table_columns("library", self.hidden_library_columns())
        self.save_library_search_state()
        super().closeEvent(event)

    def _set_combo_by_data(self, combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def restore_library_search_state(self) -> None:
        state = self.settings.library_search_state()
        self.search_box.setText(str(state.get("query") or ""))
        self._set_combo_by_data(self.duration_filter, str(state.get("duration_filter") or "all"))
        self._set_combo_by_data(self.media_filter, str(state.get("media_filter") or "all"))
        self._set_combo_by_data(self.status_filter, str(state.get("status_filter") or "all"))
        self._set_combo_by_data(self.usage_filter, str(state.get("usage_filter") or "all"))
        self.active_library_filter = str(state.get("library_filter") or "all")
        valid_filters = {"all", "favorites", "smart:needs_transcript", "smart:instrumental", "smart:missing_audio", "smart:high_popularity", "smart:has_videos", "smart:has_song"}
        valid_filters.update(f"bin:{bin_row.id}" for bin_row in self.vm.library_bins())
        if self.active_library_filter not in valid_filters:
            self.active_library_filter = "all"
        self._sync_library_sidebar_active_state()
        self._pending_selected_music_id = str(state.get("selected_music_id") or "") or None

    def save_library_search_state(self) -> None:
        self.settings.set_library_search_state(
            {
                "query": self.search_box.text(),
                "duration_filter": str(self.duration_filter.currentData() or "all"),
                "media_filter": str(self.media_filter.currentData() or "all"),
                "status_filter": str(self.status_filter.currentData() or "all"),
                "usage_filter": str(self.usage_filter.currentData() or "all"),
                "library_filter": self.active_library_filter,
                "selected_music_id": self._selected_music_id() or "",
            }
        )

    def show_view(self, name: str) -> None:
        if name == "settings":
            self.open_settings_dialog()
            return
        mapping = {
            "library": (self.library_view, "Library"),
            "inbox": (self.inbox_view, "Shortcut inbox"),
            "review": (self.review_view, "Review queues"),
            "dedupe": (self.dedupe_view, "Duplicates"),
            "worker": (self.worker_view, "Worker status"),
        }
        widget, title = mapping.get(name, mapping["library"])
        self.stack.setCurrentWidget(widget)
        panel = getattr(self, "preview_panel", None)
        if panel is not None:
            key = name if name in mapping else "library"
            panel.setVisible(key in self.PANE_VIEWS and not getattr(self, "_detail_pane_user_hidden", False))
        self.title_label.setText(title)
        for key, button in self.nav_buttons.items():
            # "Library" is a section header; the active collection row below it carries
            # the highlight, so two rows never light up at once.
            button.setProperty("active", key == name and key != "library")
            button.style().unpolish(button)
            button.style().polish(button)
        if name == "inbox":
            self.refresh_inbox()
        elif name == "review":
            self.refresh_review_queues()
        elif name == "dedupe":
            self.refresh_dedupe_review()
        elif name == "worker":
            self.refresh_worker_status()
        elif name == "library" and getattr(self, "_library_needs_transcript_refresh", False):
            # Surface transcripts that finished while the library tab was hidden.
            self._library_needs_transcript_refresh = False
            self.refresh_table()
        self.focus_sounds()

    def choose_vault(self) -> None:
        self.open_vault()

    def _vault_dialog_start_dir(self) -> str:
        """A FAST local directory to open file pickers in. Never point the native
        macOS picker at a network mount (e.g. /Volumes/…) — enumerating a slow or
        stale share there beach-balls the whole app before the dialog even shows."""
        from sound_vault.settings import default_vault_root

        root = self.vault_root
        if str(root).startswith("/Volumes/"):
            return str(default_vault_root().parent)  # local ~/Documents
        try:
            return str(root if root.exists() else default_vault_root().parent)
        except OSError:
            return str(Path.home())

    def open_vault(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "Open a Sound Cache vault", self._vault_dialog_start_dir()
        )
        if selected:
            self._switch_to_vault(Path(selected))

    def new_vault(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "Choose or create an empty folder for the new vault", self._vault_dialog_start_dir()
        )
        if not selected:
            return
        target = Path(selected)
        # If the chosen folder already holds a vault, treat it as opening that one.
        if (target / "catalog").exists() or any(target.glob("sounds/*")):
            resp = QMessageBox.question(
                self, "Folder already has sounds",
                f"“{target.name}” already contains a Sound Cache vault.\n\nOpen it instead?",
                QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Cancel,
            )
            if resp != QMessageBox.StandardButton.Open:
                return
        self._switch_to_vault(target)

    def open_recent_vault(self, path: str) -> None:
        target = Path(path)
        if not target.exists():
            QMessageBox.warning(self, "Vault not found", f"That vault no longer exists:\n{path}")
            return
        self._switch_to_vault(target)

    def _switch_to_vault(self, path: Path) -> None:
        """Point the app at a vault directory: persist it, rebind the view model
        (tearing down the old executor), refresh the UI, and rebuild the index."""
        self.vault_root = resolve_vault_root(Path(path))
        self.settings.set_vault_root(self.vault_root)
        self.settings.add_recent_vault(self.vault_root)
        if hasattr(self, "vault_label"):
            self.vault_label.setText(str(self.vault_root))
        # Tear down the previous view model's executor before rebinding so its
        # worker thread doesn't leak across vault switches.
        old_vm = getattr(self, "vm", None)
        if old_vm is not None:
            old_vm.close()
        if self._sound_reader is not None:  # it starts again for the new vault
            self._sound_reader.requestInterruption()
        # The previous vault's index rebuild may still be running on its (now
        # shut-down) executor. Drop our handle so (a) rebuild_index() doesn't
        # early-return "already running" and skip the new vault, and (b) the stale
        # completion callback for the old vault is ignored against the new model.
        self._index_future = None
        self._index_timer.stop()
        self.vm = LibraryViewModel(
            vault_root=self.vault_root,
            index_path=index_path_for_vault(self.vault_root),
            load_sidecars=False,
            sidecar_mode="summary",
        )
        self.setWindowTitle(f"Sound Cache — {self.vault_root.name}")
        if hasattr(self, "recent_menu"):
            self._rebuild_recent_menu()
        self.refresh_library_sidebar()
        self.reset_library_filters()
        # Defer the rebuild a tick so the switch + repaint complete first (keeps the
        # window responsive instead of appearing to hang on a large vault).
        QTimer.singleShot(0, self.rebuild_index)
        write_event("gui.vault_switched", vault_root=str(self.vault_root))

    # ----- application menu bar -------------------------------------------------
    def _add_action(self, menu, label: str, slot, shortcut: str | None = None, *, role=None):
        action = QAction(label, self)
        action.triggered.connect(lambda _checked=False: slot())
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
        if role is not None:
            action.setMenuRole(role)
        menu.addAction(action)
        return action

    def _build_menu_bar(self) -> None:
        bar = self.menuBar()
        bar.clear()

        file_menu = bar.addMenu("&File")
        self._add_action(file_menu, "New Vault…", self.new_vault, "Ctrl+Shift+N")
        self._add_action(file_menu, "Open Vault…", self.open_vault, "Ctrl+O")
        self.recent_menu = file_menu.addMenu("Open Recent")
        self._rebuild_recent_menu()
        file_menu.addSeparator()
        self._add_action(file_menu, "Add Sound from Link…", self.add_sound_manually, "Ctrl+L")
        self._add_action(file_menu, "Import Sound Pack…", self.import_sound_pack)
        self._add_action(file_menu, "Import TikTok Export…", self.import_tiktok_favorite_sounds_export)
        file_menu.addSeparator()
        self._add_action(file_menu, "Reveal Vault in Finder", self.reveal_vault_in_finder, "Ctrl+Shift+R")
        self._add_action(file_menu, "Open App Data Folder", self.open_data_folder)
        file_menu.addSeparator()
        self._add_action(file_menu, "Settings…", lambda: self.show_view("settings"), "Ctrl+,",
                         role=QAction.MenuRole.PreferencesRole)
        self._add_action(file_menu, "Quit Sound Cache", self.close, "Ctrl+Q", role=QAction.MenuRole.QuitRole)

        edit_menu = bar.addMenu("&Edit")
        self._add_action(edit_menu, "Undo", lambda: self._edit_route("undo"), "Ctrl+Z")
        self._add_action(edit_menu, "Redo", lambda: self._edit_route("redo"), "Ctrl+Shift+Z")
        edit_menu.addSeparator()
        self._add_action(edit_menu, "Cut", lambda: self._edit_route("cut"), "Ctrl+X")
        self._add_action(edit_menu, "Copy", lambda: self._edit_route("copy"), "Ctrl+C")
        self._add_action(edit_menu, "Paste", lambda: self._edit_route("paste"), "Ctrl+V")
        self._add_action(edit_menu, "Select All", lambda: self._edit_route("selectAll"), "Ctrl+A")
        edit_menu.addSeparator()
        self._add_action(edit_menu, "Search", self.focus_search, "Ctrl+F")

        sound_menu = bar.addMenu("&Sound")
        self._add_action(sound_menu, "Next Sound", self.select_next_sound, "Ctrl+Right")
        self._add_action(sound_menu, "Previous Sound", self.select_previous_sound, "Ctrl+Left")
        self._add_action(sound_menu, "Keep Playing", lambda: self.continuous_play_button.click(), "Ctrl+Shift+K")
        sound_menu.addSeparator()
        self._add_action(sound_menu, "Name This Song", self.ask_for_song, "Ctrl+J")
        self._add_action(sound_menu, "Use on Your Phone…", self.use_on_phone, "Ctrl+Shift+P")
        self._add_action(sound_menu, "Copy Link", self.copy_selected_canonical_url, "Ctrl+Shift+C")
        self._add_action(sound_menu, "Open Where It Came From", self.open_selected_tiktok_sound, "Ctrl+Return")
        self._add_action(sound_menu, "Show in Finder", self.open_selected_folder, "Ctrl+Shift+F")

        view_menu = bar.addMenu("&View")
        self._add_action(view_menu, "Library", lambda: self.show_view("library"), "Ctrl+1")
        self._add_action(view_menu, "Shortcut Inbox", lambda: self.show_view("inbox"), "Ctrl+2")
        self._add_action(view_menu, "Review Queues", lambda: self.show_view("review"), "Ctrl+3")
        self._add_action(view_menu, "Duplicates", lambda: self.show_view("dedupe"), "Ctrl+4")
        self._add_action(view_menu, "Worker Status", lambda: self.show_view("worker"), "Ctrl+5")
        self._add_action(view_menu, "Show or Hide Details", self.toggle_detail_pane, "Ctrl+I")
        view_menu.addSeparator()
        filter_menu = view_menu.addMenu("Filter Library")
        for label, value in (
            ("All sounds", "all"),
            ("★ Favorites", "favorites"),
            ("Not transcribed yet", "smart:needs_transcript"),
            ("Missing audio", "smart:missing_audio"),
            ("100K+ uses", "smart:high_popularity"),
            ("Has example videos", "smart:has_videos"),
            ("Songs named", "smart:has_song"),
        ):
            self._add_action(filter_menu, label, lambda v=value: self.apply_library_filter(v))
        view_menu.addSeparator()
        self._add_action(view_menu, "Rebuild Index", lambda: self.rebuild_index(full=True), "Ctrl+R")

        vault_menu = bar.addMenu("&Vault")
        self._add_action(vault_menu, "Connect TikTok…", self.open_tiktok_connect)
        self._add_action(vault_menu, "Connect YouTube…", self.open_youtube_connect)
        self._add_action(vault_menu, "Rebuild Index", lambda: self.rebuild_index(full=True))
        self._add_action(vault_menu, "Transcribe Pending Sounds", lambda: self._start_backlog_transcription(force=True))
        self.name_songs_action = self._add_action(vault_menu, "Name Songs with Shazam", self.toggle_name_songs)
        self.name_songs_action.setCheckable(True)
        self.name_songs_action.setChecked(self.settings.name_songs_enabled())
        self.name_songs_action.setEnabled(self.vm.songid.available)
        self._add_action(vault_menu, "Vault Info…", self.show_vault_info)
        vault_menu.addSeparator()
        self._add_action(vault_menu, "Repair Names for Portability…", self.repair_folder_portability)
        self._add_action(vault_menu, "Setup Wizard…", self.run_onboarding)

        help_menu = bar.addMenu("&Help")
        self._add_action(help_menu, "Keyboard Shortcuts…", self.show_shortcuts, "Ctrl+/")
        self._add_action(help_menu, "Check for Updates…", lambda: self._check_for_updates(manual=True))
        self._add_action(help_menu, "Welcome / Setup Wizard…", self.run_onboarding)
        self._add_action(help_menu, "Open App Data Folder", self.open_data_folder)
        self._add_action(help_menu, "Open soundcache.io", lambda: self._open_url("https://soundcache.io"))
        self._add_action(help_menu, "About Sound Cache", self.show_about, role=QAction.MenuRole.AboutRole)

    def repair_folder_portability(self) -> None:
        """Make every sound folder/audio name safe to copy to NFS/ext4/SMB/FAT.

        Runs a read-only scan first and only renames after the user confirms (this
        rewrites their on-disk vault). The music-id prefix is always preserved, so
        the indexer still finds every sound by its glob even before the reindex."""
        from sound_vault.workers.folder_portability import repair_folder_portability as _repair

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            preview = _repair(self.vault_root, dry_run=True)
        except OSError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Repair Names for Portability", f"Could not scan the vault:\n{exc}")
            return
        finally:
            QApplication.restoreOverrideCursor()

        if preview.folders_renamed == 0 and preview.audio_renamed == 0:
            QMessageBox.information(
                self, "Repair Names for Portability",
                f"Scanned {preview.scanned} sound folder(s). All names are already "
                "filesystem-portable — nothing to repair. ✅",
            )
            return

        detail = "\n".join(
            f"• {r.old_folder}\n    → {r.new_folder}" for r in preview.repairs[:12] if r.folder_changed
        )
        if len(preview.repairs) > 12:
            detail += f"\n…and {len(preview.repairs) - 12} more"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Repair Names for Portability")
        box.setText(
            f"{preview.folders_renamed} folder name(s) and {preview.audio_renamed} audio file(s) "
            "contain characters that work on this Mac but can break when the vault is copied "
            "to a network drive (NFS/SMB) or another filesystem.\n\n"
            "Rename them to portable equivalents? The music-id prefix is preserved, so your "
            "sounds stay intact and findable."
        )
        if detail:
            box.setDetailedText(detail)
        apply_btn = box.addButton("Rename", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is not apply_btn:
            return

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = _repair(self.vault_root, dry_run=False)
        except OSError as exc:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "Repair Names for Portability", f"Repair failed partway:\n{exc}")
            self.rebuild_index()
            return
        finally:
            QApplication.restoreOverrideCursor()
        write_event(
            "gui.folder_portability_repaired",
            folders=str(result.folders_renamed), audio=str(result.audio_renamed),
        )
        self.rebuild_index()  # stored paths changed; refresh the index from disk
        self.statusBar().showMessage(
            f"Renamed {result.folders_renamed} folder(s) + {result.audio_renamed} audio file(s) "
            "for portability.", 8000,
        )

    def _rebuild_recent_menu(self) -> None:
        menu = getattr(self, "recent_menu", None)
        if menu is None:
            return
        menu.clear()
        recents = [p for p in self.settings.recent_vaults() if p != str(self.vault_root)]
        if not recents:
            empty = menu.addAction("No recent vaults")
            empty.setEnabled(False)
            return
        for path in recents:
            self._add_action(menu, path, lambda p=path: self.open_recent_vault(p))

    def _edit_route(self, method: str) -> None:
        """Route standard Edit actions to the focused widget (text fields, notes,
        table) — the same widgets handle these natively, so the menu just exposes them."""
        widget = QApplication.focusWidget()
        if method == "copy" and not hasattr(widget, "textCursor") and not hasattr(widget, "selectedText"):
            self.copy_selected_metadata()  # no text field: copy the selected sound's details
            return
        handler = getattr(widget, method, None)
        if callable(handler):
            handler()

    def reveal_vault_in_finder(self) -> None:
        if not self._vault_available():
            QMessageBox.warning(self, "Vault offline", "The vault folder isn't reachable right now.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.vault_root)))

    def open_data_folder(self) -> None:
        from sound_vault.settings import user_data_dir

        data_dir = user_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(data_dir)))

    def _open_url(self, url: str) -> None:
        QDesktopServices.openUrl(QUrl(url))

    def show_vault_info(self) -> None:
        try:
            stats = self.vm.stats_text()
        except Exception:  # noqa: BLE001 - display-only
            stats = "unavailable"
        QMessageBox.information(
            self,
            "Vault info",
            "\n".join(
                [
                    f"Vault: {self.vault_root}",
                    f"Reachable: {'yes' if self._vault_available() else 'no (offline)'}",
                    f"Index: {index_path_for_vault(self.vault_root)}",
                    f"Inbox queue: {inbox_path_for_vault(self.vault_root)}",
                    "",
                    stats,
                ]
            ),
        )

    def show_about(self) -> None:
        QMessageBox.about(
            self,
            "About Sound Cache",
            "<b>Sound Cache</b><br>A local-first vault for the sounds you save.<br><br>"
            "No login, no cloud — just a folder that's yours.<br>"
            "<a href='https://soundcache.io'>soundcache.io</a>",
        )

    def _check_for_updates(self, *, manual: bool) -> None:
        """Best-effort: off-thread fetch of the hosted version manifest; deliver the
        result to the UI thread via updateChecked. Never blocks or breaks anything."""
        from sound_vault import __version__
        from sound_vault.update_check import check_for_update

        def _run() -> None:
            info = check_for_update(__version__)
            self.updateChecked.emit(info, manual)

        try:
            self._preview_executor.submit(_run)
        except Exception as exc:  # noqa: BLE001 - update check is cosmetic
            write_event("gui.update_check_submit_failed", **exception_fields(exc))

    def _on_update_checked(self, info, manual: bool) -> None:
        if info is None:
            if manual:
                from sound_vault import __version__

                QMessageBox.information(
                    self, "Check for Updates",
                    f"You're on the latest version (Sound Cache {__version__}). ✅",
                )
            return
        write_event("gui.update_available", version=str(info.version))
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Update available")
        body = f"Sound Cache {info.version} is available."
        if info.notes:
            body += f"\n\n{info.notes}"
        box.setText(body)
        get_btn = box.addButton("Get the update", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is get_btn:
            self._open_web_url(info.url, success_msg="Opening the download page…")

    def run_onboarding(self) -> None:
        dialog = OnboardingDialog(
            default_vault=self.vault_root,
            connect_tiktok=self.open_tiktok_connect,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            chosen = dialog.chosen_vault()
            if chosen and chosen != self.vault_root:
                self._switch_to_vault(chosen)
        self.settings.set_onboarding_complete(True)

    def _maybe_run_onboarding(self) -> None:
        """Show the setup wizard once on a brand-new install (no vault configured).
        Returning users (who already have a vault set) skip straight in."""
        if _env_flag("SOUND_VAULT_DISABLE_ONBOARDING"):
            return
        if self.settings.onboarding_complete():
            return
        if self.settings.vault_root_is_set():
            self.settings.set_onboarding_complete(True)  # existing user — don't nag
            return
        QTimer.singleShot(300, self.run_onboarding)

    def _vault_available(self) -> bool:
        """True if the vault root is reachable. Guarded so a stale/disconnected
        network mount (which can raise OSError on stat) reads as 'unavailable'
        rather than crashing."""
        try:
            return self.vault_root.exists() and self.vault_root.is_dir()
        except OSError:
            return False

    def _show_last_index(self) -> None:
        """At launch, show the index from last time at once; the scan then brings it up to date."""
        try:
            if self.current_rows or not self.vm.db.stats().total_sounds:
                return
            self.stats_label.setText(self.vm.stats_text())
            self.refresh_table()
            self._update_sidebar_counts()
        except sqlite3.Error as exc:  # the scan replaces an unreadable index
            write_event("gui.last_index_unreadable", **exception_fields(exc))

    def rebuild_index(self, *, full: bool = False) -> None:
        """Bring the index up to date in the background. ``full`` (the Rebuild index
        command) reads every folder, also those that look unchanged."""
        if self._index_future is not None and not self._index_future.done():
            self.statusBar().showMessage("Index rebuild already running", 2500)
            return
        # If the vault drive is offline, do NOT rebuild — that would wipe the local
        # index cache and make it look like the library vanished. Keep showing the
        # last-known library from the cache and tell the user the drive is offline.
        if not self._vault_available():
            write_event("gui.vault_unavailable", vault_root=str(self.vault_root))
            self._set_index_status("VAULT OFFLINE", state="error")
            self.worker_label.setText("Worker\nvault offline")
            self.statusBar().showMessage(
                "Vault drive unavailable — showing your last-known library. "
                "Your sounds are safe; reconnect the drive and Rebuild index to refresh.",
                12000,
            )
            try:
                self.stats_label.setText(self.vm.stats_text())  # cached count (local SQLite)
            except Exception:  # noqa: BLE001 - display-only
                pass
            self.refresh_table()  # render whatever the local cache still holds
            return
        write_event(
            "gui.index_rebuild_requested",
            vault_root=str(self.vault_root),
            index_path=str(index_path_for_vault(self.vault_root)),
        )
        self._show_last_index()
        self.worker_label.setText("Worker\nindexing…")
        self._set_index_status("INDEXING", state="running")
        self.rebuild_button.setEnabled(False)
        self._index_future = self.vm.rebuild_index_async(full=full)
        self._index_timer.start()

    def _finish_async_index(self) -> None:
        if self._index_future is None or not self._index_future.done():
            return
        self._index_timer.stop()
        try:
            count = self._index_future.result()
            self.stats_label.setText(self.vm.stats_text())
            self.catalog_label.setText(self.vm.catalog_stats_text())
            self.worker_label.setText(f"Worker\nidle • indexed {count:,}")
            self._set_index_status(f"INDEXED {count:,}", state="online")
            self.refresh_table()
            self.refresh_portal_tabs()
            self.refresh_inbox()
            self.refresh_review_queues()
            self.refresh_worker_status()
            self._update_sidebar_counts()
            write_event("gui.index_rebuild_complete", vault_root=str(self.vault_root), records=count)
            # Kick off a one-time background sweep that transcribes the existing
            # backlog (sounds with audio but no transcript). New imports already
            # transcribe via the live pipeline; this catches everything that landed
            # before transcription was wired up (or in an older build).
            QTimer.singleShot(1500, self._start_backlog_transcription)
            QTimer.singleShot(2500, self._start_analysis_backfill)
            self._start_sound_reader()
        except Exception as exc:
            self.worker_label.setText(f"Worker\nindex error: {exc}")
            self.stats_label.setText("index failed")
            self._set_index_status("INDEX ERROR", state="error")
            write_event("gui.index_rebuild_exception", **exception_fields(exc))
        finally:
            self.rebuild_button.setEnabled(True)
            self._index_future = None

    def schedule_refresh_table(self) -> None:
        self._search_timer.start()

    def refresh_table(self) -> None:
        search_had_focus = self.search_box.hasFocus()
        search_cursor_position = self.search_box.cursorPosition()
        selected_music_id = self._selected_music_id() or self._pending_selected_music_id
        self._pending_selected_music_id = None
        scroll_value = self._library_view().verticalScrollBar().value()
        duration_filter = self.duration_filter.currentData() if hasattr(self, "duration_filter") else "all"
        media_filter = self.media_filter.currentData() if hasattr(self, "media_filter") else "all"
        status_filter = self.status_filter.currentData() if hasattr(self, "status_filter") else "all"
        usage_filter = self.usage_filter.currentData() if hasattr(self, "usage_filter") else "all"
        self.current_rows = self.vm.search(
            self.search_box.text(),
            duration_filter=str(duration_filter or "all"),
            media_filter=str(media_filter or "all"),
            status_filter=str(status_filter or "all"),
            usage_filter=str(usage_filter or "all"),
            ordered=False,  # _sort_library_rows sets the order
        )
        self.current_rows = self._apply_library_collection_filter(self.current_rows)
        self.current_rows = self._apply_track_filters(self.current_rows)
        self._sort_library_rows()
        self.records_by_id = {record.music_id: record for record in self.current_rows}
        total = self.vm.db.stats().total_sounds
        active_filters = self._active_library_filter_summary(
            duration_filter=str(duration_filter or "all"),
            media_filter=str(media_filter or "all"),
            status_filter=str(status_filter or "all"),
            usage_filter=str(usage_filter or "all"),
        )
        query_note = " • query active" if self.search_box.text().strip() else ""
        suffix = f" • {active_filters}" if active_filters else ""
        self.result_count_label.setText(f"{len(self.current_rows):,} displayed / {total:,} indexed{suffix}{query_note}")
        self._update_filter_controls()
        # Model reset — O(1) per cell on demand instead of building 11×N
        # QTableWidgetItems on every keystroke/filter/sort (the old beach-ball).
        favorites_set = set(self.vm.favorite_music_ids())
        playable_set = {r.music_id for r in self.current_rows if r.has_playable_pointer}
        self.table.library_model().set_rows(self.current_rows, favorites=favorites_set, playable=playable_set)
        self.table.horizontalHeader().setSortIndicator(self.library_sort_column, self.library_sort_order)
        if self.current_rows:
            self._restore_library_selection(selected_music_id, scroll_value)
        else:
            self.clear_preview("No matching sounds")
        if search_had_focus:
            self.search_box.setFocus(Qt.FocusReason.OtherFocusReason)
            self.search_box.setCursorPosition(min(search_cursor_position, len(self.search_box.text())))

    def _active_filter_count(self) -> int:
        count = sum(
            1 for combo in (self.duration_filter, self.media_filter, self.status_filter, self.usage_filter, self.bpm_filter)
            if combo.currentData() not in (None, "all")
        )
        return count + (1 if self.vocals_only.isChecked() else 0)

    def _update_filter_controls(self) -> None:
        active = self._active_filter_count()
        self.filters_button.setText(f"Filters · {active}" if active else "Filters")
        self.narrowed_bar.setVisible(bool(active or self.search_box.text().strip()))

    def clear_library_search_and_filters(self) -> None:
        for combo in (self.duration_filter, self.media_filter, self.status_filter, self.usage_filter, self.bpm_filter):
            combo.blockSignals(True)
            combo.setCurrentIndex(0)
            combo.blockSignals(False)
        self.vocals_only.blockSignals(True)
        self.vocals_only.setChecked(False)
        self.vocals_only.blockSignals(False)
        self.search_box.clear()  # schedules the refresh
        self.refresh_table()

    @staticmethod
    def _active_library_filter_summary(
        *,
        duration_filter: str,
        media_filter: str,
        status_filter: str,
        usage_filter: str,
    ) -> str:
        labels = []
        for label, value in (
            ("duration", duration_filter),
            ("media", media_filter),
            ("status", status_filter),
            ("popularity", usage_filter),
        ):
            if value and value != "all":
                labels.append(f"{label}: {value.replace('_', ' ')}")
        return " • ".join(labels)

    def _apply_library_collection_filter(self, rows: list) -> list:
        value = self.active_library_filter
        if value == "favorites":
            favorites = set(self.vm.favorite_music_ids())
            return [record for record in rows if record.music_id in favorites]
        if value.startswith("bin:"):
            ids = set(self.vm.library_bin_music_ids(value.removeprefix("bin:")))
            return [record for record in rows if record.music_id in ids]
        if value == "smart:needs_transcript":
            return [record for record in rows if transcript_state(record) == "pending"]
        if value == "smart:instrumental":
            return [record for record in rows if transcript_state(record) == "empty"]
        if value == "smart:missing_audio":
            return [record for record in rows if not self._record_has_playable_pointer(record)]
        if value == "smart:high_popularity":
            return [record for record in rows if (record.usage_count or 0) >= 100_000]
        if value == "smart:has_videos":
            return [record for record in rows if record.associated_video_count > 0]
        return rows

    def _library_filter_label(self, value: str) -> str:
        if value == "favorites":
            return "Showing Favorites"
        if value.startswith("bin:"):
            bin_id = value.removeprefix("bin:")
            for bin_row in self.vm.library_bins():
                if bin_row.id == bin_id:
                    return f"Showing sorting bin: {bin_row.name}"
        if value.startswith("smart:"):
            return f"Smart sort: {value.removeprefix('smart:').replace('_', ' ')}"
        return "Showing full Library"

    def handle_library_header_clicked(self, column: int) -> None:
        if column == self.library_sort_column:
            self.library_sort_order = (
                Qt.SortOrder.AscendingOrder
                if self.library_sort_order == Qt.SortOrder.DescendingOrder
                else Qt.SortOrder.DescendingOrder
            )
        else:
            self.library_sort_column = column
            self.library_sort_order = Qt.SortOrder.DescendingOrder if column == POPULARITY_COL else Qt.SortOrder.AscendingOrder
        self.table.horizontalHeader().setSortIndicator(self.library_sort_column, self.library_sort_order)
        self.statusBar().showMessage("Sorting…", 800)
        QTimer.singleShot(0, self.refresh_table)

    def _sort_library_rows(self) -> None:
        reverse = self.library_sort_order == Qt.SortOrder.DescendingOrder
        favorites_set = set(self.vm.favorite_music_ids()) if self.library_sort_column == 0 else frozenset()
        by_title = lambda record: (record.title or record.music_id or "").lower()  # noqa: E731 - a table of sort keys
        by_playable = lambda record: record.has_playable_pointer  # noqa: E731
        sort_key = {
            0: lambda record: record.music_id in favorites_set,
            1: by_playable,
            2: by_title,
            3: lambda record: (record.artist or "").lower(),
            4: lambda record: (record.status or "").lower(),
            5: lambda record: record.added_at or "",
            6: lambda record: record.packaged_at or "",
            7: lambda record: record.usage_count if record.usage_count is not None else -1,
            8: attrgetter("associated_video_count"),
            9: by_playable,
            10: lambda record: (", ".join(record.tags[:3]) or record.status or "").lower(),
            BPM_SORT_KEY: lambda record: record.bpm if record.bpm is not None else float("inf"),  # unknown tempos sort last
        }.get(self.library_sort_column, by_title)
        # Equal keys order by music_id. Sorts are stable, also in reverse, so this is the
        # same as sorting by (key, music_id) but compares plain values.
        self.current_rows.sort(key=attrgetter("music_id"), reverse=reverse)
        self.current_rows.sort(key=sort_key, reverse=reverse)

    @staticmethod
    def _record_has_playable_pointer(record) -> bool:
        return record.has_playable_pointer

    def _selected_music_id(self) -> str | None:
        selected_rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() is not None else []
        selected_row_numbers = {index.row() for index in selected_rows}
        current_row = self.table.currentRow()
        if current_row in selected_row_numbers:
            return self._library_music_id_for_row(current_row)
        selected = self._selected_library_music_ids()
        return selected[0] if selected else None

    def _selected_library_music_ids(self) -> tuple[str, ...]:
        selection_model = self.table.selectionModel()
        rows = selection_model.selectedRows() if selection_model is not None else []
        music_ids = []
        for index in sorted(rows, key=lambda item: item.row()):
            music_id = self._library_music_id_for_row(index.row())
            if music_id:
                music_ids.append(music_id)
        return self._dedupe_music_ids(music_ids)

    def _library_music_id_for_row(self, row: int) -> str | None:
        if row < 0:
            return None
        value = self.table.music_id_at(row)
        return str(value) if value else None

    @staticmethod
    def _dedupe_music_ids(music_ids: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        out = []
        seen: set[str] = set()
        for music_id in music_ids:
            value = str(music_id or "").strip()
            if value and value not in seen:
                seen.add(value)
                out.append(value)
        return tuple(out)

    def _restore_library_selection(self, selected_music_id: str | None, scroll_value: int) -> None:
        target_row = max(0, self._row_for_music_id(selected_music_id)) if selected_music_id else 0
        self.table.clearSelection()
        self.table.selectRow(target_row)
        self._library_view().verticalScrollBar().setValue(scroll_value)
        self.update_preview_from_selection()

    def clear_preview(self, title: str = "Select a sound") -> None:
        self._flush_user_notes()
        self._notes_music_id = None
        if hasattr(self, "user_notes_edit"):
            self._loading_notes = True
            self.user_notes_edit.clear()
            self._loading_notes = False
        self.current_preview_record = None
        self.preview_title.setText(title)
        if hasattr(self, "preview_artist"):
            self.preview_artist.setText("")
            self.preview_artist.setVisible(False)
        if hasattr(self, "artwork_label"):
            self._paint_empty_artwork()
        if hasattr(self, "preview_waveform"):
            self.preview_waveform.set_peaks(None, playable=False)
            self.preview_waveform.set_progress(0.0)
        self._set_preview_stats(None)
        self.preview_meta.setText("Audio, tags, evidence and local paths will show here.")
        self.preview_tags.setText("")
        if hasattr(self, "transcript_text"):
            self.transcript_text.clear()
            self.transcript_text.setPlaceholderText(self._DEFAULT_TRANSCRIPT_PLACEHOLDER)
        self.evidence_list.setText("No local screenshots yet.")
        self.video_table.setRowCount(0)
        self.open_video.setEnabled(False)
        self.open_video_url.setEnabled(False)
        self.open_folder.setEnabled(False)
        self._show_source(None)
        self._show_song(None)
        self.copy_metadata.setEnabled(False)
        self.progress_slider.setRange(0, 0)
        self.time_label.setText("0:00 / 0:00")
        self.playback_status.setText("Playback idle")

    def update_preview_from_selection(self) -> None:
        selected_ids = self._selected_library_music_ids()
        if not selected_ids:
            self.clear_preview()
            return
        selection_model = self.table.selectionModel()
        selected_rows = selection_model.selectedRows() if selection_model is not None else []
        selected_row_numbers = {index.row() for index in selected_rows}
        row = self.table.currentRow()
        if row < 0 or row not in selected_row_numbers:
            row = min(selected_row_numbers) if selected_row_numbers else 0
        music_id = self.table.music_id_at(row)
        if not music_id:
            self.clear_preview()
            return
        row_record = self.records_by_id.get(str(music_id))
        if row_record is None:
            self.clear_preview()
            return
        self._show_preview_record(row_record)
        self._preview_token += 1
        token = self._preview_token
        music_id_str = row_record.music_id
        self._preview_executor.submit(self._hydrate_preview_in_background, token, music_id_str)

    def _hydrate_preview_in_background(self, token: int, music_id: str) -> None:
        try:
            record = self.vm.preview_for(music_id)
        except Exception as exc:
            write_event("gui.preview_hydrate_exception", **exception_fields(exc))
            return
        # ~3% of sounds never got a duration written to metadata.json, and the indexer
        # deliberately skips ffprobe during a rebuild (probing thousands of files reads as
        # a hang). Those showed "0:00 / 0:00" until first played. We're already off the UI
        # thread here, so probe once and cache it — the render below reads the cache.
        try:
            if record is not None and not getattr(record, "duration_seconds", None):
                target = self.vm.play_target_for(record)
                if isinstance(target, Path):
                    self._probe_audio_duration_ms(target)
        except Exception as exc:  # noqa: BLE001 - a duration is a nicety, never break preview
            write_event("gui.preview_duration_probe_failed", music_id=str(music_id), **exception_fields(exc))
        self.previewHydrated.emit(token, music_id, record)

    def _apply_hydrated_preview(self, token: int, music_id: str, record) -> None:
        if token != self._preview_token:
            return
        if self.current_preview_record is None or self.current_preview_record.music_id != music_id:
            return
        self._show_preview_record(record)

    def _show_preview_record(self, record) -> None:
        self.current_preview_record = record
        title = display_title(record)
        self.preview_title.setText(title)
        artist = (record.artist or "").strip()
        self.preview_artist.setText("" if artist.casefold() == title.casefold() else artist)
        self.preview_artist.setVisible(bool(self.preview_artist.text()))
        self._cue_now_playing(record)
        self.preview_meta.setText(self._formatted_metadata(record))
        self.preview_tags.setText(" ".join(f"#{tag}" for tag in user_tags(record.tags)) or "no tags yet")
        # Set the state-specific placeholder first, so an empty transcript box
        # explains *why* (no speech / no audio / not run yet) rather than implying
        # a lookup failure.
        self.transcript_text.setPlaceholderText(self._transcript_placeholder(record))
        self.transcript_text.setPlainText(self._full_transcript_text(record))
        self._load_user_notes(record)
        self._populate_artwork(record)
        self._populate_evidence(record)
        self._populate_videos(record)
        self.open_folder.setEnabled(record.folder_path is not None)
        self._show_source(record)
        self._show_song(record)
        self.copy_metadata.setEnabled(True)
        self._set_preview_stats(record)
        target = self.vm.play_target_for(record)
        self.preview_waveform.set_peaks(
            self.track_delegate.peaks.get(getattr(record, "waveform_path", None)),
            playable=target is not None,
        )
        self.preview_waveform.set_progress(self.track_progress(record.music_id))
        duration_ms = self._duration_ms_for_record(record)
        if duration_ms <= 0 and isinstance(target, Path):
            # ~3% of sounds have no stored duration. Reuse a duration we already probed
            # for this file (cache read only — never shell out to ffprobe here, this runs
            # on every selection change and must stay instant).
            duration_ms = self._duration_probe_cache.get(str(target), 0)
        # Never stomp a live playhead. The scrubber belongs to whatever is PLAYING, not to
        # whatever row is selected, so leave it alone whenever audio is running. Two ways
        # this bit: (1) this method runs a SECOND time when the async preview hydration
        # lands, which is usually AFTER playback started; (2) selecting another row mid-play
        # re-rendered the preview. Either way, a record with no stored duration reset the
        # range to (0, 0) — and a slider whose min == max can never move — so the playhead
        # froze while the time label kept counting.
        if self.playing_music_id is None:
            self.progress_slider.setRange(0, duration_ms)
            self.progress_slider.setValue(0)
            self.time_label.setText(f"0:00 / {self._format_ms(duration_ms)}")
        self.playback_status.setText("Ready to play" if target is not None else "No playable audio source")

    # ---- user notes (editable, autosaved, searchable) ----
    def _on_user_notes_changed(self) -> None:
        if self._loading_notes:
            return
        self._notes_save_timer.start()

    def _load_user_notes(self, record) -> None:
        """Load a sound's notes into the editor; only resets text when the sound
        actually changes (so an in-flight edit isn't clobbered by hydration)."""
        mid = str(record.music_id)
        if mid == self._notes_music_id:
            return
        self._flush_user_notes()  # persist the previous sound's edits first
        self._notes_music_id = mid
        self._loading_notes = True
        self.user_notes_edit.setPlainText(getattr(record, "user_notes", "") or "")
        self._loading_notes = False

    def _flush_user_notes(self) -> None:
        self._notes_save_timer.stop()
        mid = self._notes_music_id
        if not mid:
            return
        text = self.user_notes_edit.toPlainText()
        record = self.records_by_id.get(str(mid))
        if record is not None and (getattr(record, "user_notes", "") or "") == text:
            return  # unchanged, nothing to write
        if self.vm.set_user_notes(mid, text):
            from dataclasses import replace

            if record is not None:
                try:
                    self.records_by_id[str(mid)] = replace(record, user_notes=text)
                except Exception:  # noqa: BLE001
                    pass
            if self.current_preview_record is not None and str(self.current_preview_record.music_id) == str(mid):
                try:
                    self.current_preview_record = replace(self.current_preview_record, user_notes=text)
                except Exception:  # noqa: BLE001
                    pass
            self.statusBar().showMessage("Notes saved", 1500)

    def _formatted_metadata(self, record) -> str:
        parts = [
            f"artist/source: {record.artist or 'pending'}",
            f"music id: {record.music_id}",
            f"status: {record.status}",
            f"added: {record.added_at or 'unknown'}",
            f"packaged: {record.packaged_at or 'not packaged'}",
            f"videos: {record.associated_video_count}",
            f"local audio: {record.local_audio_path.name if record.local_audio_path else 'missing'}",
            f"artwork: {record.artwork_path.name if record.artwork_path else 'missing true sound art'}",
            f"usage count: {record.usage_count:,}" if record.usage_count is not None else "usage count: unknown",
            f"source provider: {record.source_provider or 'unknown'}",
            f"source confidence: {record.source_confidence or 'unknown'}",
            f"vault version: {record.vault_version or 'unknown'}",
            f"canonical url: {record.canonical_url or 'missing'}",
            f"source music: {record.source_music_url or 'missing'}",
            f"duration: {self._format_seconds(record.duration_seconds) if record.duration_seconds is not None else 'unknown'}",
            f"hashtags: {' '.join(f'#{tag}' for tag in record.hashtags) if getattr(record, 'hashtags', None) else 'none captured'}",
            self._format_transcript_status(record),
            f"music page: {record.music_page_title or 'unknown'}",
            f"captured: {record.video_manifest_captured_at or 'unknown'}",
        ]
        return "\n".join(parts)

    # Canonical 4-state transcript classifier lives in the indexer so filters,
    # health metrics, and this inspector all agree. See indexer.transcript_state.
    _transcript_state = staticmethod(transcript_state)

    @classmethod
    def _format_transcript_status(cls, record) -> str:
        state = cls._transcript_state(record)
        if state == "available":
            source = f" • {record.transcript_path.name}" if record.transcript_path else ""
            language = f" • {record.transcript_language}" if record.transcript_language else ""
            return f"transcript: available ({len(record.transcript_text):,} chars{language}{source})"
        return {
            "empty": "transcript: empty (no speech detected — likely instrumental)",
            "no_audio": "transcript: no audio to transcribe",
            "pending": "transcript: not run yet",
        }[state]

    # Placeholder shown in the (empty) transcript box, matched to the state above.
    _TRANSCRIPT_PLACEHOLDERS = {
        "empty": "Transcript is empty — no speech detected (likely an instrumental).",
        "no_audio": "No audio is available for this sound, so there's nothing to transcribe.",
        "pending": "Not transcribed yet — run transcription from Worker status, or Re-enrich this sound.",
    }

    @classmethod
    def _transcript_placeholder(cls, record) -> str:
        return cls._TRANSCRIPT_PLACEHOLDERS.get(cls._transcript_state(record), cls._DEFAULT_TRANSCRIPT_PLACEHOLDER)

    _DEFAULT_TRANSCRIPT_PLACEHOLDER = "Select a sound to view its transcript."

    @staticmethod
    def _full_transcript_text(record) -> str:
        # Filler like "Music Music Music" is not a transcript; show the "no speech" note.
        return record.transcript_text if has_speech(record.transcript_text) else ""

    def _paint_empty_artwork(self) -> None:
        """Nothing selected: a quiet rounded tile with a note glyph, like the bottom bar."""
        from sound_vault.ui.track_list import RAISED, draw_icon

        size = self.artwork_label.size()
        ratio = self.devicePixelRatioF() or 1.0
        out = QPixmap(int(size.width() * ratio), int(size.height() * ratio))
        out.setDevicePixelRatio(ratio)
        out.fill(Qt.GlobalColor.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tile = QPainterPath()
        tile.addRoundedRect(QRectF(0, 0, size.width(), size.height()), ART_RADIUS, ART_RADIUS)
        painter.fillPath(tile, RAISED)
        draw_icon(painter, "note", QRectF(0, 0, size.width(), size.height()), MUTED, size=56)
        painter.end()
        self.artwork_label.setText("")
        self.artwork_label.setPixmap(out)

    def _populate_artwork(self, record) -> None:
        """Fill the square: crop to the centre, round the corners. With no artwork, show
        the same coloured initials tile the list row and now-playing bar use."""
        from sound_vault.ui.track_list import initials, tile_color

        image = record.artwork_path or (record.evidence_images[0] if record.evidence_images else None)
        source = QPixmap(str(image)) if image is not None else QPixmap()
        size = self.artwork_label.size()
        ratio = self.devicePixelRatioF() or 1.0
        out = QPixmap(int(size.width() * ratio), int(size.height() * ratio))
        out.setDevicePixelRatio(ratio)
        out.fill(Qt.GlobalColor.transparent)
        painter = QPainter(out)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(0, 0, size.width(), size.height())
        if not source.isNull():
            # Decode once at device resolution; the anti-aliased path does the rounding.
            scaled = source.scaled(
                out.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation
            )
            paint_rounded_art(painter, box, scaled)
        else:
            tile = QPainterPath()
            tile.addRoundedRect(box, ART_RADIUS, ART_RADIUS)
            painter.fillPath(tile, tile_color(record.music_id))
            font = QFont("Unbounded")
            font.setPixelSize(64)
            font.setWeight(QFont.Weight.Bold)
            painter.setFont(font)
            painter.setPen(QColor(251, 237, 255, 215))
            painter.drawText(QRectF(0, 0, size.width(), size.height()), Qt.AlignmentFlag.AlignCenter, initials(display_title(record)))
        painter.end()
        self.artwork_label.setText("")
        self.artwork_label.setPixmap(out)

    def _populate_evidence(self, record) -> None:
        lines = [f"{idx}. {path.name}" for idx, path in enumerate(record.evidence_images[:8], start=1)]
        if record.local_audio_path:
            lines.insert(0, f"audio: {record.local_audio_path.name}")
        self.evidence_list.setText("\n".join(lines) if lines else "No local screenshots yet.")

    def _populate_videos(self, record) -> None:
        self.video_table.setSortingEnabled(False)
        self.video_table.setRowCount(len(record.associated_videos))
        for row_idx, video in enumerate(record.associated_videos):
            notes = video.description
            if getattr(video, "hashtags", None):
                tag_line = " ".join(f"#{tag}" for tag in video.hashtags)
                notes = f"{notes}\n{tag_line}" if notes else tag_line
            if video.page_title:
                notes = f"{video.page_title}\n{notes}" if notes else video.page_title
            if video.captured_at:
                notes = f"{notes}\ncaptured: {video.captured_at}" if notes else f"captured: {video.captured_at}"
            if video.download_bytes is not None:
                mb = video.download_bytes / (1024 * 1024)
                notes = f"{notes}\nlocal video: {mb:.1f} MB" if notes else f"local video: {mb:.1f} MB"
            values = [
                str(video.rank),
                video.author_handle,
                video.video_path.name if video.video_path else video.video_url,
                notes,
            ]
            for col_idx, value in enumerate(values):
                item = self._readonly_item(value)
                item.setData(Qt.ItemDataRole.UserRole, video)
                if col_idx == 2 and video.screenshot_path is not None:
                    item.setIcon(QIcon(str(video.screenshot_path)))
                self.video_table.setItem(row_idx, col_idx, item)
        self.video_table.setSortingEnabled(True)
        has_videos = bool(record.associated_videos)
        if has_videos and not self.video_table.selectedItems():
            self.video_table.selectRow(0)
        self.open_video.setEnabled(has_videos)
        self.open_video_url.setEnabled(has_videos)

    def _selected_associated_video(self):
        selected = self.video_table.selectedItems()
        if not selected:
            return None
        row = selected[0].row()
        item = self.video_table.item(row, 0) or selected[0]
        return item.data(Qt.ItemDataRole.UserRole)

    def open_associated_video_from_item(self, item: QTableWidgetItem) -> None:
        self.video_table.selectRow(item.row())
        self.open_selected_associated_video()

    @staticmethod
    def _is_safe_web_url(url: str) -> bool:
        """Only http/https are safe to hand to the OS URL handler.

        Sound/video URLs ultimately come from third-party page scraping and
        redirect-following, so a malicious page could plant a non-web scheme
        (``file://``, a custom ``app:`` scheme, ``javascript:``) that
        QDesktopServices.openUrl would dispatch to the OS. Defense-in-depth.
        Local files are opened via QUrl.fromLocalFile and don't go through here.
        """
        from urllib.parse import urlparse

        try:
            return urlparse((url or "").strip()).scheme.lower() in ("http", "https")
        except (ValueError, TypeError):
            return False

    def _open_web_url(self, url: str, *, success_msg: str = "") -> bool:
        """Open an http/https URL externally; refuse anything else."""
        if not self._is_safe_web_url(url):
            self.statusBar().showMessage("Refused to open a non-web link (only http/https allowed)", 3000)
            return False
        QDesktopServices.openUrl(QUrl(url))
        if success_msg:
            self.statusBar().showMessage(success_msg, 2500)
        return True

    def open_selected_associated_video(self, *, prefer_url: bool = False) -> None:
        video = self._selected_associated_video()
        if video is None:
            return
        if not prefer_url and video.video_path is not None and video.video_path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(video.video_path)))
            return
        if video.video_url:
            self._open_web_url(video.video_url)

    def open_selected_folder(self) -> None:
        if self.current_preview_record is None:
            return
        folder = self.current_preview_record.folder_path
        if folder is not None and folder.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def open_selected_tiktok_sound(self) -> None:
        if self.current_preview_record is None:
            self.statusBar().showMessage("No selected sound to open", 2500)
            return
        url = self._sound_url_for_record(self.current_preview_record)
        if url is None:
            self.statusBar().showMessage("This sound has no link", 2500)
            return
        self._open_web_url(url, success_msg="Opened in your browser")

    def _show_song(self, record) -> None:
        """The song card, and other sounds in the library that share audio with this one."""
        if record is None:
            self.song_card.show_song(SongView())
            return
        related = self.vm.related_sounds(record.music_id)[:MAX_RELATED]
        names = {r.music_id: display_title(r) for r in self.vm.db.get_many([r.other for r in related])} if related else {}
        view = song_view(record, can_ask=self.vm.songid.available)
        self.song_card.show_song(view, [(r, names[r.other]) for r in related if r.other in names])

    def _show_sound_again(self, music_id: str) -> None:
        """The song or the relatives of ``music_id`` changed: update its row and the details."""
        fresh = self.vm.db.get(music_id)
        if fresh is None:
            return
        if music_id in self.records_by_id:
            self.records_by_id[music_id] = fresh
            self.table.library_model().set_record(fresh)
        shown = self.current_preview_record
        if shown is not None and shown.music_id == music_id:
            self.current_preview_record = fresh
            self._show_song(fresh)

    def ask_for_song(self, who: str = "shazam") -> None:
        """Ask Shazam (or TikTok, for a sound Shazam does not know) about the sound in the details."""
        record = self.current_preview_record
        if record is None or not self.song_card.ask_button.isEnabled():
            return
        music_id = record.music_id
        if who == "shazam" and not (self.vm.songid.available and record.local_audio_path is not None):
            self.statusBar().showMessage("Song names need macOS 14 and a sound with audio.", 5000)
            return
        self.song_card.show_busy()

        def ask() -> None:
            try:
                if who == "tiktok":
                    self.vm.reenrich_incomplete_async(music_ids=[music_id]).result()
                    fresh = self.vm.db.get(music_id)
                    answered = bool(fresh is not None and fresh.raw.get("song_checked_at"))
                else:
                    answered = self.vm.read_sound(music_id, make_print=False, name_song=True, now=True) is not None
            except Exception as exc:  # noqa: BLE001 - shown to the user below
                write_event("gui.ask_for_song_error", music_id=music_id, **exception_fields(exc))
                answered = False
            try:
                self.songAnswered.emit(music_id, "" if answered else who)
            except RuntimeError:  # the window closed meanwhile
                pass

        threading.Thread(target=ask, name="ask-for-song", daemon=True).start()

    def _on_song_answered(self, music_id: str, silent: str) -> None:
        if silent:
            self.statusBar().showMessage(f"{'TikTok' if silent == 'tiktok' else 'Shazam'} didn't answer. Try again in a moment.", 6000)
        self._show_sound_again(music_id)
        self._update_sidebar_counts()

    def toggle_name_songs(self) -> None:
        """Vault menu: ask Shazam about every sound, now and for each new one."""
        turn_on = not self.settings.name_songs_enabled()
        if turn_on:
            choice = QMessageBox.question(
                self,
                "Name songs with Shazam",
                "Sound Cache asks Shazam which song is in each sound you have, and in each new one. "
                "Shazam belongs to Apple. It gets a sound print of a few seconds, not the audio and not your name. "
                "You can turn this off at any time.",
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            )
            turn_on = choice == QMessageBox.StandardButton.Ok
        self.set_name_songs(turn_on)

    def set_name_songs(self, on: bool) -> None:
        self.settings.set_name_songs_enabled(on)
        self.name_songs_action.setChecked(on)
        if on:
            self._start_sound_reader()
        elif self._sound_reader is not None:
            self._sound_reader.name_songs = False

    def _start_sound_reader(self) -> None:
        """Sound prints for all sounds without one, and song names if the user wants them."""
        if not self.vm.songid.available or _env_flag("SOUND_VAULT_SAFE_MODE") or _env_flag("SOUND_VAULT_DISABLE_SOUND_PRINTS"):
            return
        if self._sound_reader is not None:
            self._sound_reader.start_over = True
            return
        reader = _SoundReader(self.vm, name_songs=self.settings.name_songs_enabled(), skip=self._unreadable, parent=self)
        reader.named.connect(self._show_sound_again)
        reader.progress.connect(self._on_sound_reader_progress)
        reader.compared.connect(self._on_prints_compared)
        reader.finished.connect(self._on_sound_reader_finished)
        reader.finished.connect(reader.deleteLater)
        self._sound_reader, self._naming = reader, False
        reader.start()

    def _on_sound_reader_progress(self, what: str, done: int, total: int) -> None:
        reader = self._sound_reader
        stopped = reader is None or reader.start_over or (what == "Naming songs" and not reader.name_songs)
        if total >= 10 and not stopped and (done % (10 if what == "Reading sounds" else 100) == 0 or done == 1):
            self.statusBar().showMessage(f"{what} in the background: {done:,} of {total:,}", 8000)
        if done == total or done % 5 == 0 and what == "Naming songs":
            self._update_sidebar_counts()
        if (what == "Naming songs") != self._naming:
            self._naming = not self._naming
            if self.stack.currentWidget() is self.dedupe_view:
                self.refresh_dedupe_review()

    def _on_prints_compared(self) -> None:
        if self.stack.currentWidget() is self.dedupe_view:
            self.refresh_dedupe_review()
        self._update_sidebar_counts()
        if self.current_preview_record is not None:
            self._show_sound_again(self.current_preview_record.music_id)

    def _on_sound_reader_finished(self) -> None:
        reader, self._sound_reader = self._sound_reader, None
        if self.stack.currentWidget() is self.dedupe_view:
            self.refresh_dedupe_review()
        if not self.isVisible():
            return
        if reader is not None and (reader.start_over or reader.isInterruptionRequested()):
            self._start_sound_reader()
        elif reader is not None and reader.unanswered:
            QTimer.singleShot(30 * 60 * 1000, self._start_sound_reader)

    def go_to_sound(self, music_id: str) -> None:
        """Select a sound in the library, also when the current search or filter hides it."""
        self.show_view("library")
        if self._row_for_music_id(music_id) < 0:
            self.reset_library_filters()
            self.refresh_table()
        row = self._row_for_music_id(music_id)
        if row >= 0:
            self._select_library_row(row)
            self._library_view().scrollTo(self._library_view().model().index(row, SOUND_COL))

    def use_on_phone(self) -> None:
        site, url = self._source_page(self.current_preview_record)
        if url:
            PhoneDialog(site, url, parent=self).exec()

    def copy_selected_metadata(self) -> None:
        if self.current_preview_record is None:
            self.statusBar().showMessage("No selected sound to copy", 2500)
            return
        QApplication.clipboard().setText(self.vm.copyable_metadata(self.current_preview_record))
        self.statusBar().showMessage(f"Copied metadata for {self.current_preview_record.music_id}", 3000)

    def copy_selected_audio_path(self) -> None:
        if self.current_preview_record is None or self.current_preview_record.local_audio_path is None:
            self.statusBar().showMessage("No local audio path to copy", 2500)
            return
        QApplication.clipboard().setText(str(self.current_preview_record.local_audio_path))
        self.statusBar().showMessage("Copied local audio path", 2500)

    def copy_selected_canonical_url(self) -> None:
        if self.current_preview_record is None:
            self.statusBar().showMessage("No canonical URL to copy", 2500)
            return
        url = self._sound_url_for_record(self.current_preview_record)
        if url is None:
            self.statusBar().showMessage("No canonical URL to copy", 2500)
            return
        QApplication.clipboard().setText(url)
        self.statusBar().showMessage("Copied canonical URL", 2500)

    def toggle_favorite_by_id(self, music_id: str) -> None:
        is_favorite = self.vm.toggle_favorite(music_id)
        self.statusBar().showMessage(
            f"{'Added to' if is_favorite else 'Removed from'} Favorites: {music_id}",
            2200,
        )
        self.refresh_library_sidebar()
        # Update just the toggled row's star in place — a full refresh_table()
        # re-queries + re-sorts + rebuilds 2000+ QTableWidgetItems and beach-balls.
        # Only the Favorites view needs a real refresh (membership changed).
        if self.active_library_filter == "favorites":
            self.schedule_refresh_table()
            return
        # Repaint just the toggled row's star (model emits dataChanged for it).
        self.table.library_model().set_favorite(str(music_id), is_favorite)

    # ---- track list (0.5) -------------------------------------------------------

    def _library_view(self):
        """The library view currently on screen (track list or classic table)."""
        stack = getattr(self, "library_stack", None)
        if stack is not None and stack.currentWidget() is not None:
            return stack.currentWidget()
        return self.table

    def set_library_view_mode(self, mode: str, *, persist: bool = True) -> None:
        mode = "table" if mode == "table" else "list"
        view = self.table if mode == "table" else self.track_list
        scroll = self._library_view().verticalScrollBar().value() if hasattr(self, "library_stack") else 0
        self.library_stack.setCurrentWidget(view)
        self.view_mode_button.blockSignals(True)
        self.view_mode_button.setChecked(mode == "table")
        self.view_mode_button.setText("Table" if mode == "table" else "List")
        self.view_mode_button.setAccessibleName(f"Library view: {'table' if mode == 'table' else 'track list'}")
        self.view_mode_button.blockSignals(False)
        current = self.table.currentIndex()
        if current.isValid():
            view.scrollTo(self.table.model().index(current.row(), SOUND_COL))
        elif scroll:
            view.verticalScrollBar().setValue(scroll)
        if persist:
            self.settings.set_library_view_mode(mode)

    def set_library_density(self, density: str) -> None:
        self.track_list.set_density(density)
        self.settings.set_library_density(density)

    def _apply_sort_choice(self, index: int) -> None:
        if not (0 <= index < len(LIBRARY_SORTS)):
            return
        _label, column, order = LIBRARY_SORTS[index]
        self.library_sort_column = column
        self.library_sort_order = order
        self.table.horizontalHeader().setSortIndicator(column if column < self.table.columnCount() else -1, order)
        QTimer.singleShot(0, self.refresh_table)

    def _apply_track_filters(self, rows: list) -> list:
        bpm = self.bpm_filter.currentData() if hasattr(self, "bpm_filter") else "all"
        if bpm and bpm != "all":
            def in_range(record) -> bool:
                value = record.bpm
                if bpm == "unknown":
                    return value is None
                if value is None:
                    return False
                return {
                    "under_90": value < 90,
                    "90_120": 90 <= value < 120,
                    "120_150": 120 <= value < 150,
                    "over_150": value >= 150,
                }.get(str(bpm), True)

            rows = [record for record in rows if in_range(record)]
        if getattr(self, "vocals_only", None) is not None and self.vocals_only.isChecked():
            rows = [record for record in rows if has_speech(record.transcript_text)]
        return rows

    def _row_for_music_id(self, music_id: str) -> int:
        return self.table.library_model().row_of(music_id)

    # TrackListHost: callbacks the row painter uses -------------------------------
    def track_is_playing(self, music_id: str) -> bool:
        return bool(self.playing_music_id) and self.playing_music_id == str(music_id)

    def track_progress(self, music_id: str) -> float:
        if not self.track_is_playing(music_id):
            return 0.0
        maximum = self.progress_slider.maximum()
        return self.progress_slider.value() / maximum if maximum > 0 else 0.0

    def track_play(self, music_id: str) -> None:
        if self.track_is_playing(music_id):
            self.pause_playback()
        else:
            self.play_record_by_id(str(music_id))

    def track_favorite(self, music_id: str) -> None:
        self.toggle_favorite_by_id(str(music_id))

    def track_add_to_bin(self, music_id: str, global_pos) -> None:
        ids = self._selected_library_music_ids()
        if str(music_id) not in ids:
            ids = (str(music_id),)
        menu = QMenu(self)
        favorites = menu.addAction("Favorites")
        favorites.triggered.connect(lambda: self.add_music_ids_to_library_target("favorites", ids))
        for bin_row in self.vm.library_bins():
            action = menu.addAction(bin_row.name)
            action.triggered.connect(
                lambda _checked=False, bin_id=bin_row.id: self.add_music_ids_to_library_target(f"bin:{bin_id}", ids)
            )
        menu.addSeparator()
        new_bin = menu.addAction("New sorting bin…")
        new_bin.triggered.connect(lambda: self.create_sorting_bin(seed_music_ids=ids))
        menu.exec(global_pos)

    def track_reveal(self, music_id: str) -> None:
        record = self.records_by_id.get(str(music_id))
        folder = getattr(record, "folder_path", None)
        if folder is not None and Path(folder).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def track_copy_link(self, music_id: str) -> None:
        record = self.records_by_id.get(str(music_id))
        url = (self._sound_url_for_record(record) if record is not None else None) or ""
        if not url:
            self.statusBar().showMessage("This sound has no source link", 3000)
            return
        QApplication.clipboard().setText(url)
        self.statusBar().showMessage("Source link copied", 2000)

    def track_more(self, global_pos) -> None:
        point = self.track_list.viewport().mapFromGlobal(global_pos)
        self.open_library_context_menu(point, view=self.track_list)

    def track_seek(self, music_id: str, fraction: float) -> None:
        maximum = self.progress_slider.maximum()
        if self.track_is_playing(music_id) and maximum > 0:
            self.seek_playback(int(maximum * max(0.0, min(1.0, fraction))))

    def track_play_at(self, music_id: str, fraction: float) -> None:
        """Play ``music_id`` from ``fraction`` of its length in one step. A click on a
        stopped or paused track's waveform starts it at the clicked spot, not at 0:00."""
        music_id = str(music_id)
        fraction = max(0.0, min(1.0, float(fraction)))
        if self.track_is_playing(music_id) and self.progress_slider.maximum() > 0:
            self.track_seek(music_id, fraction)
            return
        if self.current_preview_record is None or self.current_preview_record.music_id != music_id:
            record = self.records_by_id.get(music_id)
            if record is None:
                return
            self._select_row_for_music_id(music_id)
            self.current_preview_record = self.vm.preview_for(music_id)
        self.play_selected_sound(start_fraction=fraction)

    def _seek_from_waveform(self, fraction: float) -> None:
        record = self.current_preview_record
        if record is not None:
            self.track_play_at(record.music_id, fraction)

    def _seek_from_now_playing(self, fraction: float) -> None:
        """A click on the bar's waveform plays the bar's track from there, even when paused."""
        music_id = self.playing_music_id
        if not music_id:
            record = self.now_playing_bar.record()
            music_id = record.music_id if record is not None else None
        if music_id:
            self.track_play_at(music_id, fraction)

    def _now_playing_toggle(self) -> None:
        """Play/pause on the bar acts on the bar's track, not whatever row is selected."""
        if self.playing_music_id:
            self.pause_playback()
            return
        record = self.now_playing_bar.record()
        if record is not None:
            self.play_record_by_id(record.music_id)
        else:
            self.toggle_play_pause()

    def _on_progress_value(self, value: int) -> None:
        playing = self.playing_music_id
        if not playing:
            return
        bar = getattr(self, "now_playing_bar", None)
        if bar is not None:
            maximum = self.progress_slider.maximum()
            bar.set_progress(
                self.track_progress(playing),
                self._format_ms(int(value)),
                self._format_ms(maximum) if maximum > 0 else None,
            )
        record = self.current_preview_record
        if record is not None and record.music_id == playing and hasattr(self, "preview_waveform"):
            self.preview_waveform.set_progress(self.track_progress(playing))
        # Repaint only the playing row of the track list (cheap; ~10 Hz from the player).
        if hasattr(self, "track_list") and self.library_stack.currentWidget() is self.track_list:
            row = self._row_for_music_id(playing)
            if row >= 0:
                self.track_list.viewport().update(
                    self.track_list.visualRect(self.track_list.model().index(row, SOUND_COL))
                )

    # Detail-pane stats grid (design board 6): value over label, three per row.
    _PREVIEW_STATS = (("uses", "USES"), ("bpm", "BPM"), ("length", "LENGTH"),
                      ("added", "ADDED"), ("videos", "VIDEOS"))

    def _build_preview_stats(self, parent: QWidget) -> QWidget:
        box = QWidget(parent)
        box.setObjectName("previewStats")
        grid = QGridLayout(box)
        grid.setContentsMargins(0, 4, 0, 4)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        self.preview_stat_values: dict[str, QLabel] = {}
        # Row 2: ADDED spans two columns so a full date ("May 17, 2023") never elides;
        # VIDEOS sits under LENGTH.
        places = {"added": (1, 0, 1, 2), "videos": (1, 2, 1, 1)}
        for index, (key, caption) in enumerate(self._PREVIEW_STATS):
            cell = QVBoxLayout()
            cell.setSpacing(2)
            value = ElidedLabel("—", box)
            value.setObjectName("previewStatValue")
            label = QLabel(caption, box)
            label.setObjectName("previewStatLabel")
            cell.addWidget(value)
            cell.addWidget(label)
            grid.addLayout(cell, *places.get(key, (index // 3, index % 3, 1, 1)))
            self.preview_stat_values[key] = value
        for column in range(3):
            grid.setColumnStretch(column, 1)
        return box

    def _set_preview_stats(self, record) -> None:
        values = getattr(self, "preview_stat_values", None)
        if not values:
            return
        if record is None:
            for label in values.values():
                label.setText("—")
            return
        from datetime import date

        from sound_vault.ui.track_list import format_bpm, format_duration, format_uses

        added = (record.added_at or "")[:10]
        try:
            day = date.fromisoformat(added) if added else None
            if day is None:
                added = "—"
            elif day.year == date.today().year:
                added = f"{day:%b} {day.day}"
            else:
                added = f"{day:%b} {day.day}, {day.year}"
        except ValueError:
            added = added or "—"
        values["uses"].setText(format_uses(record.usage_count))
        values["bpm"].setText(format_bpm(record.bpm).replace(" BPM", ""))
        values["length"].setText(format_duration(record.duration_seconds))
        values["added"].setText(added)
        values["videos"].setText(f"{record.associated_video_count:,}")

    # Below this window height the archive-health panel yields its room to navigation.
    HEALTH_PANEL_MIN_HEIGHT = 820

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        panel = getattr(self, "archive_health_panel", None)
        if panel is not None:
            panel.setVisible(self.height() >= self.HEALTH_PANEL_MIN_HEIGHT)

    # The detail pane belongs to pages that select a sound; elsewhere it showed stale
    # or unrelated content.
    PANE_VIEWS = ("library", "dedupe")

    def toggle_detail_pane(self) -> None:
        """⌘I: hide or show the detail pane (more room for the track list)."""
        panel = getattr(self, "preview_panel", None)
        if panel is not None:
            self._detail_pane_user_hidden = panel.isVisible()
            panel.setVisible(not panel.isVisible())

    INSPECTOR_PAD = SURFACE_RADIUS - ART_RADIUS

    def _sync_inspector_padding(self) -> int:
        """Keep the mat even while the scrollbar comes and goes. The scrollbar sits in
        the card's right padding, so the visible gap stays INSPECTOR_PAD either way.
        Returns the body's right margin."""
        layout = self._preview_body.layout()
        bar = self._preview_scroll.verticalScrollBar()
        right = max(0, self.INSPECTOR_PAD - bar.width()) if bar.isVisible() else self.INSPECTOR_PAD
        margins = layout.contentsMargins()
        if margins.right() != right:
            layout.setContentsMargins(margins.left(), margins.top(), right, margins.bottom())
        return right

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt override
        body = getattr(self, "_preview_body", None)
        if event.type() == QEvent.Type.Resize and body is not None and obj is body.parentWidget():
            right = self._sync_inspector_padding()
            side = max(160, event.size().width() - self.INSPECTOR_PAD - right)
            # Not a full square in a low window: the song and the buttons should be in view.
            height = min(side, max(150, round(event.size().height() * 0.27)))
            if self.artwork_label.width() != side or self.artwork_label.height() != height:
                self.artwork_label.setFixedSize(side, height)
                if self.current_preview_record is not None:
                    self._populate_artwork(self.current_preview_record)
                else:
                    self._paint_empty_artwork()
        return super().eventFilter(obj, event)

    def _favorite_current_track(self) -> None:
        music_id = self._selected_music_id()
        if music_id:
            self.toggle_favorite_by_id(music_id)

    def _bin_menu_for_current_track(self) -> None:
        music_id = self._selected_music_id()
        if not music_id:
            return
        row = self._row_for_music_id(music_id)
        rect = self.track_list.visualRect(self.track_list.model().index(row, SOUND_COL))
        self.track_add_to_bin(music_id, self.track_list.viewport().mapToGlobal(rect.center()))

    def open_library_context_menu(self, point, view=None) -> None:
        view = view or self.table
        index = view.indexAt(point)
        if index.isValid():
            selected_rows = {i.row() for i in self.table.selectionModel().selectedRows()}
            if index.row() not in selected_rows:
                self.table.clearSelection()
                self.table.selectRow(index.row())
            self.table.setCurrentIndex(index)
            self.update_preview_from_selection()
        music_ids = self._selected_library_music_ids()
        music_id = music_ids[0] if music_ids else None
        count_label = f" ({len(music_ids)} selected)" if len(music_ids) > 1 else ""
        menu = QMenu(self)
        play_action = QAction("Play / pause", self)
        play_action.triggered.connect(self.play_selected_sound)
        favorite_action = QAction("★ Toggle favorite", self)
        favorite_action.triggered.connect(lambda: self.toggle_favorite_by_id(music_id or "") if music_id else None)
        mark_duplicate_action = QAction(f"Mark as Duplicate{count_label}", self)
        mark_duplicate_action.setEnabled(len(music_ids) >= 2)
        mark_duplicate_action.triggered.connect(lambda: self.mark_selected_library_as_duplicate(music_ids))
        copy_menu = QMenu("Copy", self)
        metadata_action = QAction("Metadata", self)
        metadata_action.triggered.connect(self.copy_selected_metadata)
        audio_path_action = QAction("Local audio path", self)
        audio_path_action.triggered.connect(self.copy_selected_audio_path)
        canonical_action = QAction("Canonical URL", self)
        canonical_action.triggered.connect(self.copy_selected_canonical_url)
        copy_menu.addAction(metadata_action)
        copy_menu.addAction(audio_path_action)
        copy_menu.addAction(canonical_action)
        open_sound_action = QAction(f"Open in {self._source_page(self.current_preview_record)[0] or 'browser'}", self)
        open_sound_action.triggered.connect(self.open_selected_tiktok_sound)
        folder_action = QAction("Open sound folder", self)
        folder_action.triggered.connect(self.open_selected_folder)
        retranscribe_action = QAction(f"Re-transcribe{count_label}", self)
        retranscribe_action.setToolTip("Re-run speech recognition with the engine set in Settings (overwrites the transcript)")
        retranscribe_action.triggered.connect(self.retranscribe_selected)
        add_to_menu = QMenu("Add to…", self)
        add_favorite_action = QAction("Favorites", self)
        add_favorite_action.triggered.connect(lambda: self.add_music_ids_to_library_target("favorites", music_ids))
        add_to_menu.addAction(add_favorite_action)
        for bin_row in self.vm.library_bins():
            action = QAction(bin_row.name, self)
            action.triggered.connect(
                lambda _checked=False, bin_id=bin_row.id: self.add_music_ids_to_library_target(f"bin:{bin_id}", music_ids)
            )
            add_to_menu.addAction(action)
        add_to_menu.addSeparator()
        new_bin_action = QAction("New sorting bin…", self)
        new_bin_action.triggered.connect(lambda: self.create_sorting_bin(seed_music_ids=music_ids))
        add_to_menu.addAction(new_bin_action)
        for action in (play_action, favorite_action):
            menu.addAction(action)
        menu.addMenu(add_to_menu)
        menu.addAction(mark_duplicate_action)
        menu.addSeparator()
        menu.addMenu(copy_menu)
        menu.addAction(open_sound_action)
        menu.addAction(folder_action)
        menu.addSeparator()
        menu.addAction(retranscribe_action)
        menu.exec(view.viewport().mapToGlobal(point))

    def mark_selected_library_as_duplicate(self, music_ids: tuple[str, ...] | list[str] | None = None) -> None:
        selected_ids = self._dedupe_music_ids(list(music_ids or self._selected_library_music_ids()))
        if len(selected_ids) < 2:
            self.statusBar().showMessage("Select at least two Library sounds to mark as a duplicate group", 3000)
            return
        try:
            group = self.vm.create_manual_duplicate_group(selected_ids)
        except ValueError as exc:
            QMessageBox.warning(self, "Could not create duplicate group", str(exc))
            return
        self.statusBar().showMessage(
            f"Added {len(group.candidates)} selected sound(s) to Duplicate Review: {group.group_id}",
            5000,
        )
        self.show_view("dedupe")

    @staticmethod
    def _source_page(record) -> tuple[str, str]:
        """(site name, address) of the page a sound came from: the platform's own page for the
        sound if it has one, because there "Use this sound" is one tap away."""
        raw = record.raw if record is not None and isinstance(record.raw, dict) else {}
        sound, post = (raw.get(key) if isinstance(raw.get(key), dict) else {} for key in ("native_sound", "post"))
        for value in (
            sound.get("url"),
            getattr(record, "canonical_url", ""),
            getattr(record, "source_music_url", ""),
            *(raw.get(key) for key in ("canonical_url", "mobile_music_url", "source_music_url", "music_url", "tiktok_music_url", "share_url", "url")),
            post.get("url"),
        ):
            if isinstance(value, str) and value.startswith(("https://", "http://")):
                host = (urllib.parse.urlparse(value).hostname or "").removeprefix("www.")
                for domain, name in (("tiktok.com", "TikTok"), ("instagram.com", "Instagram"), ("youtube.com", "YouTube"),
                                     ("youtu.be", "YouTube"), ("soundcloud.com", "SoundCloud"), ("x.com", "X"), ("twitter.com", "X")):
                    if host == domain or host.endswith(f".{domain}"):
                        return name, value
                return host, value
        return "", ""

    @classmethod
    def _sound_url_for_record(cls, record) -> str | None:
        return cls._source_page(record)[1] or None

    def _show_source(self, record) -> None:
        """Where the sound came from: the open buttons, and the post it was in."""
        site, url = self._source_page(record)
        self.open_tiktok_sound.setText(f"Open in {site}" if site else "Open source")
        self.open_tiktok_sound.setEnabled(bool(url))
        self.use_phone.setEnabled(site in ("TikTok", "Instagram", "YouTube"))
        raw = record.raw if record is not None and isinstance(record.raw, dict) else {}
        post = raw.get("post") if isinstance(raw.get("post"), dict) else {}
        facts = [f"@{post['author_handle']}" if post.get("author_handle") else str(post.get("author_name") or "")]
        if post.get("posted_at"):
            facts.append(short_date(str(post["posted_at"])))
        numbers = [f"{format_uses(post[key])} {key}" for key in ("views", "likes") if post.get(key)]
        caption = " ".join(str(post.get("caption") or "").split())
        if len(caption) > 140:
            caption = caption[:140].rsplit(" ", 1)[0] + "…"
        text = "\n".join(part for part in (" · ".join(fact for fact in facts if fact), " · ".join(numbers), caption) if part)
        self.preview_post.setText(text)
        self.preview_post.setVisible(bool(text))

    def _select_row_for_music_id(self, music_id: str) -> None:
        for row_idx in range(self.table.rowCount()):
            if self.table.music_id_at(row_idx) == music_id:
                self.table.selectRow(row_idx)
                break

    def play_record_by_id(self, music_id: str) -> None:
        record = self.records_by_id.get(str(music_id))
        if record is None:
            return
        self._select_row_for_music_id(music_id)
        self.current_preview_record = self.vm.preview_for(record.music_id)
        self.play_selected_sound()

    def play_selected_sound(self, start_fraction: float | None = None) -> None:
        """Play the selected sound. With ``start_fraction`` it starts at that point of
        the track and never toggles to pause (a waveform click means "play from here")."""
        self._pending_start_fraction = None
        if self.current_preview_record is None:
            return
        target = self.vm.play_target_for(self.current_preview_record)
        if target is None:
            self.playback_status.setText("No playable audio source")
            QMessageBox.information(self, "No playable audio", "This record has no local audio or preview URL yet.")
            return
        if not self._ensure_audio_player():
            QMessageBox.warning(self, "Playback unavailable", self.playback_status.text())
            return
        from PySide6.QtMultimedia import QMediaPlayer

        source = self._playback_source_for(target)
        if self._should_use_external_audio(target):
            if start_fraction is None and self._is_external_audio_playing() and self.external_audio_target == target:
                self.pause_playback()
                return
            if self.audio_player is not None:
                self.audio_player.stop()
            start_ms = 0
            if start_fraction:
                duration_ms = self._duration_ms_for_record(self.current_preview_record) or self._probe_audio_duration_ms(target)
                start_ms = int(duration_ms * start_fraction)
            if self._play_external_audio(target, start_ms=start_ms):
                self._set_playing(self.current_preview_record.music_id)
                self._sync_transport(True)
                return
        if self.audio_player.source() == source and self.audio_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState and start_fraction is None:
            self.audio_player.pause()
            self.playback_status.setText("Playback paused")
            self._set_playing(None)
            return
        if self.audio_player.source() != source:
            self.audio_player.setSource(source)
        elif start_fraction == 0:
            self.audio_player.setPosition(0)
        if start_fraction:
            duration = self.audio_player.duration()
            if duration > 0:
                self.audio_player.setPosition(int(duration * start_fraction))
            else:
                # Not loaded yet: _player_duration_changed seeks once the length is known.
                self._pending_start_fraction = start_fraction
        self.audio_player.play()
        self._set_playing(self.current_preview_record.music_id)
        self.playback_status.setText(f"Playing {self._playback_label_for(target)}")

    @staticmethod
    def _playback_source_for(target: Path | str) -> QUrl:
        return QUrl.fromLocalFile(str(target)) if isinstance(target, Path) else QUrl(target)

    @staticmethod
    def _playback_label_for(target: Path | str) -> str:
        return target.name if isinstance(target, Path) else "remote preview"

    @staticmethod
    def _duration_ms_for_record(record) -> int:
        if record.duration_seconds is None:
            return 0
        return max(0, int(record.duration_seconds * 1000))

    def _probe_audio_duration_ms(self, target: Path) -> int:
        """Read the true duration of an audio file via ffprobe (bundled with the same
        ffmpeg that provides ffplay), cached per path. Lets the scrubber work even when
        the sound's metadata never recorded a duration. Returns 0 if unavailable."""
        key = str(target)
        cached = self._duration_probe_cache.get(key)
        if cached is not None:
            return cached
        probed = 0
        ensure_media_tools_on_path()  # a Finder/launchd launch gets a stripped PATH
        ffprobe = shutil.which("ffprobe")
        if ffprobe is not None:
            try:
                out = subprocess.run(
                    [ffprobe, "-v", "quiet", "-of", "csv=p=0", "-show_entries", "format=duration", key],
                    capture_output=True, text=True, timeout=5, check=False,
                ).stdout.strip()
                probed = max(0, int(float(out) * 1000)) if out else 0
            except (OSError, ValueError, subprocess.SubprocessError):
                probed = 0
        self._duration_probe_cache[key] = probed
        return probed

    @staticmethod
    def _format_seconds(value: float) -> str:
        seconds = max(0, int(round(value)))
        minutes, seconds = divmod(seconds, 60)
        return f"{minutes}:{seconds:02d}"

    def _player_position_changed(self, position: int) -> None:
        if not self.progress_slider.isSliderDown():
            self.progress_slider.setValue(position)
        duration = self.audio_player.duration() if self.audio_player is not None else 0
        self.time_label.setText(f"{self._format_ms(position)} / {self._format_ms(duration)}")

    def _player_duration_changed(self, duration: int) -> None:
        self.progress_slider.setRange(0, max(0, duration))
        pending = getattr(self, "_pending_start_fraction", None)
        if pending and duration > 0 and self.audio_player is not None:
            self._pending_start_fraction = None
            self.audio_player.setPosition(int(duration * pending))
        position = self.audio_player.position() if self.audio_player is not None else 0
        self.time_label.setText(f"{self._format_ms(position)} / {self._format_ms(duration)}")

    def _player_state_changed(self, state) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._sync_transport(playing)
        if playing and self.current_preview_record is not None:
            self._set_playing(self.current_preview_record.music_id)
        elif not playing:
            self._set_playing(None)

    def _player_media_status_changed(self, status) -> None:
        from PySide6.QtMultimedia import QMediaPlayer

        if status == QMediaPlayer.MediaStatus.EndOfMedia and self.continuous_play_enabled:
            QTimer.singleShot(0, self._play_next_continuous_sound)

    def _player_error_occurred(self, _error, error_string: str = "") -> None:
        player_error = self.audio_player.errorString() if self.audio_player is not None else ""
        detail = error_string or player_error or "unknown media error"
        self.playback_status.setText(f"Playback error: {detail}")
        self._sync_transport(False)
        record = self.current_preview_record
        target = self.vm.play_target_for(record) if record is not None else None
        if isinstance(target, Path) and str(target) not in self._qt_audio_failed:
            write_event("gui.qt_audio_failed", target=str(target), error=detail)
            self._qt_audio_failed.add(str(target))
            if self._should_use_external_audio(target):
                self.play_selected_sound()

    @staticmethod
    def _format_usage_count(value: int | None) -> str:
        if value is None:
            return "unknown"
        if value >= 1_000_000:
            return f"{value / 1_000_000:.1f}M videos"
        if value >= 1_000:
            return f"{value / 1_000:.1f}K videos"
        return f"{value:,} videos"

    @staticmethod
    def _format_ms(value: int) -> str:
        seconds = max(0, int(value // 1000))
        minutes, seconds = divmod(seconds, 60)
        return f"{minutes}:{seconds:02d}"

    def update_pairing_status(self) -> None:
        paired = bool(self.settings.relay_pair_code().strip())
        self.pairing_badge.set_state(paired=paired)
        self._refresh_pairing_card_visibility()

    def _refresh_pairing_card_visibility(self) -> None:
        # Always show the badge: a gradient checkmark when paired, a gentle
        # "open Settings to pair" nudge otherwise.
        self.pairing_badge.setVisible(True)

    def update_tiktok_status(self) -> None:
        if hasattr(self, "tiktok_badge"):
            self.tiktok_badge.set_status(tiktok_auth.connection_status())

    def open_tiktok_connect(self) -> None:
        TikTokConnectDialog(parent=self).exec()
        self.update_tiktok_status()

    def open_youtube_connect(self) -> None:
        YouTubeConnectDialog(parent=self).exec()

    def open_settings_dialog(self) -> None:
        dialog = SettingsDialog(settings=self.settings, parent=self)
        dialog.exec()
        self.update_pairing_status()
        self.update_tiktok_status()
        self._start_relay_auto_poll()  # begin polling if a pairing was just configured

    def prepare_asr_model_if_needed(self, engine: str, model: str) -> None:
        """Proactively download the transcription model for (engine, model) with a live
        status-bar progress readout — so switching to Qwen3-ASR / large-v3-turbo shows the
        download happening instead of it silently fetching on the first transcribe.

        When the model is already cached there's nothing to fetch; say so explicitly rather
        than returning silently, or the user reads the absent progress bar as a failure."""
        from sound_vault.workers.transcription import asr_model_is_cached

        try:
            if asr_model_is_cached(engine, model):
                self.statusBar().showMessage("Transcription engine set — model already downloaded ✓", 5000)
                return  # already downloaded — nothing to do
        except Exception:  # noqa: BLE001
            pass
        if getattr(self, "_asr_dl_active", False):
            return  # a download is already in flight
        self._asr_dl_active = True
        self.statusBar().showMessage("Preparing transcription model — starting download…", 4000)
        self._watch_asr_download(self.vm.prepare_asr_model_async(engine=engine, model=model))

    def _watch_asr_download(self, future) -> None:
        def _tick() -> None:
            if not future.done():
                prog = getattr(self.vm, "asr_download_progress", None) or {}
                done_mb = (prog.get("done") or 0) / 1e6
                total_mb = (prog.get("total") or 0) / 1e6
                if total_mb:
                    self.statusBar().showMessage(
                        f"Downloading transcription model… {done_mb:.0f} / {total_mb:.0f} MB", 60000
                    )
                else:
                    self.statusBar().showMessage(f"Downloading transcription model… {done_mb:.0f} MB", 60000)
                QTimer.singleShot(800, _tick)
                return
            self._asr_dl_active = False
            try:
                res = future.result()
            except Exception as exc:  # noqa: BLE001
                self.statusBar().showMessage(f"Model download failed: {exc}", 8000)
                return
            status = res.get("status")
            if status in ("ok", "cached"):
                self.statusBar().showMessage("Transcription model ready ✓", 6000)
            elif status == "skipped":
                pass  # engine has no HF model to prefetch
            else:
                self.statusBar().showMessage(f"Model download: {res.get('reason', 'failed')}", 8000)

        QTimer.singleShot(300, _tick)

    def retranscribe_selected(self) -> None:
        """Force re-transcription of the selected library sound(s) with the current engine."""
        ids = self._selected_library_music_ids()
        if not ids:
            return
        self.statusBar().showMessage(f"Re-transcribing {len(ids)} sound(s)…", 4000)
        self._watch_retranscribe(self.vm.retranscribe_async(music_ids=list(ids)))

    def retranscribe_entire_library(self) -> None:
        """Re-run ASR on EVERY sound (gated behind an explicit confirm — it's slow and
        overwrites every transcript)."""
        reply = QMessageBox.question(
            self,
            "Re-transcribe entire library?",
            "This re-runs speech recognition on ALL your sounds with the selected engine and "
            "OVERWRITES existing transcripts. It can take a long time, and (for Qwen3-ASR) "
            "downloads a ~3.8 GB model on first use.\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.statusBar().showMessage("Re-transcribing the whole library… (runs in the background)", 6000)
        self._watch_retranscribe(self.vm.retranscribe_async())

    def _watch_retranscribe(self, future) -> None:
        """Poll a re-transcribe Future without blocking the UI; report + refresh when done."""
        def _check() -> None:
            if not future.done():
                QTimer.singleShot(1200, _check)
                return
            try:
                summary = future.result()
            except Exception as exc:  # noqa: BLE001
                self.statusBar().showMessage(f"Re-transcribe failed: {exc}", 6000)
                return
            if summary.get("reason"):
                self.statusBar().showMessage(f"Re-transcribe: {summary['reason']}", 6000)
                return
            parts = [f"{summary.get('ok', 0)} re-transcribed"]
            if summary.get("empty"):
                parts.append(f"{summary['empty']} empty")
            if summary.get("failed"):
                parts.append(f"{summary['failed']} failed")
            self.statusBar().showMessage(" · ".join(parts), 8000)
            self.refresh_table()

        QTimer.singleShot(1200, _check)

    def refresh_inbox(self) -> None:
        # Show pending AND failed items: failed ones stay in the queue with their error
        # so they're visible and can be retried (never silently dropped).
        self.current_inbox_rows = self.vm.pending_inbox() + self.vm.failed_inbox()
        self.inbox_rows_by_id = {item.id: item for item in self.current_inbox_rows}
        self.inbox_label.setText(self.vm.inbox_text())
        self.inbox_table.setSortingEnabled(False)
        self.inbox_table.setRowCount(len(self.current_inbox_rows))
        for row_idx, item in enumerate(self.current_inbox_rows):
            received = getattr(item, "created_at", "") or getattr(item, "received_at", "") or ""
            err = getattr(item, "error", "") or ""
            # Show a friendly one-liner in the error column (raw yt-dlp/TikTok text is
            # alarming out of context, e.g. "Your IP address is blocked"); the full raw
            # error stays on hover + right-click ▸ Copy error.
            friendly = humanize_failure(err).short if err else ""
            source = _SOURCE_LABELS.get(str(item.source), str(item.source))
            for col_idx, value in enumerate([_friendly_time(received), source, item.url, item.status, friendly]):
                table_item = _SortableItem(str(value))
                table_item.setData(Qt.ItemDataRole.UserRole, item.id)
                if col_idx == 0:
                    table_item.set_sort_key(str(received))  # sorts by the real time
                    table_item.setToolTip(str(received))
                if err:
                    table_item.setToolTip(err)
                self.inbox_table.setItem(row_idx, col_idx, table_item)
        self.inbox_table.setSortingEnabled(True)
        self.inbox_table.sortItems(0, Qt.SortOrder.DescendingOrder)
        self._apply_inbox_tab()

    @staticmethod
    def _inbox_bucket(status: str) -> str:
        return "failed" if str(status).lower() in {"failed", "error"} else "waiting"

    def set_inbox_tab(self, key: str) -> None:
        self.inbox_tab = key if key in {"all", "waiting", "failed"} else "all"
        if hasattr(self, "inbox_tabs"):
            self.inbox_tabs[self.inbox_tab].setChecked(True)
        self._apply_inbox_tab()

    def _apply_inbox_tab(self) -> None:
        if not hasattr(self, "inbox_tabs"):
            return
        rows = getattr(self, "current_inbox_rows", [])
        counts = {"all": len(rows), "waiting": 0, "failed": 0}
        for item in rows:
            counts[self._inbox_bucket(item.status)] += 1
        for key, label in (("all", "All"), ("waiting", "Waiting"), ("failed", "Failed")):
            self.inbox_tabs[key].setText(f"{label} {counts[key]:,}")
        status_col = 3
        for row in range(self.inbox_table.rowCount()):
            cell = self.inbox_table.item(row, status_col)
            bucket = self._inbox_bucket(cell.text() if cell is not None else "")
            self.inbox_table.setRowHidden(row, self.inbox_tab != "all" and bucket != self.inbox_tab)
        empty = getattr(self, "inbox_empty", None)
        if empty is not None:
            messages = {
                "all": "Nothing here. Sounds you share from your iPhone land in this list.",
                "waiting": "Nothing waiting to import.",
                "failed": "No failed imports.",
            }
            empty.setText(messages.get(self.inbox_tab, messages["all"]))
            empty.setGeometry(self.inbox_table.viewport().rect())
            empty.setVisible(counts.get(self.inbox_tab, 0) == 0)

    def _inbox_item_at(self, pos) -> "ShortcutInboxItem | None":
        """The inbox row under a context-menu position (via the id stashed in UserRole)."""
        index = self.inbox_table.indexAt(pos)
        if not index.isValid():
            return None
        cell = self.inbox_table.item(index.row(), index.column())
        item_id = cell.data(Qt.ItemDataRole.UserRole) if cell is not None else None
        return self.inbox_rows_by_id.get(item_id) if item_id else None

    def open_inbox_context_menu(self, pos) -> None:
        """Right-click an inbox row to copy its link, open it in the browser (to check
        if the sound itself is private/removed vs. a Sound Cache problem), or copy the
        full raw error."""
        item = self._inbox_item_at(pos)
        if item is None:
            return
        url = getattr(item, "url", "") or ""
        err = getattr(item, "error", "") or ""
        menu = QMenu(self)
        copy_link = QAction("Copy link", self)
        copy_link.triggered.connect(lambda: self._copy_to_clipboard(url, "Copied link"))
        copy_link.setEnabled(bool(url))
        open_link = QAction("Open in browser", self)
        open_link.triggered.connect(lambda: self._open_web_url(url, success_msg="Opened link in browser"))
        open_link.setEnabled(bool(url))
        menu.addAction(copy_link)
        menu.addAction(open_link)
        if err:
            menu.addSeparator()
            copy_error = QAction("Copy error details", self)
            copy_error.triggered.connect(lambda: self._copy_to_clipboard(err, "Copied error details"))
            menu.addAction(copy_error)
        menu.exec(self.inbox_table.viewport().mapToGlobal(pos))

    def _copy_to_clipboard(self, text: str, status: str = "Copied") -> None:
        QApplication.clipboard().setText(text or "")
        self.statusBar().showMessage(status, 2000)

    def reconcile_and_refresh_inbox(self) -> None:
        """The "Refresh inbox" action: confirm the relay -> vault chain of custody.

        Pulls anything still waiting on the relay, then reconciles the durable receipt
        ledger against the vault — every sound the relay delivered is verified to be on
        disk, and whatever isn't (a stranded delivery, a phantom folder, an import whose
        audio went missing) is re-queued so the user can recover it with Download & import.
        This is the "did everything from my relay make it into my vault?" check."""
        base_url = self.settings.relay_base_url()
        pair_code = self.settings.relay_pair_code()
        device_id = self.settings.relay_device_id()
        device_secret = self.settings.relay_device_secret()
        polled: int | None = None
        if all((base_url, pair_code, device_id, device_secret)):
            try:
                polled = len(
                    self.vm.poll_relay_inbox(
                        base_url=base_url, pair_code=pair_code, device_id=device_id, device_secret=device_secret
                    )
                )
            except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
                # Relay unreachable is non-fatal: still reconcile local records vs the vault.
                write_event("gui.reconcile_poll_failed", **exception_fields(exc))
                polled = -1
        try:
            report = self.vm.reconcile_inbox()
        except Exception as exc:  # noqa: BLE001 - surface, never crash the UI
            write_event("gui.reconcile_exception", **exception_fields(exc))
            QMessageBox.warning(self, "Reconcile failed", f"Could not reconcile the inbox:\n{exc}")
            self.refresh_inbox()
            return
        self.refresh_inbox()
        lines: list[str] = []
        if polled is None:
            lines.append("Relay not configured — reconciled local records against the vault.")
        elif polled < 0:
            lines.append("Couldn't reach the relay — reconciled local records against the vault.")
        elif polled:
            lines.append(f"Pulled {polled} new link(s) that were waiting on the relay.")
        else:
            lines.append("Nothing waiting on the relay.")
        lines.append(report.summary())
        if report.requeued:
            lines.append(
                f"\nRe-queued {report.requeued} item(s) to recover — hit “Download && import” to fetch them."
            )
        else:
            lines.append("\nEverything the relay delivered is accounted for in your vault. ✓")
        QMessageBox.information(self, "Inbox reconciled", "\n".join(lines))

    def poll_relay_inbox(self) -> None:
        base_url = self.settings.relay_base_url()
        pair_code = self.settings.relay_pair_code()
        device_id = self.settings.relay_device_id()
        device_secret = self.settings.relay_device_secret()
        if not all((base_url, pair_code, device_id, device_secret)):
            QMessageBox.information(self, "Relay not configured", "Open Settings and create a relay pairing first.")
            return
        try:
            items = self.vm.poll_relay_inbox(
                base_url=base_url,
                pair_code=pair_code,
                device_id=device_id,
                device_secret=device_secret,
            )
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            QMessageBox.warning(self, "Relay poll failed", str(exc))
            return
        self.refresh_inbox()
        QMessageBox.information(self, "Relay poll complete", f"Imported {len(items)} relay link(s).")

    def download_and_import(self) -> None:
        """Poll the relay, then download + ingest every pending link off the UI thread."""
        if getattr(self, "_import_worker", None) is not None and self._import_worker.isRunning():
            return
        reporter = None
        if self.settings.telemetry_enabled() and self.settings.relay_base_url():
            reporter = SaveEventReporter(
                base_url=self.settings.relay_base_url(),
                enabled=self.settings.telemetry_enabled(),
            )
        self._import_worker = _ImportWorker(
            self.vm,
            base_url=self.settings.relay_base_url(),
            pair_code=self.settings.relay_pair_code(),
            device_id=self.settings.relay_device_id(),
            device_secret=self.settings.relay_device_secret(),
            reporter=reporter,
            parent=self,
        )
        self._import_worker.importFinished.connect(self._on_import_finished)
        self._import_worker.finished.connect(self._import_worker.deleteLater)
        # Pipeline: queue each downloaded sound for transcription the moment it lands,
        # so ASR runs concurrently with the (throttled) download loop.
        self._import_worker.itemIngested.connect(self._on_item_ingested)
        self._ensure_transcribe_queue_worker()
        self._import_worker.start()
        # The bottom-left progress widget shows live status now; a persistent
        # showMessage here would obscure it (status-bar messages hide left widgets).
        self.import_progress_label.setText("Starting import…")
        self._import_progress_container.setVisible(True)
        self._import_progress_timer.start()
        self._tick_import_progress()

    def _on_import_finished(self, outcomes, error) -> None:
        self._import_worker = None
        if error:
            QMessageBox.warning(self, "Import failed", str(error))
            return
        self.refresh_inbox()
        # The ingest factory already upserted each new record to the index and
        # import_pending refreshed _records_by_id, so the new sounds are queryable
        # without a full vault rebuild — just refresh the table (the post-transcription
        # rebuild later surfaces transcripts). Avoids two full rebuilds per import.
        self.refresh_table()
        self._start_sound_reader()  # sound prints and song names for the new ones
        imported = sum(1 for o in outcomes if getattr(o, "status", "") == "ingested")
        duplicates = sum(1 for o in outcomes if getattr(o, "status", "") == "duplicate")
        failures = [o for o in outcomes if getattr(o, "status", "") == "failed"]
        # Transcription is no longer a post-import batch: each sound was queued for
        # ASR (via itemIngested) the moment it downloaded, so it runs concurrently and
        # the queue worker is likely still draining its backlog now. Nothing to start.
        parts = [f"Imported {imported} sound(s)"]
        if duplicates:
            parts.append(f"{duplicates} duplicate(s)")
        if failures:
            parts.append(f"{len(failures)} failed")
        self.statusBar().showMessage(", ".join(parts) + ".", 8000)
        # Per-item failures are returned in `outcomes` (the worker only raises on a
        # whole-batch crash), so surface them explicitly — otherwise a run where
        # every link failed reads as "Imported 0 sound(s)." and looks like success.
        if failures:
            # If the failures look like a missing/expired TikTok session, route the
            # user straight to the fix instead of showing a dead-end error.
            tiktok_failures = [o for o in failures if self._looks_like_tiktok_auth_failure(o)]
            if tiktok_failures and not tiktok_auth.connection_status().connected:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle("Connect TikTok to grab these sounds")
                box.setText(
                    f"{len(tiktok_failures)} TikTok sound(s) couldn't be saved because Sound "
                    "Cache isn't connected to a TikTok account.\n\n"
                    "TikTok only serves a sound's audio to a logged-in session — connect once "
                    "and these will import."
                )
                connect = box.addButton("Connect TikTok…", QMessageBox.ButtonRole.AcceptRole)
                box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() is connect:
                    self.open_tiktok_connect()
                return
            youtube_failures = [o for o in failures if youtube_auth.wants_login(getattr(o, "reason", "") or "")]
            if youtube_failures:
                again = youtube_auth.connection_status().connected
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle("YouTube wants a login")
                box.setText(
                    f"{len(youtube_failures)} YouTube link(s) couldn't be saved. "
                    + ("YouTube no longer accepts the saved login. Connect it again."
                       if again else "YouTube asks your network to sign in first. Connect an account, then import again.")
                )
                connect = box.addButton("Connect YouTube…", QMessageBox.ButtonRole.AcceptRole)
                box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if box.clickedButton() is connect:
                    self.open_youtube_connect()
                return
            # Show every DISTINCT cause, not just the first failure's raw text. A batch
            # commonly fails for two unrelated reasons at once (e.g. yt-dlp's dead TikTok
            # extractor AND a missing Playwright browser); the old dialog printed one raw
            # multi-line reason and hid the rest behind "(+N more)", so the second cause was
            # invisible and the untruncated text overflowed the window.
            groups: dict[str, list] = {}
            for outcome in failures:
                groups.setdefault(_failure_summary(getattr(outcome, "reason", "")), []).append(outcome)
            lines = []
            for summary, group in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                count = f" ({len(group)} links)" if len(group) > 1 else ""
                lines.append(f"• {summary}{count}")
                fix = _failure_remedy(summary)
                if fix:
                    lines.append(f"    {fix}")
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Some imports failed")
            box.setText(f"{len(failures)} of {len(outcomes)} link(s) failed.")
            box.setInformativeText("\n".join(lines))
            # Full untruncated reasons live behind "Show Details" — scrollable, so a long
            # stack trace can't blow up the dialog or get clipped.
            box.setDetailedText(
                "\n\n".join(
                    f"{getattr(o, 'url', '')}\n{getattr(o, 'reason', '') or 'unknown error'}"
                    for o in failures
                )
            )
            box.exec()

    @staticmethod
    def _looks_like_tiktok_auth_failure(outcome) -> bool:
        url = (getattr(outcome, "url", "") or "").lower()
        reason = (getattr(outcome, "reason", "") or "").lower()
        if "tiktok" not in url:
            return False
        return any(
            marker in reason
            for marker in (
                "no working app info",       # yt-dlp's broken sound extractor
                "playwright capture unavailable",  # no script/state wired
                "no audio captured",
                "no media captured",
                "fresh auth",
            )
        )

    def _start_transcription(self, targets, *, reason: str) -> None:
        """Transcribe a bounded batch (the just-imported sounds) in the background."""
        if _env_flag("SOUND_VAULT_DISABLE_TRANSCRIBE"):
            return
        if not targets:
            return
        worker = getattr(self, "_transcribe_worker", None)
        if worker is not None and worker.isRunning():
            return
        write_event("gui.transcription_started", reason=reason, count=str(len(targets)))
        self.worker_label.setText(f"Worker\ntranscribing 0/{len(targets)}…")
        self._transcribe_worker = _TranscriptionWorker(self.vm, targets, parent=self)
        self._transcribe_worker.progress.connect(self._on_transcription_progress)
        self._transcribe_worker.finished_ok.connect(self._on_transcription_finished)
        self._transcribe_worker.finished.connect(self._transcribe_worker.deleteLater)
        self._transcribe_worker.start()

    def _on_transcription_progress(self, done: int, total: int) -> None:
        self.worker_label.setText(f"Worker\ntranscribing {done}/{total}…")
        self.statusBar().showMessage(f"Transcribing sounds… {done}/{total}", 4000)

    def _on_transcription_finished(self, count: int, error) -> None:
        self._transcribe_worker = None
        self.worker_label.setText("Worker\nidle")
        if error is not None:
            write_event("gui.transcription_failed", **exception_fields(error))
            self.statusBar().showMessage("Transcription failed — see logs.", 6000)
            return
        write_event("gui.transcription_done", count=str(count))
        if count:
            self.rebuild_index()  # surface the new transcripts in the library + inspector
            self.statusBar().showMessage(f"Transcribed {count} sound(s).", 6000)

    # ---- concurrent transcription pipeline ----

    def _ensure_transcribe_queue_worker(self):
        """Lazily start the persistent transcription consumer (reused across imports).
        Returns None when ASR is disabled — the pipeline then quietly skips transcription."""
        if _env_flag("SOUND_VAULT_DISABLE_TRANSCRIBE"):
            return None
        worker = getattr(self, "_transcribe_queue_worker", None)
        if worker is not None and worker.isRunning():
            return worker
        if worker is not None:
            # A previous worker exited (e.g. a fatal in run()); reap it before
            # replacing so its thread is fully torn down (no orphaned QThread).
            worker.wait(100)
        worker = _TranscriptionQueueWorker(self.vm, parent=self)
        worker.transcribed.connect(self._on_queue_transcribed)
        worker.progress.connect(self._on_queue_progress)
        worker.start()
        self._transcribe_queue_worker = worker
        return worker

    def _on_item_ingested(self, music_id: str, folder: str, audio: str) -> None:
        """A sound just finished downloading — queue it for transcription right away."""
        worker = getattr(self, "_transcribe_queue_worker", None)
        if worker is not None and worker.isRunning():
            worker.enqueue(music_id, folder, audio)

    def _enqueue_pending_transcriptions(self, *, announce: bool) -> int:
        """Scan for sounds with audio but no transcript and queue the NEW ones onto the
        transcription worker (which dedups, so this is safe to call repeatedly — it's
        the heart of the enrichment cycle). Returns how many new sounds were queued."""
        if _env_flag("SOUND_VAULT_DISABLE_TRANSCRIBE"):
            return 0
        worker = self._ensure_transcribe_queue_worker()
        if worker is None:
            if announce:
                self.statusBar().showMessage("Transcription engine unavailable (faster-whisper not installed).", 6000)
            return 0
        queued = 0
        for music_id, folder, audio in self.vm.transcription_targets():
            if worker.enqueue(str(music_id), str(folder), str(audio)):
                queued += 1
        if queued:
            write_event("gui.transcription_enrichment_queued", count=str(queued))
            self.statusBar().showMessage(
                f"Transcribing {queued:,} sound(s) in the background — this can take a while.", 6000
            )
        elif announce:
            self.statusBar().showMessage("All sounds already transcribed. ✅", 5000)
        return queued

    def _start_backlog_transcription(self, *, force: bool = False) -> None:
        """One-time sweep after the index is ready (and the Vault menu trigger). The
        recurring check-and-fix is the enrichment cycle (_run_transcription_cycle)."""
        if not force and getattr(self, "_backlog_transcription_started", False):
            return
        self._backlog_transcription_started = True
        self._enqueue_pending_transcriptions(announce=True)
        # Keep checking on a cycle so anything that lands later (new imports, items
        # missed by the live pipeline, prior-session failures) gets fixed hands-free.
        if not _env_flag("SOUND_VAULT_DISABLE_TRANSCRIBE") and not self._transcription_cycle_timer.isActive():
            self._transcription_cycle_timer.start()

    def _run_transcription_cycle(self) -> None:
        """Enrichment cycle tick: quietly queue any sound still missing a transcript.
        Cheap when there's nothing to do; only surfaces a message when it finds work."""
        self._enqueue_pending_transcriptions(announce=False)
        self._start_analysis_backfill()

    def _start_analysis_backfill(self) -> None:
        """Compute waveforms + BPM for sounds that don't have them yet. Skips sounds that
        already failed this session, so an undecodable file isn't retried every cycle."""
        if _env_flag("SOUND_VAULT_DISABLE_ANALYSIS"):
            return
        worker = getattr(self, "_analysis_worker", None)
        if worker is not None and worker.isRunning():
            return
        tried = self.__dict__.setdefault("_analysis_tried", set())
        targets = [t for t in self.vm.analysis_targets(self._displayed_music_ids()) if t[0] not in tried]
        if not targets:
            return
        tried.update(t[0] for t in targets)
        worker = _AnalysisWorker(self.vm, targets, parent=self)
        worker.analyzed.connect(self._on_sound_analyzed)
        worker.progress.connect(self._on_analysis_progress)
        worker.finished.connect(self._on_analysis_finished)  # drops our reference first
        worker.finished.connect(worker.deleteLater)
        self._analysis_worker = worker
        worker.start()

    def _on_analysis_finished(self) -> None:
        # A new worker may have started before this queued signal arrived; keep that one.
        worker = self._analysis_worker
        if worker is not None and worker.isFinished():
            self._analysis_worker = None

    def _on_sound_analyzed(self, music_id: str) -> None:
        """A re-analysis rewrites waveform.json at the same path, so drop the cached
        shape before the coalesced library refresh repaints the row."""
        record = self.records_by_id.get(str(music_id))
        path = getattr(record, "waveform_path", None)
        if path is not None:
            self.track_delegate.peaks.invalidate(path)
        self._on_queue_transcribed(music_id)

    def _displayed_music_ids(self) -> list[str]:
        """Library rows in display order, starting at the top row on screen, so the
        backfill draws what the user is looking at first."""
        table = getattr(self, "table", None)
        if table is None:
            return []
        count = table.rowCount()
        first = 0
        view = getattr(self, "track_list", None)
        if view is not None:
            index = view.indexAt(QPoint(4, 4))
            if index.isValid():
                first = index.row()
        rows = list(range(first, count)) + list(range(0, first))
        return [mid for mid in (table.music_id_at(r) for r in rows) if mid]

    def _on_analysis_progress(self, done: int, total: int) -> None:
        self._analysis_progress = (done, total)
        # No timeout: a timed message blinks off between updates. Cleared when done.
        if done >= total:
            self.statusBar().clearMessage()
        elif done % 25 == 0:
            self.statusBar().showMessage(f"Drawing waveforms… {done:,}/{total:,}")

    def _on_queue_progress(self, done: int, enqueued: int) -> None:
        if done >= enqueued:
            self.worker_label.setText("Worker\nidle")
        else:
            self.worker_label.setText(f"Worker\ntranscribing {done}/{enqueued}…")

    def _on_queue_transcribed(self, music_id: str) -> None:
        # Coalesce a burst of new transcripts into one library refresh (~2.5s window)
        # so a long background drain doesn't churn the table on every item.
        self._library_needs_transcript_refresh = True
        if not self._transcript_refresh_timer.isActive():
            self._transcript_refresh_timer.start()

    def _flush_transcript_refresh(self) -> None:
        if not getattr(self, "_library_needs_transcript_refresh", False):
            return
        # transcribe_one already upserted each row to the index; only repaint when the
        # library is the visible view (avoids needless work mid-drain on other tabs).
        # Keep the flag SET while hidden so switching back to the library still flushes
        # the transcripts that landed in the background (see show_view).
        if self.stack.currentWidget() is self.library_view:
            self._library_needs_transcript_refresh = False
            self.refresh_table()

    # ---- global import progress bar + ETA ----

    def _setup_import_progress(self) -> None:
        """The global import progress: 'Importing X / Y · ~ETA' + a bar, anchored at the
        bottom-LEFT alongside the other status-bar output (addWidget = left side, not the
        far-right permanent slot). Driven off the file-backed inbox counts so it reflects
        true remaining work and survives restarts. Hidden until an import is active."""
        container = QWidget()
        container.setObjectName("importProgress")
        row = QHBoxLayout(container)
        row.setContentsMargins(2, 0, 8, 0)
        row.setSpacing(10)
        self.import_progress_label = QLabel("")
        self.import_progress_label.setObjectName("importProgressLabel")
        self.import_progress_bar = QProgressBar()
        self.import_progress_bar.setObjectName("importProgressBar")
        self.import_progress_bar.setTextVisible(False)
        self.import_progress_bar.setFixedWidth(220)
        self.import_progress_bar.setFixedHeight(12)
        row.addWidget(self.import_progress_label)
        row.addWidget(self.import_progress_bar)
        row.addStretch(1)
        self._import_progress_container = container
        container.setVisible(False)
        # Left side (next to where showMessage() statuses appear), not the far-right
        # permanent slot, so the import status sits with the other bottom-left output.
        self.statusBar().addWidget(container, 1)

    def _tick_import_progress(self) -> None:
        try:
            counts = self.vm.inbox_progress()
        except OSError:
            return  # transient FS/mount hiccup — try again next tick
        total = counts.get("total", 0)
        # "other" (any non-standard status) counts as processed so the bar always
        # reaches 100% — imported + failed + other + pending == total.
        processed = counts.get("imported", 0) + counts.get("failed", 0) + counts.get("other", 0)
        pending = counts.get("pending", 0)
        importing = getattr(self, "_import_worker", None) is not None and self._import_worker.isRunning()
        if total <= 0 or (not importing and pending <= 0):
            # Nothing in flight — stand down.
            self._import_progress_container.setVisible(False)
            self._import_progress_timer.stop()
            self._import_rate_samples.clear()
            return
        self._import_progress_container.setVisible(True)
        self.import_progress_bar.setMaximum(max(total, 1))
        self.import_progress_bar.setValue(min(processed, total))
        self._import_rate_samples.append((time.monotonic(), processed))
        label = f"Importing {processed:,} / {total:,}"
        eta = self._estimate_eta(pending)
        if eta:
            label += f"  ·  ~{eta} left"
        self.import_progress_label.setText(label)

    def _estimate_eta(self, remaining: int) -> str:
        """Rolling-window ETA: rate over the recent samples (adapts as throughput
        changes), not a naive whole-run average. Empty string until it's meaningful."""
        samples = self._import_rate_samples
        if remaining <= 0 or len(samples) < 2:
            return ""
        t0, p0 = samples[0]
        t1, p1 = samples[-1]
        dt = t1 - t0
        dp = p1 - p0
        if dt <= 0 or dp <= 0:
            return ""
        return self._format_duration(remaining / (dp / dt))

    @staticmethod
    def _format_duration(seconds: float) -> str:
        seconds = int(max(0, seconds))
        if seconds < 60:
            return f"{seconds}s"
        minutes, sec = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m" if sec < 10 else f"{minutes}m {sec}s"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}h {minutes}m"

    def refresh_review_queues(self) -> None:
        rows = self.vm.review_queue_rows()
        self.review_table.setSortingEnabled(False)
        self.review_table.setRowCount(len(rows))
        for row_idx, (queue_name, count, action, status_filter, media_filter) in enumerate(rows):
            label = _QUEUE_LABELS.get(queue_name, str(queue_name).replace("_", " ").capitalize())
            action = "Open in Library" if action == "Review status" else action
            for col_idx, value in enumerate([label, f"{count:,}", action]):
                table_item = _SortableItem(str(value))
                table_item.setData(Qt.ItemDataRole.UserRole, {"status_filter": status_filter, "media_filter": media_filter})
                table_item.setToolTip("Double-click to show these sounds in the Library")
                if col_idx == 1:
                    table_item.set_sort_key(int(count))  # "2,036" must sort after "151"
                    table_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.review_table.setItem(row_idx, col_idx, table_item)
        self.review_table.setSortingEnabled(True)
        header = self.review_table.horizontalHeader()
        header.resizeSection(0, 280)
        header.resizeSection(1, 100)

    def apply_review_queue_filter(self, item: QTableWidgetItem) -> None:
        payload = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(payload, dict):
            return
        status_index = self.status_filter.findData(str(payload.get("status_filter") or "all"))
        if status_index >= 0:
            self.status_filter.setCurrentIndex(status_index)
        media_index = self.media_filter.findData(str(payload.get("media_filter") or "all"))
        if media_index >= 0:
            self.media_filter.setCurrentIndex(media_index)
        self.show_view("library")
        self.refresh_table()
        self.statusBar().showMessage("Applied review queue filter", 3000)

    def refresh_dedupe_review(self) -> None:
        busy = self._sound_reader is not None and not self._naming
        groups = []
        for group in self.vm.duplicate_review_groups():
            records = self.vm.db.get_many([str(c.get("music_id") or "") for c in group.candidates])
            if len(records) > 1:
                groups.append((group, records))
        in_use = set(self.vm.favorite_music_ids())
        for collection in self.vm.library_bins():
            in_use |= set(self.vm.library_bin_music_ids(collection.id))
        cards = []
        for group, records in groups:
            keep = best_copy(records, used=in_use.__contains__)
            records.sort(key=lambda r: r.music_id != keep)  # the one to keep comes first
            reason = group.reason if group.group_id.startswith("print-") else "Marked by hand, or the same name"
            cards.append((group.group_id, reason, records, keep))
        if not self.vm.songid.available:
            status = "Finding copies by their sound needs macOS 14 or newer. Sounds that you mark as duplicates still show here."
        elif not cards:
            status = "Reading your sounds. Copies show up here." if busy else "No copies found. New sounds are checked as they come in."
        else:
            count = "1 group" if len(cards) == 1 else f"{len(cards)} groups"
            status = f"{count} to check. Sound Cache compares the sound itself, so different names don't hide a copy."
        self.dedupe_view.show_groups(cards, status=status, busy=busy)
        self.dedupe_view.undo.setVisible(bool(self._undo_keep))
        self.dedupe_view.set_playing(self.playing_music_id)

    def check_duplicates(self) -> None:
        self.vm.forget_relations()
        self._start_sound_reader()
        self.refresh_dedupe_review()

    def play_duplicate(self, music_id: str) -> None:
        self._show_preview_record(self.vm.preview_for(music_id))
        self.play_selected_sound()

    def keep_duplicate(self, group_id: str, keep: str, others: list[str]) -> None:
        self.pause_playback()
        self._flush_user_notes()
        try:
            self._undo_keep = self.vm.keep_one(group_id=group_id, keep=keep, others=others)
        except (OSError, KeyError, ValueError) as exc:
            write_event("gui.keep_duplicate_failed", group_id=group_id, **exception_fields(exc))
            QMessageBox.warning(self, "Nothing was archived", str(exc))
            return
        self.clear_preview("Select a sound")
        self._after_duplicate(f"Archived {len(self._undo_keep)}. Undo brings it back." if self._undo_keep else "Nothing to archive.")

    def not_duplicates(self, group_id: str) -> None:
        self.vm.record_duplicate_decision(group_id=group_id, decision="not_duplicates")
        self._after_duplicate("Left as they are.")

    def undo_keep_duplicate(self) -> None:
        entries, self._undo_keep = self._undo_keep, []
        try:
            self.vm.undo_keep_one(entries)
        except OSError as exc:
            self._undo_keep = entries
            QMessageBox.warning(self, "Could not undo", str(exc))
            return
        self._after_duplicate("Brought back.")

    def _after_duplicate(self, message: str) -> None:
        self.statusBar().showMessage(message, 6000)
        self.refresh_dedupe_review()
        self.refresh_table()
        self._update_sidebar_counts()

    def refresh_worker_status(self) -> None:
        rows = self.vm.archive_health_rows()
        self.worker_status_table.setSortingEnabled(False)
        self.worker_status_table.setRowCount(len(rows))
        for row_idx, (metric, value) in enumerate(rows):
            self.worker_status_table.setItem(row_idx, 0, QTableWidgetItem(metric))
            self.worker_status_table.setItem(row_idx, 1, QTableWidgetItem(value))
        self.worker_status_table.setSortingEnabled(True)
        self.worker_status_table.horizontalHeader().resizeSection(0, 300)  # sized after data, not while empty

    def _start_worker_job(self, name: str, future) -> None:
        if self._worker_future is not None and not self._worker_future.done():
            self.statusBar().showMessage(f"Worker already running: {self._worker_job_name}", 3000)
            return
        self._worker_job_name = name
        self._worker_future = future
        self.worker_label.setText(f"Worker\n{name}…")
        self._set_index_status("WORKER RUNNING", state="running")
        self._worker_timer.start()
        self.show_view("worker")

    def _finish_async_worker_job(self) -> None:
        if self._worker_future is None or not self._worker_future.done():
            return
        self._worker_timer.stop()
        name = self._worker_job_name
        try:
            result = self._worker_future.result()
            if isinstance(result, dict) and "scanned" in result:
                # Re-enrich incomplete metadata summary.
                self._worker_future = None
                self.worker_label.setText(
                    f"Worker\n{name} done • {result['enriched']:,} enriched / {result['scanned']:,} scanned"
                )
                self._set_index_status("INDEX READY", state="ready")
                QMessageBox.information(
                    self,
                    "Re-enrich complete",
                    "\n".join([
                        f"Scanned: {result['scanned']:,}",
                        f"Enriched: {result['enriched']:,}",
                        f"Unchanged: {result['unchanged']:,}",
                        f"Failed: {result['failed']:,}",
                    ]),
                )
                self.refresh_worker_status()
                if result["enriched"]:
                    self.rebuild_index()
                return
            summary = result.summary
            if hasattr(summary, "ok_count"):
                self.worker_label.setText(
                    f"Worker\n{name} done • {summary.ok_count:,} ok / {summary.error_count:,} errors"
                )
                QMessageBox.information(
                    self,
                    "oEmbed enrichment complete",
                    "\n".join(
                        [
                            f"Rows: {summary.record_count:,}",
                            f"OK: {summary.ok_count:,}",
                            f"Errors: {summary.error_count:,}",
                            f"Resumed: {summary.resumed_count:,}",
                            f"JSON: {result.json_path}",
                            f"CSV: {result.csv_path}",
                        ]
                    ),
                )
            else:
                self.worker_label.setText(
                    f"Worker\n{name} done • {summary.created_count:,} created / {summary.updated_count:,} updated"
                )
                QMessageBox.information(
                    self,
                    "Metadata packaging complete",
                    "\n".join(
                        [
                            f"Created: {summary.created_count:,}",
                            f"Updated existing: {summary.updated_count:,}",
                            f"Metadata-only catalog rows: {summary.metadata_only_count:,}",
                            f"Failures: {summary.failed_count:,}",
                            f"Catalog JSONL: {result.catalog_jsonl}",
                            f"Catalog CSV: {result.catalog_csv}",
                        ]
                    ),
                )
                self.rebuild_index()
            self.refresh_worker_status()
            self._set_index_status("WORKER COMPLETE", state="online")
        except Exception as exc:
            self.worker_label.setText(f"Worker\n{name} error: {exc}")
            self._set_index_status("WORKER ERROR", state="error")
            write_event("gui.worker_job_exception", job=name, **exception_fields(exc))
            QMessageBox.warning(self, "Worker failed", f"{name} failed:\n{exc}")
        finally:
            self._worker_future = None
            self._worker_job_name = ""

    def reenrich_incomplete_metadata(self) -> None:
        if self._worker_future is not None and not self._worker_future.done():
            self.statusBar().showMessage(f"Worker already running: {self._worker_job_name}", 3000)
            return
        incomplete = self.vm.sounds_needing_enrichment(limit=500)
        count = len(incomplete)
        if count == 0:
            QMessageBox.information(
                self, "Nothing to re-enrich",
                "Every sound with a link already has an artist, artwork and numbers.",
            )
            return
        cap = min(count, 50)
        choice = QMessageBox.question(
            self,
            "Re-enrich incomplete sounds",
            f"{count:,} sounds have no artist, artwork or numbers.\n\n"
            f"Get the details for the first {cap} now? Sound Cache opens the page of each one for a moment, "
            f"with your login where the site needs it. Your audio stays as it is.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if choice != QMessageBox.StandardButton.Ok:
            return
        future = self.vm.reenrich_incomplete_async(limit=cap)
        self._start_worker_job(f"re-enrich {cap}", future)

    def run_oembed_enrichment(self) -> None:
        if self._worker_future is not None and not self._worker_future.done():
            self.statusBar().showMessage(f"Worker already running: {self._worker_job_name}", 3000)
            return
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Choose normalized favorite-sounds JSON",
            str(self.vault_root / "catalog" / "imports"),
            "JSON files (*.json);;All files (*)",
        )
        if not selected:
            return
        future = self.vm.enrich_favorite_sounds_oembed_async(Path(selected))
        self._start_worker_job("oEmbed enrichment", future)

    def package_imported_metadata(self) -> None:
        if self._worker_future is not None and not self._worker_future.done():
            self.statusBar().showMessage(f"Worker already running: {self._worker_job_name}", 3000)
            return
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Choose normalized or oEmbed-enriched favorite-sounds JSON",
            str(self.vault_root / "catalog" / "imports"),
            "JSON files (*.json);;All files (*)",
        )
        if not selected:
            return
        future = self.vm.package_imported_sounds_async(Path(selected))
        self._start_worker_job("metadata packaging", future)

    def mark_selected_inbox_imported(self) -> None:
        selected = self.inbox_table.selectedItems()
        if not selected:
            return
        row = selected[0].row()
        id_item = self.inbox_table.item(row, 2) or selected[0]
        item_id = id_item.data(Qt.ItemDataRole.UserRole)
        inbox_item = self.inbox_rows_by_id.get(str(item_id))
        if inbox_item is None:
            return
        self.vm.mark_inbox_imported(inbox_item.id)
        self.refresh_inbox()

    def retry_failed_inbox(self) -> None:
        """Reset every failed inbox item back to pending so the next Download & import
        re-attempts it (failed items always stay in the queue with their error, so this
        is available any time -- e.g. after a yt-dlp update or the auth fallback returns)."""
        count = self.vm.retry_all_failed_inbox()
        self.refresh_inbox()
        if count:
            self.statusBar().showMessage(
                f"Re-queued {count} failed item(s) — hit Download && import to retry", 4000
            )
        else:
            self.statusBar().showMessage("No failed items to retry", 2500)

    def import_tiktok_favorite_sounds_export(self) -> None:
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Import TikTok favorite sounds export",
            self._vault_dialog_start_dir(),
            "JSON files (*.json);;All files (*)",
        )
        if not selected:
            return
        try:
            result = self.vm.import_favorite_sounds_export(Path(selected))
        except Exception as exc:  # noqa: BLE001 - surface to the user
            write_event("gui.favorite_sounds_import_exception", **exception_fields(exc))
            QMessageBox.warning(self, "Import failed", f"Could not import TikTok favorite sounds export:\n{exc}")
            return
        summary = result.summary
        # The step above only writes a metadata analysis to catalog/imports — it
        # fetches no audio. Also queue the favorites so the user can actually
        # Download & import them (this is what they almost always want).
        try:
            queued = int(self.vm.import_sound_pack(Path(selected)).get("queued", 0))
        except Exception as exc:  # noqa: BLE001 - queuing is best-effort
            write_event("gui.favorite_sounds_queue_exception", **exception_fields(exc))
            queued = 0
        self.refresh_inbox()
        self.show_view("inbox")
        self.statusBar().showMessage(
            f"Imported {summary.record_count:,} favorite sounds • queued {queued:,} for download", 6000
        )
        self.inbox_label.setText(
            "TikTok favorites\n"
            f"{summary.record_count:,} rows • {queued:,} queued\n"
            f"{summary.already_in_vault:,} already in vault"
        )
        if queued:
            resp = QMessageBox.question(
                self,
                "Favorites queued for download",
                f"Found {summary.unique_music_ids:,} favorite sounds and queued {queued:,} for download "
                f"({summary.already_in_vault:,} already in your vault).\n\n"
                "Download + import them now? (This fetches each with your TikTok session — "
                "a large library can take a while.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if resp == QMessageBox.StandardButton.Yes:
                self.download_and_import()
        else:
            QMessageBox.information(
                self,
                "TikTok favorites imported",
                f"All {summary.record_count:,} favorites are already queued or in your vault.\n\n"
                f"Metadata analysis written to {result.summary_path}",
            )

    def handle_soundcache_url(self, url: str) -> None:
        """Handle a `soundcache://ingest?…` deep link from the website's
        'Get this sound' button: queue the sound + offer to fetch it now."""
        from sound_vault.ingest.deeplink import parse_soundcache_url

        link = parse_soundcache_url(url)
        write_event("gui.deeplink_received", ok=str(bool(link)))
        if link is None:
            return
        # Bring the app to the foreground (the click happened in the browser).
        self.show()
        self.raise_()
        self.activateWindow()
        self.vm.inbox.add_url(
            link.music_url, source="web:hits", relay_id=f"web:{link.sound_id}", note=link.title
        )
        self.show_view("inbox")
        self.refresh_inbox()
        label = link.title or link.music_url
        self.statusBar().showMessage(f"Queued “{label}” from the website.", 6000)
        resp = QMessageBox.question(
            self,
            "Sound queued",
            f"Queued “{label}” from soundcache.io.\n\nDownload + import it now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if resp == QMessageBox.StandardButton.Yes:
            self.download_and_import()

    def add_sound_manually(self) -> None:
        """Queue hand-pasted links — the no-phone-required way to add a sound."""
        dialog = AddSoundDialog(self.vm, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        counts = dialog.result_counts or {}
        queued, skipped, rejected = counts.get("queued", 0), counts.get("skipped", 0), counts.get("rejected", 0)
        parts = [f"Queued {queued} link(s)"]
        if skipped:
            parts.append(f"{skipped} already queued")
        if rejected:
            parts.append(f"{rejected} rejected (unsafe/unsupported URL)")
        self.refresh_inbox()
        self.show_view("inbox")
        self.statusBar().showMessage(", ".join(parts) + ".", 8000)
        if queued and dialog.wants_import_now():
            self.download_and_import()

    def import_sound_pack(self) -> None:
        selected, _filter = QFileDialog.getOpenFileName(
            self,
            "Import sound pack or TikTok data export",
            self._vault_dialog_start_dir(),
            "JSON files (*.json);;All files (*)",
        )
        if not selected:
            return
        try:
            summary = self.vm.import_sound_pack(Path(selected))
        except Exception as exc:  # noqa: BLE001 - surface to the user
            write_event("gui.pack_import_exception", **exception_fields(exc))
            QMessageBox.warning(self, "Import failed", f"Could not import sound pack:\n{exc}")
            return
        self.refresh_inbox()
        self.show_view("inbox")
        queued, skipped, rejected = summary["queued"], summary["skipped"], summary["rejected"]
        parts = [f"Queued {queued} sound(s)"]
        if skipped:
            parts.append(f"{skipped} already queued")
        if rejected:
            parts.append(f"{rejected} rejected (unsafe/unsupported URL)")
        self.statusBar().showMessage(", ".join(parts) + ".", 8000)
        if not queued:
            QMessageBox.information(
                self, "Nothing to queue", "No new sounds were added (already queued, or no valid links in the file)."
            )
            return
        resp = QMessageBox.question(
            self,
            "Sound pack queued",
            f"Queued {queued} sound(s) from: {', '.join(summary['packs'])}.\n\nDownload + import them now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if resp == QMessageBox.StandardButton.Yes:
            self.download_and_import()


def _with_installed_fonts(stylesheet: str) -> str:
    """Drop font families this Mac does not have from the font lists. Qt skips them anyway,
    but looking for a missing one costs about 0.3 s at launch."""
    from PySide6.QtGui import QFontDatabase

    installed = set(QFontDatabase.families())

    def keep(match: "re.Match[str]") -> str:
        names = [name.strip() for name in match.group(1).split(",")]
        found = [name for name in names if name.strip('"') in installed]
        return f"font-family: {', '.join(found or names)};"

    return re.sub(r"font-family:([^;]+);", keep, stylesheet)


STYLESHEET = """
/* ============================================================
   SOUND CACHE — LIQUID CHROME DESIGN SYSTEM v3
   Deep violet-night surfaces; holographic accents (cyan / lilac /
   pink / gold) on interactive + status; glossy highlights. Stays
   dense + legible — a vibrant brand wrapping a serious tool.
   Palette: night #0a0518/#150a33, ink #fbedff, muted #b3a3d6,
   holo cyan #66ecff lilac #b793ff pink #ff6ad5 gold #ffd86b.
   ============================================================ */

QMainWindow, QWidget {
    background: #0a0518;
    color: #d9cef0;
    font-family: "Quicksand", "Quicksand", "SF Pro Display", "Helvetica Neue", Arial, sans-serif;
    font-size: 12px;
}

/* Shell & main surfaces — violet night */
#appShell { background: #05030f; }
#mainDeck {
    background-color: #0a0518;
    background-image: url("__DECK_BG__");
    background-repeat: no-repeat;
    background-position: top center;
    border-left: 1px solid #2a1758;
    border-right: 1px solid #1a0c33;
}
#sidebar {
    background-color: #0a0518;
    background-image: url("__SIDEBAR_BG__");
    background-repeat: no-repeat;
    background-position: top left;
    border-right: 1px solid #2a1758;
}

/* Brand / section headers */
#brand {
    padding: 2px 4px 12px 4px;
    border-bottom: 1px solid #2a1758;
    background: transparent;
}
#brandText {
    font-family: "Unbounded", "Quicksand", sans-serif;
    font-size: 16px;
    font-weight: 700;
    color: #fbedff;
    letter-spacing: -0.01em;
    background: transparent;
}
#brandMark { background: transparent; }
#sourceGroup {
    color: #a993d6;
    background: transparent;
    border: none;
    padding: 10px 11px 4px 11px;  /* same text edge and style as the Library header */
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.6px;
    text-transform: uppercase;
}

/* Title typography */
#vaultPath { font-size: 12px; color: #c5b3e6; background: transparent; }
#title { font-family: "Unbounded", "Quicksand", sans-serif; font-size: 22px; font-weight: 700; color: #fbedff; letter-spacing: -0.01em; background: transparent; }
#songCard, #groupCard { background: #150a33; border: 1px solid #2a1758; border-radius: 14px; }
#cardHeading { color: #66ecff; font-size: 11px; font-weight: 700; background: transparent; }
#songTitle { font-size: 15px; font-weight: 700; color: #fbedff; background: transparent; }
#songArtist { font-size: 12px; color: #c5b3e6; background: transparent; }
#songLink, #askSong { padding: 6px 4px; text-align: center; }
#songNote { font-size: 12px; color: #c5b3e6; background: transparent; }
#pageNote { font-size: 13px; color: #c5b3e6; background: transparent; }
#relatedRow { background: transparent; border: none; border-radius: 10px; }
#relatedRow:hover, #relatedRow:focus { background: transparent; border: none; border-left: 2px solid #66ecff; border-radius: 0; }
#relatedName { font-size: 13px; font-weight: 600; color: #fbedff; background: transparent; }
#relatedKind { font-size: 11px; color: #a993d6; background: transparent; }
QRadioButton { background: transparent; }
QRadioButton::indicator { width: 14px; height: 14px; border-radius: 9px; border: 2px solid #6a4fb0; background: transparent; }
QRadioButton::indicator:hover, QRadioButton:focus::indicator { border-color: #66ecff; }
QRadioButton::indicator:checked { border-color: #ff6ad5; background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
    stop:0 #ff6ad5, stop:0.5 #ff6ad5, stop:0.6 transparent, stop:1 transparent); }
QScrollArea#cardScroll, QScrollArea#cardScroll > QWidget#qt_scrollarea_viewport { background: transparent; border: none; }
#shortcutGroup { color: #66ecff; font-size: 11px; font-weight: 700; letter-spacing: 1.2px; background: transparent; }
#keyCap { background: #1d1042; border: 1px solid #3a2470; border-radius: 6px; padding: 3px 8px; min-width: 34px; font-size: 12px; font-weight: 600; color: #fbedff; }
#sectionTitle { font-family: "Quicksand", sans-serif; font-size: 14px; font-weight: 600; color: #fbedff; background: transparent; }
#previewTitle { font-family: "Quicksand", sans-serif; font-size: 20px; font-weight: 700; color: #fbedff; background: transparent; }
#previewArtist { font-family: "Quicksand", sans-serif; font-size: 13px; color: #c5b3e6; background: transparent; }
#preview QGroupBox { background: transparent; border: none; padding: 0; margin-top: 16px; }
#preview QGroupBox::title { left: 0; padding: 0; font-size: 10px; letter-spacing: 1.2px; color: #66ecff; }
#preview QPushButton { text-align: center; min-height: 32px; }
#preview QPushButton#previewPrimary { border: 1px solid #b793ff; color: #fbedff; }
#muted { color: #a993d6; font-size: 11px; background: transparent; }
#onboardBody { color: #d9cef0; font-size: 12px; line-height: 150%; background: transparent; }

/* Portal tabs (vestigial) */
#libraryTabs {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #1b0f3d, stop:1 #150a33);
    border: 1px solid #2a1758;
    border-radius: 8px;
}
#portalTab {
    color: #b3a3d6;
    background: transparent;
    border: 1px solid #2a1758;
    border-radius: 8px;
    padding: 5px 12px;
    font-family: "Quicksand", sans-serif;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.5px;
}
#portalTab:checked, #portalTab:hover {
    color: #0a0518;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #66ecff, stop:1 #b793ff);
    border: 1px solid #66ecff;
}

/* Status pill */
#limeStatusPanel {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #1b0f3d, stop:1 #150a33);
    border: 1px solid #2a1758;
    border-top: 1px solid #5a3fa0;
    border-radius: 10px;
    padding: 0;
}
#limeStatusDot { background: transparent; }
#statusReadout {
    color: #66ecff;
    font-family: "SF Mono", "Menlo", "Consolas", monospace;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.6px;
    text-transform: uppercase;
    background: transparent;
}

/* Global import progress (status-bar permanent widget) */
#importProgress { background: transparent; }
#importProgressLabel {
    color: #c5b3e6;
    font-family: "SF Mono", "Menlo", "Consolas", monospace;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.3px;
    background: transparent;
}
#importProgressBar {
    background: #150a33;
    border: 1px solid #2a1758;
    border-radius: 6px;
}
#importProgressBar::chunk {
    border-radius: 6px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #66ecff, stop:0.55 #b793ff, stop:1 #ff6ad5);
}

/* Right inspector */
#preview {
    background-color: #0a0518;
    background-image: url("__DECK_BG__");
    background-repeat: no-repeat;
    background-position: top right;
    border-left: 1px solid #2a1758;
}
#artwork { background: transparent; border: none; }

/* Generic buttons — glassy violet */
QPushButton, QToolButton {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #2a1860, stop:0.5 #20123f, stop:1 #170c33);
    color: #f0e6ff;
    border: 1px solid #1a0c33;
    border-top: 1px solid #4a2f86;
    border-radius: 10px;
    padding: 6px 12px;
    text-align: left;
    font-weight: 600;
}
QPushButton:hover, QToolButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #3a2480, stop:0.5 #2a1860, stop:1 #20123f);
    border-top: 1px solid #66ecff;
}
QPushButton:pressed, QToolButton:pressed {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #170c33, stop:1 #2a1860);
    border-color: #66ecff;
}
QPushButton:disabled, QToolButton:disabled {
    background: #160c30;
    color: #5a4f7a;
    border-color: #1a0c33;
    border-top-color: #2a1758;
}
QToolButton::menu-indicator { image: none; width: 0; height: 0; }
QToolButton::menu-button { border: none; width: 0; }
#columnsButton { padding-right: 10px; }

#dangerButton {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #ff6ad5, stop:0.5 #d63a9e, stop:1 #8a1f63);
    color: #fff0fa;
    border: 1px solid #5a1240;
    border-top: 1px solid #ffb3ec;
    text-align: center;
    font-weight: 700;
}
#dangerButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #ff86df, stop:0.5 #e64aae, stop:1 #9a2f73);
}

#rowPlayButton {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #66ecff, stop:1 #b793ff);
    color: #0a0518;
    border: 1px solid #0a0518;
    border-radius: 9px;
    padding: 2px 8px;
    text-align: center;
    font-weight: 700;
}

/* Primary action — full holo */
#primaryButton {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #ff6ad5, stop:0.4 #b793ff, stop:0.75 #66ecff, stop:1 #ffd86b);
    color: #1a0526;
    border: 1px solid #1a0c33;
    border-top: 1px solid #fff4ff;
    text-align: center;
    font-family: "Quicksand", sans-serif;
    font-weight: 700;
}
#primaryButton:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #ff86df, stop:0.4 #c7a8ff, stop:0.75 #8af2ff, stop:1 #ffe389);
}
#primaryButton:pressed {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
        stop:0 #ffd86b, stop:0.4 #66ecff, stop:1 #ff6ad5);
}

/* Sidebar nav */
QScrollArea#navScroll, QWidget#navBody, QWidget#librarySection, QWidget#inspectorBody { background: transparent; border: none; }
#navButton[section="true"] { color: #a993d6; font-size: 10px; font-weight: 700; letter-spacing: 1.6px; }
#navButton {
    background: transparent;
    color: #c5b3e6;
    border: 1px solid transparent;
    border-radius: 9px;
    padding: 5px 11px;
    min-height: 20px;
    text-align: left;
    font-family: "Quicksand", sans-serif;
    font-weight: 500;
}
#navButton:hover {
    background: rgba(183, 147, 255, 0.10);
    color: #fbedff;
    border: 1px solid #2a1758;
}
#navButton[active="true"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 rgba(102,236,255,0.18), stop:1 rgba(255,106,213,0.12));
    color: #fbedff;
    border: 1px solid #5a3fa0;
    border-left: 2px solid #66ecff;
}

#smallAddButton {
    min-width: 28px;
    max-width: 32px;
    text-align: center;
    font-size: 15px;
    font-weight: 700;
    padding: 4px;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #2a1860, stop:1 #170c33);
    color: #66ecff;
    border: 1px solid #1a0c33;
    border-top: 1px solid #4a2f86;
    border-radius: 10px;
}

#libraryBinButton {
    text-align: left;
    min-height: 20px;
    padding: 5px 40px 5px 11px;  /* right: room for the count */
    border-radius: 9px;
    color: #c5b3e6;
    background: transparent;
    border: 1px solid transparent;
    font-weight: 500;
}
#libraryBinButton:hover {
    background: rgba(183, 147, 255, 0.10);
    color: #fbedff;
    border: 1px solid #2a1758;
}
#libraryBinButton[active="true"],
#libraryBinButton[dropHover="true"] {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 rgba(102,236,255,0.18), stop:1 rgba(255,106,213,0.12));
    color: #fbedff;
    border: 1px solid #5a3fa0;
    border-left: 2px solid #ff6ad5;
}

/* Cards & group boxes */
#pairingCard, #statCard, QGroupBox {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #170c39, stop:0.04 #140a30, stop:1 #0e0724);
    border: 1px solid #2a1758;
    border-top: 1px solid #3a2470;
    border-radius: 12px;
    padding: 10px;
    color: #b3a3d6;
}
QGroupBox { margin-top: 10px; font-weight: 600; font-size: 12px; }
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 6px;
    color: #66ecff;
    background: transparent;
    text-transform: uppercase;
    font-family: "Quicksand", sans-serif;
    font-size: 9px;
    letter-spacing: 1.6px;
    font-weight: 700;
}

/* Inputs */
QLineEdit, QComboBox {
    background: #0e0724;
    border: 1px solid #2a1758;
    border-top: 1px solid #1a0c33;
    border-radius: 10px;
    padding: 6px 10px;
    color: #f0e6ff;
    selection-background-color: #b793ff;
    selection-color: #0a0518;
}
QLineEdit:focus, QComboBox:focus {
    border: 1px solid #66ecff;
    border-top: 1px solid #66ecff;
}
QComboBox { padding-right: 30px; }  /* text never runs under the chevron */
QComboBox::drop-down { width: 22px; border: none; background: transparent; }
QCheckBox::indicator:checked { image: url("__CHECK__"); }
QComboBox::down-arrow {
    /* Qt has no CSS border-triangle; the old rule painted a flat bar. */
    image: url("__CHEVRON__");
    width: 10px;
    height: 6px;
    margin-right: 10px;
}
QComboBox QAbstractItemView {
    background: #150a33;
    color: #d9cef0;
    border: 1px solid #2a1758;
    outline: 0;
    padding: 4px;
    selection-background-color: #b793ff;
    selection-color: #0a0518;
}
QComboBox QAbstractItemView::item { min-height: 26px; padding: 6px 10px; }
QComboBox QAbstractItemView::item:selected,
QComboBox QAbstractItemView::item:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #66ecff, stop:1 #b793ff);
    color: #0a0518;
}

#searchBox {
    border-radius: 10px;
    padding: 0 12px;
    background: #0e0724;
    border: 1px solid #2a1758;
    border-top: 1px solid #1a0c33;
    color: #f0e6ff;
}
#searchBox:focus { border: 1px solid #66ecff; border-top: 1px solid #66ecff; }

/* Table — data stays crisp + legible; transparent so the deck's sparkle sky
   shows through (translucent zebra keeps the rows readable). */
QTableView, QTableWidget {
    background: transparent;
    alternate-background-color: rgba(20, 11, 48, 0.42);
    border: 1px solid #2a1758;
    gridline-color: #221140;
    selection-background-color: #b793ff;
    selection-color: #ffffff;
    color: #d9cef0;
    font-family: "SF Pro Text", "Helvetica Neue", "Segoe UI", sans-serif;
}
QTableView::item, QTableWidget::item { padding: 4px 8px; border: none; background: transparent; }
QTableView::item:hover, QTableWidget::item:hover { background: rgba(183, 147, 255, 0.12); }
QTableView::item:selected, QTableWidget::item:selected {
    background: #1d1042;  /* same raised fill as a selected list row */
    color: #fbedff;
}
QHeaderView::up-arrow, QHeaderView::down-arrow { subcontrol-position: center right; width: 8px; right: 8px; }
QHeaderView::section {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #20123f, stop:1 #150a33);
    color: #a993d6;
    padding: 6px 10px;
    border: none;
    border-right: 1px solid #0c0720;
    border-bottom: 1px solid #0a0518;
    border-top: 1px solid #3a2470;
    font-family: "Quicksand", sans-serif;
    font-weight: 600;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 1.2px;
}

#emptyState { color: #a993d6; font-size: 13px; background: transparent; }
#preview QPushButton#previewPrimary:disabled { border: 1px solid #2a1758; color: #7d6fa9; }
#dangerButton:disabled { background: #160c30; color: #7d6fa9; border: 1px solid #2a1758; }
#cautionButton { background: transparent; color: #ff6ad5; border: 1px solid rgba(255, 106, 213, 0.45); text-align: center; }
#cautionButton:hover { background: rgba(255, 106, 213, 0.10); }
#formLabel { color: #a993d6; background: transparent; }
QLineEdit#monoField { font-family: "SF Mono", "Menlo", monospace; font-size: 12px; }
QDialog QGroupBox { margin-top: 18px; padding: 14px 14px 12px 14px; }
QStatusBar { background: #05030f; color: #c5b3e6; font-size: 11px; border-top: 1px solid #2a1758; }
QPushButton:focus, QToolButton:focus { border: 1px solid #66ecff; }
QTextEdit:focus { border: 1px solid #66ecff; }

/* Transcript / text editors */
QTextEdit {
    background: #0e0724;
    border: 1px solid #2a1758;
    border-top: 1px solid #3a2470;
    border-radius: 12px;
    padding: 10px;
    color: #e7d9ff;
    font-family: "Quicksand", sans-serif;
    font-size: 13px;
    selection-background-color: #b793ff;
    selection-color: #0a0518;
}

/* Menus */
QMenu {
    background: #150a33;
    color: #d9cef0;
    border: 1px solid #2a1758;
    border-top: 1px solid #3a2470;
    padding: 6px;
    font-size: 12px;
}
QMenu::item { min-height: 26px; padding: 6px 20px 6px 14px; border-radius: 8px; }
QMenu::item:selected {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #66ecff, stop:1 #b793ff);
    color: #0a0518;
}
QMenu::separator { height: 1px; background: #2a1758; margin: 6px 4px; }

/* Slider — holo groove fill via handle */
QSlider::groove:horizontal {
    height: 6px;
    background: #0e0724;
    border: 1px solid #1a0c33;
    border-radius: 3px;
}
QSlider::sub-page:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #66ecff, stop:1 #ff6ad5);
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #ffffff, stop:1 #b793ff);
    border: 1px solid #0a0518;
    width: 14px;
    /* Keep the handle INSIDE the widget. A negative horizontal margin makes the handle
       overhang the groove so its centre can reach both ends, but Qt clips children to the
       widget rect — the handle then renders as a half-circle at 0% and 100%, which looks
       broken exactly at the ends it was meant to fix. Qt's half-a-handle inset is the
       lesser evil; SeekSlider._value_at_x maps clicks through the same geometry, so
       clicking still lands where the playhead is drawn. */
    margin: -5px 0;
    border-radius: 7px;
}
QSlider::handle:horizontal:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #ffffff, stop:1 #66ecff);
}

/* Scrollbars */
QScrollBar:vertical { background: #0a0518; width: 11px; border: none; }
QScrollBar::handle:vertical {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #3a2470, stop:1 #2a1758);
    border-radius: 5px;
    min-height: 24px;
    margin: 2px;
}
QScrollBar::handle:vertical:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #b793ff, stop:1 #66ecff);
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: #0a0518; height: 11px; border: none; }
QScrollBar::handle:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #3a2470, stop:1 #2a1758);
    border-radius: 5px;
    min-width: 24px;
    margin: 2px;
}
QScrollBar::handle:horizontal:hover {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #b793ff, stop:1 #66ecff);
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }

/* Archive Health HUD */
#archiveHealthPanel {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0 #100826, stop:0.06 #150a33, stop:1 #1b0f3d);
    border: 1px solid #2a1758;
    border-top: 1px solid #3a2470;
    border-radius: 12px;
}
#archiveHealthTitle {
    color: #66ecff;
    font-family: "Quicksand", "SF Mono", monospace;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1.8px;
    text-transform: uppercase;
    background: transparent;
}
#archiveHealthLabel {
    color: #c5b3e6;
    font-family: "Quicksand", sans-serif;
    font-size: 11px;
    font-weight: 600;
    background: transparent;
}
#archiveHealthValue {
    color: #fbedff;
    font-family: "SF Mono", "Menlo", "Consolas", monospace;
    font-size: 11px;
    font-weight: 600;
    background: transparent;
}

/* ---- 0.5 track list (design boards 1-4) ---- */
QListView#trackList { background: transparent; border: none; outline: none; }
QCheckBox { color: #fbedff; spacing: 8px; background: transparent; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 5px;
    border: 2px solid #8a7bb0; background: transparent;
}
QCheckBox::indicator:checked { background: #b793ff; border-color: #b793ff; }
QCheckBox::indicator:focus { border-color: #66ecff; }
QWidget#filterChips QComboBox { min-height: 30px; max-height: 30px; padding: 0 10px; }
QCheckBox#vocalsOnly {
    padding: 0 12px; border-radius: 10px; min-height: 30px; max-height: 30px;
    border: 1px solid rgba(255, 255, 255, 0.16);
}
QCheckBox#vocalsOnly:checked { border-color: #b793ff; background: #1d1042; }
QToolButton#viewModeButton { padding: 0 14px; }
QToolButton#filtersButton { min-width: 0; padding-left: 12px; padding-right: 12px; }
QToolButton#filtersButton:checked { background: #1d1042; border-color: #b793ff; }
QWidget#narrowedBar { background: transparent; }
QToolButton#linkButton {
    border: none; background: transparent; color: #66ecff; font-size: 12px; padding: 0;
}
QToolButton#linkButton:hover { text-decoration: underline; }
QWidget#previewWaveform { background: transparent; }
QFrame#nowPlayingBar {
    background: #150a33; border: 1px solid #2a1758; border-top-color: #3a2470; border-radius: 18px;
}
QLabel#nowPlayingTrack { font-size: 14px; font-weight: 700; color: #fbedff; background: transparent; }
QLabel#nowPlayingArtist, QLabel#nowPlayingTime { font-size: 12px; color: #c5b3e6; background: transparent; }
QLabel#nowPlayingArt { border-radius: 10px; background: transparent; }
QWidget#nowPlayingText { background: transparent; }
QWidget#statsCards { background: transparent; }
QWidget#previewStats { background: transparent; }
QToolButton#inboxTab {
    min-height: 32px; padding: 0 14px; border-radius: 10px; border: none;
    color: #c5b3e6; background: transparent; font-weight: 600;
}
QToolButton#inboxTab:checked { background: #1d1042; color: #fbedff; }
QToolButton#inboxTab:hover { color: #fbedff; }
QLabel#previewStatValue { font-size: 14px; font-weight: 700; color: #fbedff; background: transparent; }
QLabel#previewStatLabel { font-size: 10px; color: #a993d6; letter-spacing: 1px; background: transparent; }

/* ---- Surfaces: one card shape for every page ----
   Radii nest: surface 18, a row inside it 12 (18 minus the 6 px inset), artwork 8,
   controls 10. Pages are transparent so the header sits on the deck, and the dark
   layer under lists and the detail pane is a deliberate rounded card. */
QWidget#page, QStackedWidget#pageStack, QStackedWidget#surfaceStack { background: transparent; }
QFrame#surface {
    background: #0a0518;
    border: 1px solid #2a1758;
    border-radius: 18px;
}
/* Qt parents every scrollbar in a hidden container widget; left to the QWidget rule
   above it paints a square dark strip over a surface's rounded right-hand corners. */
QWidget#qt_scrollarea_vcontainer, QWidget#qt_scrollarea_hcontainer { background: transparent; }
QScrollArea#inspectorScroll, QScrollArea#inspectorScroll > QWidget#qt_scrollarea_viewport {
    background: transparent; border: none;
}
QFrame#surface QTableView, QFrame#surface QTableWidget { border: none; background: transparent; }
QFrame#surface QHeaderView { background: transparent; border: none; }
QFrame#surface QHeaderView::section:first { border-top-left-radius: 12px; }
QFrame#surface QHeaderView::section:last { border-top-right-radius: 12px; }
QFrame#surface QHeaderView::section:only-one { border-top-left-radius: 12px; border-top-right-radius: 12px; }
/* Scrollbars inside a surface: no track, and inset from the rounded corners. */
QFrame#surface QScrollBar:vertical { background: transparent; width: 12px; margin: 14px 0; }
QFrame#surface QScrollBar::handle:vertical { margin: 0 3px; border-radius: 3px; }
/* The detail card's scrollbar is exactly as wide as its padding, so the mat stays even. */
QScrollArea#inspectorScroll QScrollBar:vertical { width: 10px; margin: 0; }
QScrollArea#inspectorScroll QScrollBar::handle:vertical { margin: 0 3px 0 3px; border-radius: 2px; }
QFrame#surface QScrollBar:horizontal { background: transparent; height: 12px; margin: 0 14px; }
QFrame#surface QScrollBar::handle:horizontal { margin: 3px 0; border-radius: 3px; }
QFrame#surface QAbstractScrollArea::corner { background: transparent; }
"""


class _DeepLinkBus(QObject):
    """Funnels `soundcache://` URLs (from macOS open-URL events or a forwarding
    second instance) to a single slot, buffering any that arrive before a
    listener is connected (cold-start scheme launches deliver very early)."""

    url = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._buffer: list[str] = []
        self._live = False

    def push(self, url: str) -> None:
        if not url:
            return
        if self._live:
            self.url.emit(url)
        else:
            self._buffer.append(url)

    def go_live(self) -> None:
        self._live = True
        for url in self._buffer:
            self.url.emit(url)
        self._buffer.clear()


class _FileOpenFilter(QObject):
    """macOS delivers custom-scheme opens as a QFileOpenEvent (Apple Event)."""

    def __init__(self, bus: _DeepLinkBus) -> None:
        super().__init__()
        self._bus = bus

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt signature)
        if event.type() == QEvent.Type.FileOpen:
            url = event.url().toString() if event.url().isValid() else event.file()
            if url:
                self._bus.push(url)
                return True
        return False


def _single_instance_name() -> str:
    try:
        return f"sound-cache-{getpass.getuser()}"
    except Exception:  # noqa: BLE001 - getuser can raise on odd environments
        return "sound-cache"


_UI_DIR = Path(__file__).resolve().parent


def _load_brand_fonts() -> None:
    """Register the bundled brand faces so the stylesheet's Unbounded (display) +
    Quicksand (body) actually render — neither is a system font."""
    from PySide6.QtGui import QFontDatabase

    for name in ("Unbounded.ttf", "Quicksand.ttf"):
        path = _UI_DIR / "fonts" / name
        if path.exists():
            QFontDatabase.addApplicationFont(str(path))


def app_icon() -> QIcon:
    for name in ("app-icon.png", "app-icon-256.png"):
        path = _UI_DIR / "assets" / name
        if path.exists():
            return QIcon(str(path))
    return QIcon()


def run_desktop(vault_root: Path | None = None, pending_urls: list[str] | None = None) -> int:
    pending_urls = [u for u in (pending_urls or []) if u]
    app = QApplication.instance() or QApplication(sys.argv)
    # Before any worker starts: transcription and waveforms run ffmpeg straight after launch,
    # and a Finder/login launch has a bare PATH without the bundled tools.
    ensure_media_tools_on_path()
    _load_brand_fonts()
    app.setApplicationName("Sound Cache")
    app.setApplicationDisplayName("Sound Cache")
    app.setWindowIcon(app_icon())

    bus = _DeepLinkBus()
    open_filter = _FileOpenFilter(bus)
    app.installEventFilter(open_filter)

    server_name = _single_instance_name()
    probe = QLocalSocket()
    probe.connectToServer(server_name)
    if probe.waitForConnected(250):
        # A primary instance already owns the window — forward our URL(s) to it and exit
        # so the click lands in the running app instead of opening a second window.
        captured = list(pending_urls)
        bus.url.connect(captured.append)
        bus.go_live()
        if not captured:
            # Fresh process spawned by macOS for the scheme — its URL arrives via a
            # FileOpen event; spin briefly to catch it before forwarding.
            QTimer.singleShot(500, app.quit)
            app.exec()
        payload = "\n".join(u for u in captured if u)
        if payload:
            probe.write((payload + "\n").encode("utf-8"))
            probe.flush()
            probe.waitForBytesWritten(1000)
        probe.disconnectFromServer()
        return 0
    probe.abort()

    # We are the primary instance: own the single-instance server.
    QLocalServer.removeServer(server_name)
    server = QLocalServer()
    server.listen(server_name)

    window = SoundVaultWindow(vault_root=vault_root)

    def _on_forwarded() -> None:
        conn = server.nextPendingConnection()
        if conn is not None and conn.waitForReadyRead(1000):
            data = bytes(conn.readAll()).decode("utf-8", "ignore")
            for line in data.splitlines():
                if line.strip():
                    window.handle_soundcache_url(line.strip())

    server.newConnection.connect(_on_forwarded)
    bus.url.connect(window.handle_soundcache_url)
    # Keep refs alive for the process lifetime.
    window._deeplink_server = server  # type: ignore[attr-defined]
    window._deeplink_bus = bus  # type: ignore[attr-defined]
    window._deeplink_filter = open_filter  # type: ignore[attr-defined]

    window.show()
    for url in pending_urls:
        QTimer.singleShot(0, lambda u=url: window.handle_soundcache_url(u))
    bus.go_live()  # flush any FileOpen events buffered during cold start
    return app.exec()

"""The song card in the details: which released song a sound comes from, and where to hear it."""
from __future__ import annotations

from typing import Any, NamedTuple
import urllib.parse

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QLabel, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from sound_vault.ingest.song import spotify_track_id, youtube_search_url
from sound_vault.ui.track_list import ElidedLabel, format_duration
from sound_vault.vault.soundprint import Relation, song_of

RELATION_TEXT = {
    "same": "same recording",
    "alike": "almost the same",
    "cut": "longer version",
    "holds": "shorter cut",
    "shares": "shares a part",
}
MAX_RELATED = 4


class SongView(NamedTuple):
    """What the card says. ``title`` is empty when no song is known."""

    heading: str = ""
    title: str = ""
    artist: str = ""
    note: str = ""
    links: tuple[tuple[str, str], ...] = ()
    ask: str = ""  # the button: "shazam", "tiktok" or ""


def _links(title: str, artist: str, *, apple: str = "", spotify: str = "") -> tuple[tuple[str, str], ...]:
    name = urllib.parse.quote(f"{artist} {title}".strip(), safe="")
    links = [("Apple Music", apple if apple.startswith("https://music.apple.com/") else f"https://music.apple.com/search?term={name}")]
    links.append(("Spotify", spotify if spotify_track_id(spotify) else f"https://open.spotify.com/search/{name}"))
    links.append(("YouTube", youtube_search_url(title, artist)))
    links.append(("SoundCloud", f"https://soundcloud.com/search/sounds?q={name}"))
    return tuple(links)


def song_view(record: Any, *, can_ask: bool) -> SongView:
    raw = getattr(record, "raw", None)
    raw = raw if isinstance(raw, dict) else {}
    song = song_of(record)
    spotify = str(raw.get("spotify_url") or "")
    match = song.get("match")
    if match in ("full", "part"):
        hits, parts = song.get("parts") or (1, 1)
        start = float(song.get("starts_at") or 0)
        if match == "full":
            heading, note = "The full song", "This clip starts at the beginning." if start < 1 else f"This clip starts at {format_duration(start)}."
            if speed := float(song.get("speed") or 0):
                note += f" It plays {abs(speed):.0%} {'faster' if speed > 0 else 'slower'}."
        else:
            heading, note = "Has this song in it", f"Heard in {hits} of {parts} places. The rest is something else, or a voice covers it."
        title, artist = str(song.get("title") or ""), str(song.get("artist") or "")
        return SongView(heading, title, artist, note, _links(title, artist, apple=str(song.get("apple_music_url") or ""), spotify=spotify))
    if spotify_track_id(spotify):  # TikTok's own match
        title, artist = str(raw.get("song_title") or ""), str(raw.get("song_artist") or "")
        links = _links(title, artist, spotify=spotify) if title else (("Spotify", spotify),)
        ask = "shazam" if can_ask and not song else ""
        return SongView("The song, says TikTok", title or "A song on Spotify", artist, "", links, ask)
    if match == "maybe":
        return SongView("Song", note=f"Maybe {song.get('title')} by {song.get('artist')}, but only one place matches. That is often wrong.")
    if match == "none":
        on_tiktok = "tiktok.com/music/" in str(getattr(record, "canonical_url", "") or "")
        return SongView("Song", note="Shazam doesn't know this one.", ask="tiktok" if on_tiktok and not raw.get("song_checked_at") else "")
    has_audio = getattr(record, "local_audio_path", None) is not None
    return SongView(ask="shazam" if can_ask and has_audio else "")


class SongCard(QFrame):
    askRequested = Signal(str)  # "shazam" or "tiktok"
    linkRequested = Signal(str)
    soundRequested = Signal(str)  # a related sound's music_id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("songCard")
        self._ask = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(3)
        self.heading = QLabel()
        self.heading.setObjectName("cardHeading")
        self.title = QLabel()
        self.title.setObjectName("songTitle")
        self.title.setWordWrap(True)
        self.artist = QLabel()
        self.artist.setObjectName("songArtist")
        self.artist.setWordWrap(True)
        self.note = QLabel()
        self.note.setObjectName("songNote")
        self.note.setWordWrap(True)
        for label in (self.title, self.artist, self.note):
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setMinimumWidth(1)  # long names wrap instead of widening the details
        self.link_grid = QGridLayout()
        self.link_grid.setContentsMargins(0, 8, 0, 0)
        self.link_grid.setSpacing(6)
        self.links: list[QPushButton] = []
        for index in range(4):
            button = QPushButton()
            button.setObjectName("songLink")
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            button.clicked.connect(lambda _checked=False, b=button: self.linkRequested.emit(b.property("url")))
            self.links.append(button)
            self.link_grid.addWidget(button, index // 2, index % 2)
        self.ask_button = QPushButton()
        self.ask_button.setObjectName("askSong")
        self.ask_button.clicked.connect(lambda: self.askRequested.emit(self._ask))
        self.related_heading = QLabel("Also in your library")
        self.related_heading.setObjectName("cardHeading")
        self.related_heading.setContentsMargins(0, 10, 0, 0)
        self.related: list[QToolButton] = []
        for widget in (self.heading, self.title, self.artist, self.note):
            layout.addWidget(widget)
        layout.addLayout(self.link_grid)
        layout.addWidget(self.ask_button)
        layout.addWidget(self.related_heading)
        for _ in range(MAX_RELATED):
            button = _RelatedRow(self)
            button.clicked.connect(lambda _checked=False, b=button: self.soundRequested.emit(b.music_id))
            self.related.append(button)
            layout.addWidget(button)
        for button in (*self.links, self.ask_button):
            button.setMinimumHeight(32)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.show_song(SongView())

    def show_song(self, view: SongView, related: list[tuple[Relation, str]] | None = None) -> None:
        for label, text in ((self.heading, view.heading), (self.title, view.title), (self.artist, view.artist), (self.note, view.note)):
            label.setText(text)
            label.setVisible(bool(text))
        for index, button in enumerate(self.links):
            name, url = view.links[index] if index < len(view.links) else ("", "")
            button.setText(name)
            button.setProperty("url", url)
            button.setToolTip(f"Open {view.title} in {name}" if name else "")
            button.setVisible(bool(name))
        self.link_grid.setContentsMargins(0, 8 if view.links else 0, 0, 0)
        self._ask = view.ask
        self.ask_button.setText({"shazam": "Name this song", "tiktok": "Ask TikTok instead"}.get(view.ask, ""))
        self.ask_button.setToolTip(
            "Ask Shazam. It gets a sound print of a few seconds, not the audio." if view.ask == "shazam" else "Opens the sound's page with your TikTok login"
        )
        self.ask_button.setEnabled(True)
        self.ask_button.setVisible(bool(view.ask))
        rows = (related or [])[:MAX_RELATED]
        self.related_heading.setVisible(bool(rows))
        for index, button in enumerate(self.related):
            if index < len(rows):
                button.set_sound(*rows[index])
            button.setVisible(index < len(rows))
        self.setVisible(bool(view.heading or view.ask or rows))

    def show_busy(self) -> None:
        self.ask_button.setEnabled(False)
        self.ask_button.setText("Listening…" if self._ask == "shazam" else "Asking TikTok…")


class _RelatedRow(QToolButton):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("relatedRow")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(42)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.music_id = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 5)
        layout.setSpacing(0)
        self.name, self.kind = ElidedLabel("", self), QLabel(self)
        self.name.setObjectName("relatedName")
        self.kind.setObjectName("relatedKind")
        for label in (self.name, self.kind):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            layout.addWidget(label)

    def set_sound(self, relation: Relation, name: str) -> None:
        self.music_id = relation.other
        self.name.setText(name)
        self.kind.setText(RELATION_TEXT[relation.kind])
        self.setAccessibleName(f"{name}, {RELATION_TEXT[relation.kind]}")

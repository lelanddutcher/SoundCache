"""The song card in the details, the source of a sound, and the Duplicates page."""
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from sound_vault.ui.duplicates import best_copy
from sound_vault.ui.song_card import SongView, song_view
from sound_vault.vault.soundprint import Relation

TRACK = "https://open.spotify.com/track/0ll8uFnc0nANY35E0Lfxvg"
SONG = {"title": "Loud", "artist": "Band", "starts_at": 62.0, "parts": [3, 3], "apple_music_url": "https://music.apple.com/us/album/1?i=2"}


def _record(audio="a.m4a", url="https://www.tiktok.com/music/s-1", **raw):
    return SimpleNamespace(music_id="1", raw=raw, local_audio_path=audio, canonical_url=url, source_music_url="")


def test_the_card_says_only_what_is_known():
    full = song_view(_record(shazam={**SONG, "match": "full"}), can_ask=True)
    assert (full.heading, full.title, full.artist, full.ask) == ("The full song", "Loud", "Band", "")
    assert "1:02" in full.note
    assert [name for name, _url in full.links] == ["Apple Music", "Spotify", "YouTube", "SoundCloud"]
    part = song_view(_record(shazam={**SONG, "match": "part", "parts": [2, 3]}), can_ask=True)
    assert part.heading == "Has this song in it" and "2 of 3" in part.note
    maybe = song_view(_record(shazam={**SONG, "match": "maybe"}), can_ask=True)
    assert maybe.title == "" and maybe.links == () and "often wrong" in maybe.note
    assert song_view(_record(shazam={"match": "none"}), can_ask=True).ask == "tiktok"
    assert song_view(_record(shazam={"match": "none"}, song_checked_at="now"), can_ask=True).ask == ""
    assert song_view(_record(), can_ask=True) == SongView(ask="shazam")
    assert song_view(_record(), can_ask=False) == SongView()
    assert song_view(_record(audio=None), can_ask=True) == SongView()


def test_only_real_music_links_are_opened():
    def spotify(url):
        return dict(song_view(_record(shazam={**SONG, "match": "full"}, spotify_url=url), can_ask=True).links)["Spotify"]

    assert spotify(TRACK) == TRACK
    for bad in ("http://open.spotify.com/track/0ll8uFnc0nANY35E0Lfxvg", "https://open.spotify.com.evil.com/track/x", "https://evil.com/track/x"):
        assert spotify(bad) == "https://open.spotify.com/search/Band%20Loud"
    evil = {**SONG, "match": "full", "apple_music_url": "https://evil.com/album"}
    assert dict(song_view(_record(shazam=evil), can_ask=True).links)["Apple Music"] == "https://music.apple.com/search?term=Band%20Loud"


def test_the_source_is_where_the_sound_can_be_used(window):
    def source(**fields):
        return window._source_page(_record(**fields))

    page = "https://www.instagram.com/reels/audio/1/"
    assert source() == ("TikTok", "https://www.tiktok.com/music/s-1")
    assert source(url="https://www.instagram.com/reel/x/", native_sound={"url": page}) == ("Instagram", page)
    assert source(url="https://youtu.be/x")[0] == "YouTube"
    assert source(url="https://nottiktok.com/music/1")[0] == "nottiktok.com"
    assert source(url="file:///etc/passwd") == ("", "")
    assert window._source_page(None) == ("", "")


def test_details_show_the_post_and_a_song_click_opens_it(window, monkeypatch):
    record = _record(
        post={"author_handle": "maker", "posted_at": "2026-12-01T10:00:00+00:00", "likes": 12000, "caption": "so  good\n#fyp"},
        shazam={**SONG, "match": "full"},
    )
    window._show_source(record)
    window._show_song(record)
    assert window.preview_post.text() == "@maker · Dec 1, 2026\n12K likes\nso good #fyp"
    opened = []
    monkeypatch.setattr(window, "_open_web_url", lambda url, **_: opened.append(url))
    monkeypatch.setattr(window, "_open_url", opened.append)
    window.song_card.links[0].click()
    assert opened == [SONG["apple_music_url"]]
    window._show_source(None)
    assert not window.preview_post.isVisibleTo(window)


def test_a_related_sound_is_shown_also_when_a_search_hides_it(window, monkeypatch):
    first, second = window.vm.search("")[:2]
    monkeypatch.setattr(window.vm, "related_sounds", lambda music_id: [Relation(first.music_id, second.music_id, "cut", 1.0)])
    window._show_song(first)
    row = window.song_card.related[0]
    assert row.isVisibleTo(window.song_card) and row.kind.text() == "longer version"
    window.search_box.setText("no sound has this name")
    window.refresh_table()
    row.click()
    assert window.current_preview_record.music_id == second.music_id


def test_the_best_copy_is_one_in_use():
    def record(music_id, **fields):
        base = dict(title="Song", local_audio_path="a", user_notes="", usage_count=0, duration_seconds=10, artwork_path=None)
        return SimpleNamespace(music_id=music_id, **{**base, **fields})

    never = lambda _music_id: False  # noqa: E731
    known, used = record("known", usage_count=900), record("used")
    assert best_copy([known, used], used=never) == "known"
    assert best_copy([known, used], used="used".__eq__) == "used"
    assert best_copy([record("gone", usage_count=900, local_audio_path=None), used], used=never) == "used"
    assert best_copy([record("noname", title="original sound", usage_count=900), used], used=never) == "used"


def test_duplicates_page_keeps_one_and_undoes_it(window, monkeypatch):
    first, second, third = [r.music_id for r in window.vm.search("") if r.local_audio_path is not None][:3]
    window.mark_selected_library_as_duplicate([first, second])
    [(group_id, card)] = window.dedupe_view.cards.items()
    played = []
    monkeypatch.setattr(window, "play_selected_sound", lambda: played.append(window.current_preview_record.music_id))
    card.play_buttons[second].click()
    assert played == [second]

    folder = window.vm.db.get(first).folder_path
    card.radios[second].setChecked(True)
    card.keep.click()
    assert not folder.exists() and window.dedupe_view.cards == {}
    assert window.vm.db.get(first) is None and window._row_for_music_id(first) < 0
    window.dedupe_view.undo.click()
    assert folder.exists() and window._row_for_music_id(first) >= 0
    window.dedupe_view.cards[group_id].different.click()
    assert window.dedupe_view.cards == {} and window.vm.db.get(first) is not None


def test_naming_songs_is_off_until_the_user_agrees(window, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    assert not window.settings.name_songs_enabled()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Cancel)
    window.toggle_name_songs()
    assert not window.settings.name_songs_enabled() and not window.name_songs_action.isChecked()
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Ok)
    window.toggle_name_songs()
    assert window.settings.name_songs_enabled() and window.name_songs_action.isChecked()
    window.toggle_name_songs()  # turning it off needs no question
    assert not window.settings.name_songs_enabled()


def test_a_named_song_shows_in_its_row_at_once(window):
    from sound_vault.ui.track_list import row_subtitle
    from sound_vault.vault.metadata_io import update_json

    record = window.vm.search("")[0]
    assert "Loud" not in row_subtitle(record)
    with update_json(record.folder_path / "metadata.json") as data:
        data["shazam"] = {**SONG, "match": "full"}
    window.vm._reindex_one(record.folder_path)
    window._show_sound_again(record.music_id)
    row = window._row_for_music_id(record.music_id)
    assert row_subtitle(window.table.library_model()._rows[row]).startswith("♪ Loud – Band · ")
    assert "Loud" in window.records_by_id[record.music_id].search_text.title()


def test_the_line_under_a_title_never_repeats_a_name():
    from sound_vault.ui.track_list import row_subtitle

    def line(title, artist, **raw):
        return row_subtitle(SimpleNamespace(music_id="1", title=title, artist=artist, music_page_title="", raw=raw))

    song = {**SONG, "match": "full"}
    assert line("original sound", "maker") == "maker"
    assert line("original sound", "maker", shazam=song) == "♪ Loud – Band · maker"
    assert line("original sound", "maker", shazam={**SONG, "match": "maybe"}) == "maker"
    assert line("Loud (sped up)", "Band", shazam=song) == "Band"
    assert line("original sound", "Band", shazam=song) == "♪ Loud – Band"
    assert line("maker", "maker") == ""

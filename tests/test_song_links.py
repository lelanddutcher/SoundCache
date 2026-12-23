"""The released song behind a sound: capture script, metadata, and links."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from sound_vault.ingest.service import IngestService
from sound_vault.ingest.song import look_up_song, song_fields, spotify_track_id, youtube_search_url

TRACK = "https://open.spotify.com/track/0ll8uFnc0nANY35E0Lfxvg"
PAGE = '<meta property="og:title" content="Somewhere Only We Know"/><meta property="og:description" content="Keane · Hopes &amp; Fears · Song · 2004"/>'
SCRIPT = Path(__file__).parents[1] / "scripts" / "capture_tiktok_audio.cjs"


def test_only_a_plain_spotify_track_link_counts():
    assert spotify_track_id(TRACK) == "0ll8uFnc0nANY35E0Lfxvg"
    for bad in ("", "https://open.spotify.com.evil.com/track/0ll8uFnc0nANY35E0Lfxvg", "http://open.spotify.com/track/x", TRACK + "/../x"):
        assert spotify_track_id(bad) is None


def test_song_name_comes_from_the_track_page():
    assert look_up_song(TRACK, lambda url: PAGE) == {"title": "Somewhere Only We Know", "artist": "Keane"}
    assert look_up_song(TRACK, lambda url: "<html>a page we do not know</html>") == {}

    def offline(url):
        raise OSError("offline")

    assert look_up_song(TRACK, offline) == {}
    assert song_fields({"spotify_url": TRACK, "is_commercial": True}, lambda url: {})["spotify_url"] == TRACK


def test_youtube_search_is_escaped():
    assert youtube_search_url("Cash & Carry?", "A/B") == "https://www.youtube.com/results?search_query=A%2FB+Cash+%26+Carry%3F"


def _service_with_sound(tmp_path):
    folder = tmp_path / "sounds" / "1 - original sound"
    folder.mkdir(parents=True)
    (folder / "metadata.json").write_text(json.dumps({"tiktok_music_id": "1", "tiktok_visible_title": "original sound", "paths": {}}))
    service = IngestService(vault_root=tmp_path, downloader=object(), index_updater=lambda p: None, now=lambda: "now")

    def check(found):
        service.reenrich_existing(folder=folder, music_id="1", canonical_url="u", fetch_meta=lambda url: found)
        return json.loads((folder / "metadata.json").read_text())

    return check


def test_an_older_sound_gets_its_song(tmp_path, monkeypatch):
    monkeypatch.setattr("sound_vault.ingest.song.look_up_song.__defaults__", (lambda url: PAGE,))
    data = _service_with_sound(tmp_path)({"spotify_url": TRACK, "album": "", "is_commercial": True})
    assert (data["spotify_url"], data["song_title"], data["song_artist"], data["song_checked_at"]) == (TRACK, "Somewhere Only We Know", "Keane", "now")


def test_no_song_is_remembered_but_silence_is_not(tmp_path):
    check = _service_with_sound(tmp_path)
    assert "song_checked_at" not in check({})  # TikTok did not answer: ask again another time
    assert check({"spotify_url": ""})["song_checked_at"] == "now"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_capture_script_reads_tiktoks_own_song_record():
    source = SCRIPT.read_text()
    function = source[source.index("function readMusicDetail") : source.index("// Scrape sound metadata + cover")]

    def read(song_id, platform=3, sound="7", asked="7"):
        songs = [{"platform": platform, "song_id": song_id}]
        music = {"id": sound, "title": "original sound", "isCopyrighted": True, "tt2dsp": {"tt_to_dsp_song_infos": songs}}
        code = f"{function};console.log(JSON.stringify(readMusicDetail({json.dumps({'musicInfo': {'music': music}})},{json.dumps(asked)})))"
        return json.loads(subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True).stdout)

    good = "0ll8uFnc0nANY35E0Lfxvg"
    assert read(good)["spotifyUrl"] == TRACK and read(good)["copyrighted"] is True
    assert read(good, platform=1)["spotifyUrl"] == ""  # another music service
    assert read("../../evil")["spotifyUrl"] == ""
    assert read(good, asked="8") == {}  # a different sound's record


def test_a_lookup_keeps_the_date_and_a_note_saved_meanwhile(tmp_path):
    folder = tmp_path / "sounds" / "1 - original sound"
    folder.mkdir(parents=True)
    path = folder / "metadata.json"
    path.write_text(json.dumps({"tiktok_music_id": "1", "packaged_at": "2025", "paths": {}}))

    def slow_page(url):
        path.write_text(json.dumps({**json.loads(path.read_text()), "user_notes": "for the intro"}))
        return {"spotify_url": "", "title": "a title"}

    service = IngestService(vault_root=tmp_path, downloader=object(), index_updater=lambda p: None, now=lambda: "now")
    service.reenrich_existing(folder=folder, music_id="1", canonical_url="u", fetch_meta=slow_page)
    data = json.loads(path.read_text())
    assert (data["user_notes"], data["packaged_at"], data["song_checked_at"]) == ("for the intro", "2025", "now")


def _vm_with_sounds(tmp_path, count):
    from sound_vault.ui.view_model import LibraryViewModel

    for number in range(1, count + 1):
        folder = tmp_path / "vault" / "sounds" / f"{number} - s"
        folder.mkdir(parents=True)
        (folder / "metadata.json").write_text(json.dumps({
            "tiktok_music_id": str(number), "tiktok_visible_title": "s", "saved_at": f"2026-01-{number:02d}",
            "canonical_url": f"https://www.tiktok.com/music/s-{number}",
        }))
    vm = LibraryViewModel(
        vault_root=tmp_path / "vault", index_path=tmp_path / "i.sqlite3", inbox_path=tmp_path / "i.jsonl",
        load_sidecars=False, sidecar_mode="summary",
    )
    vm.rebuild_index()
    return vm


def test_library_lookup_asks_each_sound_once_and_fills_the_filter(tmp_path, monkeypatch):
    class Downloader:
        def capture_metadata_only(self, url, *, dest_dir, music_id, should_stop=None):
            if music_id == "3":
                return {}  # no answer
            return {"title": "s", "artist": "a", "is_commercial": False, "spotify_url": TRACK if music_id == "2" else ""}

    def build(*, vault_root, db, transcriber="speech model"):
        from sound_vault.ingest.factory import make_index_updater

        assert transcriber is None
        return IngestService(vault_root=vault_root, downloader=Downloader(), index_updater=make_index_updater(vault_root, db))

    monkeypatch.setattr("sound_vault.ingest.factory.build_ingest_service", build)
    monkeypatch.setattr("sound_vault.ingest.song.look_up_song.__defaults__", (lambda url: PAGE,))
    vm = _vm_with_sounds(tmp_path, 3)
    assert vm.songs_to_look_up() == ["3", "2", "1"]
    assert [vm.look_up_song(m) for m in ("3", "2", "1")] == [None, True, False]
    assert vm.songs_to_look_up() == ["3"]
    assert [r.music_id for r in vm.search("", media_filter="has_song")] == ["2"]


def test_library_lookup_pauses_when_tiktok_stops_answering(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from sound_vault.ui.desktop import _SongLookupWorker

    vm = _vm_with_sounds(tmp_path, 8)
    asked, slept = [], []
    monkeypatch.setattr(vm, "look_up_song", lambda m, should_stop=None: asked.append(m))
    worker = _SongLookupWorker(vm, misses={"8": 3}, busy=lambda: False)
    monkeypatch.setattr(worker, "_sleep", slept.append)
    worker.run()
    assert asked == ["7", "6", "5", "4", "3", "2", "1"]  # 8 never answered before, so it is left alone
    assert [s for s in slept if s == worker.PAUSE_SECONDS] == [worker.PAUSE_SECONDS]
    assert slept.index(worker.PAUSE_SECONDS) == 5
    assert all(90 <= s <= 210 for s in slept if s != worker.PAUSE_SECONDS)

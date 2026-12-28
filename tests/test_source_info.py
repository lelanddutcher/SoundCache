"""Post details and the platform's own sound, from trimmed, anonymised real responses."""
import json
from pathlib import Path

import pytest

from sound_vault.ingest import source_info
from sound_vault.ingest.download import DownloadResult, _clean_info
from sound_vault.ingest.resolve import resolve
from sound_vault.ingest.service import IngestService
from sound_vault.ingest.source_info import fetch_source_info, from_ytdlp, page_info, sound_name
from sound_vault.vault.indexer import build_record

REEL = "https://www.instagram.com/reel/AAAreel0001/"
LICENSED = {"music_info": {"music_asset_info": {"audio_cluster_id": "1648", "title": "DANCE...", "display_artist": "Singer"}},
            "original_sound_info": None}
ORIGINAL = {"music_info": None, "original_sound_info": {
    "audio_asset_id": "2552", "original_audio_title": "Original audio", "ig_artist": {"username": "some.maker", "id": "1"}}}
REEL_INFO = {
    "extractor_key": "Instagram", "id": "AAAreel0001", "title": "Video by some.maker", "channel": "some.maker",
    "uploader": "Some Maker", "uploader_id": "123", "timestamp": 1781204846, "like_count": 1710, "comment_count": 23,
    "description": "#fyp\nMy new favorite effect, for sure!! 📸\n\n#ConcertPhotography", "webpage_url": REEL,
}


def reel_page(clips, code="AAAreel0001"):
    def media(code, clips):
        return {"code": code, "taken_at": 1781204846, "like_count": 1710, "comment_count": 23, "clips_metadata": clips,
                "user": {"username": "some.maker", "full_name": "Some Maker"},
                "caption": {"text": REEL_INFO["description"]}, "display_uri": "https://cdn.example/cover.jpg"}
    data = {"require": [[{"media": media("OTHERREEL", LICENSED)}, {"media": media(code, clips)}]]}
    return f'<script type="application/json"  data-sjs>{json.dumps(data)}</script>'


def youtube_page(title, source_id, *about):
    header = {"title": {"dynamicTextViewModel": {"text": {"content": title}, "rendererContext": {
                  "commandContext": {"onTap": {"innertubeCommand": {"watchEndpoint": {"videoId": source_id}}}}}}},
              "metadata": {"contentMetadataViewModel": {"metadataRows": [
                  {"metadataParts": [{"text": {"content": text}}]} for text in about]}}}
    data = {"engagementPanels": [{"header": {"pageHeaderViewModel": header}}]}
    return f"<script>var ytInitialData = {json.dumps(data)};</script>"


@pytest.fixture
def pages(monkeypatch):
    served = {}

    def fetch(url, headers=None):
        for part, body in served.items():
            if part in url:
                return body
        raise OSError(url)

    monkeypatch.setattr(source_info, "fetch_page", fetch)
    monkeypatch.setattr(source_info, "_ytdlp_info", lambda url: {})
    return served


def test_instagram_licensed_song(pages):
    pages["/embed/"] = r'{\"video_view_count\":11874,\"product_type\":\"clips\"}'
    pages["/reel/AAAreel0001/"] = reel_page(LICENSED)
    found = fetch_source_info(REEL + "?igsh=abc")
    assert found["native_sound"] == {
        "title": "DANCE...", "artist": "Singer", "is_original": False,
        "url": "https://www.instagram.com/reels/audio/1648/",
    }
    assert found["post"] | {"caption": ""} == {
        "caption": "", "author_name": "Some Maker", "author_handle": "some.maker",
        "author_url": "https://www.instagram.com/some.maker/", "posted_at": "2026-06-11T19:07:26+00:00",
        "views": 11874, "likes": 1710, "comments": 23, "hashtags": ["fyp", "concertphotography"], "url": REEL,
    }


def test_instagram_original_audio_takes_its_title_from_the_caption(pages):
    pages["/reel/AAAreel0001/"] = reel_page(ORIGINAL)
    found = page_info(REEL)
    assert found["native_sound"]["is_original"] is True
    assert found["native_sound"]["url"] == "https://www.instagram.com/reels/audio/2552/"
    assert sound_name(found, site="instagram") == ("My new favorite effect, for sure!! 📸", "Some Maker")


def test_short_with_someone_elses_song(pages):
    pages["/shorts/short000001"] = youtube_page("Despacito", "song0000001", "@singer")
    pages["/oembed"] = json.dumps({"title": "Practice gone wrong", "author_name": "Coach",
                                   "author_url": "https://www.youtube.com/@coach"})
    found = fetch_source_info("https://www.youtube.com/shorts/short000001?feature=share")
    assert found["native_sound"] == {
        "title": "Despacito", "artist": "singer", "is_original": False,
        "url": "https://www.youtube.com/source/song0000001/shorts",
    }
    assert (found["post"]["author_name"], found["post"]["author_handle"]) == ("Coach", "coach")
    assert found["post"]["url"] == "https://www.youtube.com/shorts/short000001"


def test_short_with_its_own_sound(pages):
    pages["/shorts/short000001"] = youtube_page("My clip", "short000001", "@coach")
    sound = page_info("https://www.youtube.com/shorts/short000001")["native_sound"]
    assert (sound["title"], sound["is_original"]) == ("My clip", True)


def test_youtube_video_keeps_its_title_and_gets_the_real_use_count(pages):
    pages["/source/song0000001/shorts"] = youtube_page("The Song (Cake Mix)", "song0000001", "@singer", "137K Shorts")
    info = {"extractor_key": "Youtube", "title": "Singer - The Song (Official Video)", "uploader": "Singer",
            "uploader_id": "@singer", "uploader_url": "https://www.youtube.com/@singer", "upload_date": "20091025",
            "description": "Out now #pop", "view_count": 5}
    found = source_info.combine(from_ytdlp(info), page_info("https://youtu.be/song0000001"))
    assert found["usage_count"] == 137_000
    assert found["native_sound"]["artist"] == "Singer"
    assert found["post"]["posted_at"] == "2009-10-25"
    assert found["post"]["hashtags"] == ["pop"]
    assert sound_name(found, site="Youtube") == ("", "Singer")


def test_video_without_a_sound_page_and_blocked_pages_give_nothing(pages):
    pages["/source/song0000001/shorts"] = "<script>var ytInitialData = {};</script>"
    assert page_info("https://youtu.be/song0000001") == {}
    assert page_info(REEL) == {}
    assert fetch_source_info(REEL)["post"] == {}


def test_tiktok_post(pages):
    item = {"desc": "how many frogs? #Minecraft", "createTime": "1654632929", "author": {"uniqueId": "maker", "nickname": "Maker"},
            "stats": {"playCount": 607400, "diggCount": 99200, "commentCount": 1270},
            "textExtra": [{"hashtagName": "minecraft"}, {"hashtagName": ""}],
            "music": {"id": "7106", "title": "original sound", "authorName": "Maker", "original": True}}
    data = {"__DEFAULT_SCOPE__": {"webapp.video-detail": {"itemInfo": {"itemStruct": item}}}}
    pages["/video/71"] = f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">{json.dumps(data)}</script>'
    found = fetch_source_info("https://www.tiktok.com/@maker/video/71?_r=1")
    assert found["post"]["views"] == 607400
    assert found["post"]["hashtags"] == ["minecraft"]
    assert found["post"]["url"] == "https://www.tiktok.com/@maker/video/71"
    assert found["native_sound"]["url"] == "https://www.tiktok.com/music/sound-7106"


def test_other_sites_use_yt_dlp_standard_names():
    x = from_ytdlp({"extractor_key": "Twitter", "title": "Rockets - At dawn…", "description": "At dawn https://t.co/x",
                    "uploader": "Rockets", "uploader_id": "rockets", "uploader_url": "https://twitter.com/rockets",
                    "timestamp": 1701972573, "view_count": 5087040})
    assert (x["post"]["author_handle"], x["post"]["views"], x["native_sound"]) == ("rockets", 5087040, {})
    assert sound_name(x, site="Twitter") == ("At dawn", "Rockets")
    cloud = from_ytdlp({"extractor_key": "Soundcloud", "title": "Mood", "track": "Mood", "artist": "Band",
                        "uploader": "Band", "uploader_id": "183", "uploader_url": "https://soundcloud.com/band"})
    assert cloud["post"]["author_handle"] == ""  # the id is a number, not a handle
    assert (cloud["native_sound"]["title"], cloud["native_sound"]["artist"]) == ("Mood", "Band")


@pytest.mark.parametrize("caption, title", [
    ("#a #b\n.\nhello there #c", "hello there"),
    ("word " * 30, "word word word word word word word word word word word word"),
    ("あ" * 80, "あ" * 60),
    ("#only #tags", ""),
    ("", ""),
])
def test_caption_title(caption, title):
    assert source_info._caption_title(caption) == title


class _Downloader:
    def __init__(self, info):
        self.info = info

    def download(self, url, *, dest_dir, basename, source_id=None, **_):
        audio = Path(dest_dir) / f"{basename}.m4a"
        audio.write_bytes(b"\x00audio")
        return DownloadResult(ok=True, audio_path=audio, info=self.info, method="yt-dlp")


def _service(vault, info=None):
    return IngestService(
        vault_root=vault, downloader=_Downloader(info), now=lambda: "2026-12-23T00:00:00Z",
        resolve_source=lambda url: resolve(url, resolver=lambda u: (u, None)),
        tagger=lambda src, dst, tags: dst.write_bytes(src.read_bytes()),
    )


def test_saved_reel_is_named_after_its_song_and_found_by_its_caption(tmp_path, pages):
    pages["/reel/AAAreel0001/"] = reel_page(LICENSED)
    out = _service(tmp_path, _clean_info(REEL_INFO)).ingest_url(REEL)
    metadata = json.loads((out.folder / "metadata.json").read_text())
    assert metadata["usage_count"] is None  # likes are not uses
    assert metadata["post"]["likes"] == 1710
    record = build_record(tmp_path, metadata)
    assert (record.title, record.artist) == ("DANCE...", "Singer")
    assert record.hashtags == ("fyp", "concertphotography")
    for words in ("favorite effect", "#concertphotography", "some.maker"):
        assert words in record.search_text


def test_refresh_adds_the_details_and_keeps_a_note_saved_meanwhile(tmp_path, pages):
    service = _service(tmp_path, _clean_info(REEL_INFO | {"description": ""}))
    out = service.ingest_url(REEL)
    path = out.folder / "metadata.json"
    assert json.loads(path.read_text())["tiktok_visible_title"] == "Video by some.maker"
    pages["/reel/AAAreel0001/"] = reel_page(LICENSED)

    def fetch(url):
        found = fetch_source_info(url)
        path.write_text(json.dumps(json.loads(path.read_text()) | {"user_notes": "for the wedding edit"}))
        return found

    refresh = {"folder": out.folder, "music_id": out.music_id, "canonical_url": REEL}
    assert service.reenrich_existing(**refresh, fetch_meta=fetch)["filled"] == ["post", "platform sound", "title"]
    metadata = json.loads(path.read_text())
    assert metadata["user_notes"] == "for the wedding edit"
    assert metadata["tiktok_visible_title"] == "DANCE..."
    assert metadata["source_artist"] == "Singer"
    assert service.reenrich_existing(**refresh, fetch_meta=lambda url: {})["status"] == "unchanged"
    assert json.loads(path.read_text()) == metadata


def test_library_refresh_asks_the_right_site(tmp_path, pages, monkeypatch):
    from sound_vault.ui.view_model import LibraryViewModel

    out = _service(tmp_path / "vault", _clean_info(REEL_INFO | {"description": ""})).ingest_url(REEL)
    metadata = json.loads((out.folder / "metadata.json").read_text())
    metadata.pop("post")  # saved by an older version
    (out.folder / "metadata.json").write_text(json.dumps(metadata))
    pages["/reel/AAAreel0001/"] = reel_page(LICENSED)
    monkeypatch.setattr(IngestService, "_download_thumbnail", lambda *a: None)
    vm = LibraryViewModel(vault_root=tmp_path / "vault", index_path=tmp_path / "index.sqlite3")
    vm.db.rebuild([build_record(tmp_path / "vault", metadata)])
    assert [r.music_id for r in vm.sounds_needing_enrichment()] == ["AAAreel0001"]
    assert vm._reenrich_incomplete(["AAAreel0001"], 1)["enriched"] == 1
    assert vm.db.get("AAAreel0001").raw["native_sound"]["title"] == "DANCE..."

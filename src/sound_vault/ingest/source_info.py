"""Where a sound came from: the post, who made it, and the platform's own page for the sound.

yt-dlp knows the post. It does not know the sound, but the public pages of Instagram, YouTube
and TikTok do, without a login. Everything here is best effort: an unknown field stays out.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any, Iterator
import urllib.parse

from sound_vault.ingest.resolve import (
    _IG_RE, _TT_VIDEO_RE, _YT_SHORT_RE, _YT_SHORTS_RE, _YT_WATCH_RE,
    _strip_query, _tiktok_music_url, classify_platform, fetch_page, tiktok_item_from_html,
)
from sound_vault.vault.hashtags import HASHTAG_RE, extract_hashtags_from_text, unique_hashtags

_JSON_SCRIPT_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.DOTALL)
_YT_DATA_RE = re.compile(r"ytInitialData\s*=\s*(\{.*?\});\s*</script>", re.DOTALL)
_IG_VIEWS_RE = re.compile(r'video_view_count\\*":(\d+)')
_SHORTS_COUNT_RE = re.compile(r"([\d.,]+)\s*([KMB]?) Shorts?")
_URL_RE = re.compile(r"https?://\S+")
_GENERIC_SOUND_RE = re.compile(r"original (?:audio|sound)\b", re.IGNORECASE)
_TITLE_LENGTH = 60
# These sites have no titles; yt-dlp makes one up ("Video by <handle>").
_UNTITLED_SITES = {"instagram", "twitter", "facebook", "threads", "bluesky"}


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _iso(timestamp: Any) -> str:
    seconds = _int(timestamp)
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds else ""


def _holders(node: Any, key: str) -> Iterator[dict]:
    """Every object that has ``key``, at any depth."""
    if isinstance(node, dict) and key in node:
        yield node
    for value in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
        yield from _holders(value, key)


def _find(node: Any, key: str) -> Iterator[Any]:
    return (holder[key] for holder in _holders(node, key))


# --- yt-dlp ---------------------------------------------------------------------------------


def from_ytdlp(info: dict) -> dict[str, dict]:
    """The post, and a named track when there is one, from yt-dlp's standard fields."""
    site = str(info.get("extractor_key") or "").lower()
    title, description = (str(info.get(key) or "").strip() for key in ("title", "description"))
    author_url = info.get("uploader_url") or info.get("channel_url") or ""
    # An uploader_id is a handle on some sites and a number on others. The profile link tells.
    user = str(info.get("uploader_id") or "").lstrip("@")
    handle = user if user and author_url.rstrip("/").rsplit("/", 1)[-1].lstrip("@") == user else ""
    if site == "instagram":
        handle = info.get("channel") or ""
        author_url = f"https://www.instagram.com/{handle}/" if handle else ""
    caption = description
    if site == "youtube" and title:  # the title is what the creator wrote on the post
        caption = f"{title}\n\n{description}".strip()
    day = str(info.get("upload_date") or "")
    post = {
        "caption": caption,
        "author_name": info.get("uploader") or info.get("channel") or handle,
        "author_handle": handle,
        "author_url": author_url,
        "posted_at": _iso(info.get("timestamp")) or (f"{day[:4]}-{day[4:6]}-{day[6:]}" if len(day) == 8 else ""),
        "views": _int(info.get("view_count")),
        "likes": _int(info.get("like_count")),
        "comments": _int(info.get("comment_count")),
        "hashtags": list(extract_hashtags_from_text(caption)),
        "url": info.get("webpage_url") or info.get("original_url") or "",
    }
    track = info.get("track")
    sound = {"title": track, "artist": info.get("artist") or "", "url": "", "is_original": None} if track else {}
    return {"post": post, "native_sound": sound}


# --- Public pages ---------------------------------------------------------------------------


def _instagram(html: str, code: str, url: str) -> dict[str, Any]:
    media = next(
        (
            item
            for script in _JSON_SCRIPT_RE.findall(html)
            if '"clips_metadata"' in script
            for item in _holders(json.loads(script), "clips_metadata")
            if item.get("code") == code  # the page also holds other people's reels
        ),
        None,
    )
    if media is None:
        return {}
    user = media.get("user") or {}
    handle = user.get("username") or ""
    caption = (media.get("caption") or {}).get("text") or ""
    clips = media.get("clips_metadata") or {}
    song = (clips.get("music_info") or {}).get("music_asset_info") or {}
    original = clips.get("original_sound_info") or {}
    audio_id = song.get("audio_cluster_id") or original.get("audio_asset_id")
    sound: dict[str, Any] = {}
    if song or original:
        sound = {
            "title": song.get("title") or original.get("original_audio_title") or "",
            "artist": song.get("display_artist") or (original.get("ig_artist") or {}).get("username") or "",
            "url": f"https://www.instagram.com/reels/audio/{audio_id}/" if audio_id else "",
            "is_original": not song,
        }
    return {
        "post": {
            "caption": caption,
            "author_name": user.get("full_name") or handle,
            "author_handle": handle,
            "author_url": f"https://www.instagram.com/{handle}/" if handle else "",
            "posted_at": _iso(media.get("taken_at")),
            "views": _int(media.get("view_count")),
            "likes": _int(media.get("like_count")),
            "comments": _int(media.get("comment_count")),
            "hashtags": list(extract_hashtags_from_text(caption)),
            "url": url,
        },
        "native_sound": sound,
        "thumbnail": media.get("display_uri") or "",
    }


def _instagram_views(page: str, headers: dict[str, str]) -> int | None:
    """Only the small embed version of a reel gives its view count."""
    try:
        found = _IG_VIEWS_RE.search(fetch_page(f"{page}embed/captioned/", headers))
    except Exception:  # noqa: BLE001 - keep the rest of the post
        return None
    return int(found[1]) if found else None


def _youtube(html: str, video_id: str, *, short: bool) -> dict[str, Any]:
    """The sound from a Short's page, or from the sound page of an ordinary video."""
    data = _YT_DATA_RE.search(html)
    result: dict[str, Any] = {"post": {"url": f"https://www.youtube.com/shorts/{video_id}"}} if short else {}
    header = next(_find(json.loads(data[1]), "pageHeaderViewModel"), None) if data else None
    if not header:
        return result  # this video's sound can't be used in Shorts
    title = next((t["content"] for t in _holders(header.get("title"), "content")), "")
    source_id = next(_find(header.get("title"), "videoId"), "")
    own = source_id == video_id
    about = [text for text in _find(header.get("metadata"), "content") if isinstance(text, str)]
    handle = next((text.lstrip("@") for text in about if text.startswith("@")), "")
    result["native_sound"] = {
        "title": title,
        "artist": "" if own else handle,  # its own sound: the video's author, whose real name yt-dlp has
        "url": f"https://www.youtube.com/source/{source_id or video_id}/shorts",
        "is_original": own if short and source_id else None,
    }
    count = next((m for m in map(_SHORTS_COUNT_RE.fullmatch, about) if m), None)
    if count:
        scale = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[count[2]]
        result["usage_count"] = round(float(count[1].replace(",", "")) * scale)
    return result


def _tiktok(html: str, url: str) -> dict[str, Any]:
    item = tiktok_item_from_html(html)
    if not item:
        return {}
    author, stats, music = (item.get(key) or {} for key in ("author", "stats", "music"))
    caption, handle = item.get("desc") or "", author.get("uniqueId") or ""
    tags = [str(extra.get("hashtagName") or "") for extra in item.get("textExtra") or []]
    return {
        "post": {
            "caption": caption,
            "author_name": author.get("nickname") or handle,
            "author_handle": handle,
            "author_url": f"https://www.tiktok.com/@{handle}" if handle else "",
            "posted_at": _iso(item.get("createTime")),
            "views": _int(stats.get("playCount")),
            "likes": _int(stats.get("diggCount")),
            "comments": _int(stats.get("commentCount")),
            "hashtags": list(unique_hashtags([*tags, *extract_hashtags_from_text(caption)])),
            "url": url,
        },
        "native_sound": {
            "title": music.get("title") or "",
            "artist": music.get("authorName") or "",
            "url": _tiktok_music_url(str(music["id"])),
            "is_original": music.get("original"),
        } if music.get("id") else {},
    }


def page_info(url: str) -> dict[str, Any]:
    """What the platform's own public page says, from one request. {} when it says nothing."""
    platform, path = classify_platform(url), urllib.parse.urlparse(url or "").path
    try:
        if platform == "instagram" and (found := _IG_RE.search(path)):
            page = f"https://www.instagram.com/{'p' if '/p/' in path else 'reel'}/{found['id']}/"
            # Without this header Instagram answers with an empty shell.
            headers = {"Sec-Fetch-Mode": "navigate"}
            result = _instagram(fetch_page(page, headers), found["id"], page)
            if result and result["post"]["views"] is None:
                result["post"]["views"] = _instagram_views(page, headers)
            return result
        if platform == "youtube":
            if found := _YT_SHORTS_RE.search(path):
                return _youtube(fetch_page(f"https://www.youtube.com/shorts/{found['id']}"), found["id"], short=True)
            if found := _YT_WATCH_RE.search(url) or _YT_SHORT_RE.search(url):
                page = f"https://www.youtube.com/source/{found['id']}/shorts"
                return _youtube(fetch_page(page), found["id"], short=False)
        if platform == "tiktok" and _TT_VIDEO_RE.search(path):
            return _tiktok(fetch_page(url), _strip_query(url))
    except Exception:  # noqa: BLE001 - a changed or blocked page must not stop an import
        pass
    return {}


# --- Together -------------------------------------------------------------------------------


def _known(fields: dict | None) -> dict:
    return {key: value for key, value in (fields or {}).items() if value not in (None, "", [])}


def combine(base: dict, newer: dict) -> dict[str, Any]:
    """``base`` with every field that ``newer`` knows."""
    merged = {**base, **_known(newer)}
    for key in ("post", "native_sound"):
        merged[key] = {**(base.get(key) or {}), **_known(newer.get(key))}
    sound = merged["native_sound"]
    if sound.get("title") and not sound.get("artist"):
        sound["artist"] = merged["post"].get("author_name") or ""
    return merged


def _ytdlp_info(url: str) -> dict:
    import yt_dlp

    from sound_vault.ingest.download import JS_RUNTIMES

    # YouTube's bot check hides the audio but not the title, author and counts.
    options = {"quiet": True, "no_warnings": True, "noplaylist": True, "ignore_no_formats_error": True, "js_runtimes": JS_RUNTIMES}
    with yt_dlp.YoutubeDL(options) as ydl:
        return ydl.extract_info(url, download=False) or {}


def _youtube_oembed(url: str) -> dict:
    query = urllib.parse.urlencode({"format": "json", "url": url})
    data = json.loads(fetch_page(f"https://www.youtube.com/oembed?{query}"))
    author_url = data.get("author_url") or ""
    return {
        "extractor_key": "Youtube", "title": data.get("title"), "uploader": data.get("author_name"),
        "uploader_url": author_url, "uploader_id": author_url.rsplit("/", 1)[-1] if "/@" in author_url else "",
        "thumbnail": data.get("thumbnail_url"), "webpage_url": url,
    }


def fetch_source_info(url: str) -> dict[str, Any]:
    """{"post": ..., "native_sound": ...} for a saved link, without downloading its audio.

    ``thumbnail`` and ``usage_count`` (videos that use the sound) are added when known."""
    platform, page = classify_platform(url), page_info(url)
    info: dict = {}
    if platform not in ("tiktok", "unknown") and not (page.get("post") or {}).get("author_handle"):
        for read in (_ytdlp_info, *([_youtube_oembed] if platform == "youtube" else [])):
            try:
                info = read(url)
            except Exception:  # noqa: BLE001 - removed, private or blocked: keep what the page gave
                continue
            if info.get("uploader"):
                break
    base = {**from_ytdlp(info), "thumbnail": info.get("thumbnail") or ""} if info else {}
    return combine(base, page)


def _caption_title(caption: str) -> str:
    """The first line of a caption that says something, without hashtags and links."""
    for line in caption.splitlines():
        line = " ".join(HASHTAG_RE.sub("", _URL_RE.sub("", line)).split())
        if any(char.isalnum() for char in line):
            if len(line) > _TITLE_LENGTH:
                cut = line[: _TITLE_LENGTH + 1]
                line = (cut.rsplit(" ", 1)[0] if " " in cut else cut[:_TITLE_LENGTH]).rstrip(" ,;:-–—")
            return line
    return ""


def sound_name(info: dict, *, site: str = "") -> tuple[str, str]:
    """(title, artist) for a sound that is not from TikTok. The title is "" when the site's own
    title is the best there is."""
    post, sound = info.get("post") or {}, info.get("native_sound") or {}
    title, artist = str(sound.get("title") or ""), str(sound.get("artist") or "")
    author = post.get("author_name") or ""
    if artist and artist.casefold() == str(post.get("author_handle") or "").casefold():
        artist = author or artist
    untitled = site.lower() in _UNTITLED_SITES
    # A video's own title beats YouTube's name for its sound, which can be a remix of the song.
    if _GENERIC_SOUND_RE.match(title) or not (untitled or sound.get("is_original") is False):
        title = ""
    if not title and untitled:
        title = _caption_title(post.get("caption") or "")
    return title, artist or author

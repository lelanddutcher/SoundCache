"""The released song behind a sound: its name, and safe links to open it.

TikTok knows the exact Spotify track for many sounds, including uploads that only say
"original sound". It gives the track's ID; the name comes from the track's public page.
"""
from __future__ import annotations

import html
import re
import urllib.parse
import urllib.request
from typing import Any, Callable

_TRACK = re.compile(r"https://open\.spotify\.com/track/([A-Za-z0-9]{22})")


def spotify_track_id(url: str) -> str | None:
    found = _TRACK.fullmatch((url or "").strip())
    return found[1] if found else None


def _fetch(url: str) -> str:
    from sound_vault.workers.oembed import _default_ssl_context

    request = urllib.request.Request(url, headers={"User-Agent": "SoundCache"})  # a browser gets a page without the name
    with urllib.request.urlopen(request, timeout=12, context=_default_ssl_context()) as response:  # nosec B310 - fixed https host
        return response.read(2_000_000).decode("utf-8", "replace")


def look_up_song(spotify_url: str, fetch: Callable[[str], str] = _fetch) -> dict[str, str]:
    """{title, artist} from Spotify's public track page, or {} when it can't be read."""
    track = spotify_track_id(spotify_url)
    if not track:
        return {}
    try:
        page = fetch(f"https://open.spotify.com/track/{track}")
    except Exception:  # noqa: BLE001 - the link still works without a name
        return {}

    def tag(name: str) -> str:
        found = re.search(rf'<meta property="og:{name}" content="([^"]*)"', page)
        return html.unescape(found[1]).strip() if found else ""

    title, about = tag("title"), tag("description").split(" · ")
    # The description reads "Artist · Album · Song · 2004". Anything else is a page we don't know.
    return {"title": title, "artist": about[0]} if title and len(about) >= 3 else {}


def youtube_search_url(title: str, artist: str) -> str:
    query = urllib.parse.urlencode({"search_query": f"{artist} {title}".strip()})
    return f"https://www.youtube.com/results?{query}"


def song_fields(info: dict[str, Any], look_up: Callable[[str], dict[str, str]] = look_up_song) -> dict[str, Any]:
    """The metadata.json fields for the song that a capture found."""
    url = str(info.get("spotify_url") or "").strip()
    song = look_up(url) if spotify_track_id(url) else {}
    return {
        "spotify_url": url,
        "song_title": song.get("title", ""),
        "song_artist": song.get("artist", ""),
        "album": str(info.get("album") or "").strip(),
        "is_commercial": info.get("is_commercial"),
    }

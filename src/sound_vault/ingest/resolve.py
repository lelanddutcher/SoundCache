"""Resolve and classify shared social-media URLs before ingest.

Ported and generalized from the organizer's normalize_tiktok_sound_url.py.
Pure stdlib: it follows redirects to a canonical URL, classifies the platform,
and extracts a best-effort source id (TikTok music id, video id, etc.). The
downloader/packager finalize the rest.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from sound_vault.url_safety import is_safe_public_url, is_safe_to_fetch


def _build_ssl_context() -> ssl.SSLContext | None:
    """Use certifi's CA bundle when available.

    The macOS framework Python ships without a usable CA store, so stdlib
    urllib raises CERTIFICATE_VERIFY_FAILED without this. Falls back to the
    default context elsewhere.
    """
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - any certifi/ssl problem falls back to default
        return None


_SSL_CONTEXT = _build_ssl_context()

_MUSIC_RE = re.compile(r"/music/(?P<slug>.*?)-(?P<music_id>\d+)(?:$|[/?#])")
# Posts are /video/<id> (clips) or /photo/<id> (slideshows); both reference one sound.
_TT_VIDEO_RE = re.compile(r"/(?:video|photo)/(?P<video_id>\d+)")
_OEMBED_MUSIC_RE = re.compile(r"/music/(?P<slug>[^\"'?#/\s]+?)-(?P<music_id>\d+)")
_YT_WATCH_RE = re.compile(r"[?&]v=(?P<id>[A-Za-z0-9_-]{6,})")
_YT_SHORT_RE = re.compile(r"youtu\.be/(?P<id>[A-Za-z0-9_-]{6,})")
_YT_SHORTS_RE = re.compile(r"/shorts/(?P<id>[A-Za-z0-9_-]{6,})")
_IG_RE = re.compile(r"/(?:reel|reels|p|tv)/(?P<id>[A-Za-z0-9_-]+)")

Resolver = Callable[[str], "tuple[str | None, str | None]"]
# A MusicResolver turns a TikTok VIDEO/photo URL into its sound's canonical
# /music/<slug>-<id> URL (or None). Injected so resolve() stays pure by default.
MusicResolver = Callable[[str], "str | None"]


def _tiktok_music_url(music_id: str, slug: str | None = None) -> str:
    # A non-empty slug avoids the slug-less "/music/-<id>" form that can 404;
    # TikTok matches by the trailing id regardless of slug.
    return f"https://www.tiktok.com/music/{slug or 'sound'}-{music_id}"


# The typed, load-bearing field TikTok's own web app reads for a post's sound.
_SSR_SCRIPT_RE = re.compile(
    r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.DOTALL
)


def tiktok_item_from_html(html: str) -> dict:
    """The post (``itemStruct``) from a TikTok /video/ page's rehydration JSON, or {}."""
    import json as _json

    match = _SSR_SCRIPT_RE.search(html or "")
    if not match:
        return {}
    try:
        data = _json.loads(match.group(1))
        scope = (data or {}).get("__DEFAULT_SCOPE__") or {}
        item = ((scope.get("webapp.video-detail") or {}).get("itemInfo") or {}).get("itemStruct") or {}
    except (ValueError, TypeError, AttributeError):
        return {}
    return item if isinstance(item, dict) else {}


def _music_id_from_ssr_html(html: str) -> str | None:
    """Extract ``itemStruct.music.id`` from a TikTok /video/ page's rehydration JSON.
    Pure/testable; returns a numeric id string or None."""
    music = tiktok_item_from_html(html).get("music")
    music_id = str((music.get("id") if isinstance(music, dict) else "") or "").strip()
    return music_id if music_id.isdigit() else None


def fetch_page(url: str, headers: dict[str, str] | None = None) -> str:
    """A public page as a browser without a login gets it. Raises on any failure."""
    if not is_safe_public_url(url):
        raise ValueError("refused unsafe URL")
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html",
            "Accept-Language": "en-US,en",
            **(headers or {}),
        },
    )
    with _OPENER.open(request, timeout=20) as response:  # nosec B310 - validated public URL, safe-redirect handler
        return response.read(6_000_000).decode("utf-8", "replace")


def tiktok_music_id_via_ssr(video_url: str) -> str | None:
    """Resolve a TikTok /video/ post to its sound id by reading the page's own
    server-rendered rehydration JSON (``itemStruct.music.id``) — the same first-party
    field TikTok's frontend uses. Far more stable than scraping oEmbed HTML, and it's
    a plain HTTPS GET (no auth). ``/photo/`` slideshows are JS shells with no SSR
    payload, so this returns None for them (the capture browser resolves those).
    Best-effort: any fetch/parse failure returns None."""
    if not video_url or not is_safe_public_url(video_url):
        return None
    try:
        request = urllib.request.Request(
            video_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html",
            },
        )
        with _OPENER.open(request, timeout=20) as response:  # nosec B310 - validated public URL, safe-redirect handler
            body = response.read(3_000_000).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - resolution is best-effort, never fatal
        return None
    return _music_id_from_ssr_html(body)


def tiktok_sound_url_resolver(video_url: str) -> str | None:
    """A TikTok VIDEO/photo → sound ``/music/`` URL resolver that prefers the stable
    SSR ``music.id`` and falls back to oEmbed. Returns None when neither cheap signal
    works — the capture browser is then the authority (it reads music.id off the page
    it's already loading and navigates to the sound itself)."""
    music_id = tiktok_music_id_via_ssr(video_url)
    if music_id:
        return _tiktok_music_url(music_id)
    return tiktok_music_url_via_oembed(video_url)


def tiktok_music_url_via_oembed(video_url: str) -> str | None:
    """Resolve a TikTok video/photo URL to its sound's canonical /music/ URL via
    the public oEmbed endpoint (no auth). oEmbed's ``html`` embeds the
    ``/music/<slug>-<id>`` link. Best-effort: returns None on any failure."""
    import json as _json

    if not video_url or not is_safe_public_url(video_url):
        return None
    api = "https://www.tiktok.com/oembed?url=" + urllib.parse.quote(video_url, safe="")
    try:
        request = urllib.request.Request(
            api, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
        )
        with _OPENER.open(request, timeout=20) as response:  # nosec B310 - fixed oEmbed endpoint
            data = _json.loads(response.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - resolution is best-effort, never fatal
        return None
    match = _OEMBED_MUSIC_RE.search(str((data or {}).get("html") or ""))
    if not match:
        return None
    return _tiktok_music_url(match.group("music_id"), slug=match.group("slug"))


@dataclass(frozen=True)
class ResolvedSource:
    input_url: str
    final_url: str | None
    platform: str  # tiktok | instagram | youtube | other | unknown
    kind: str  # music | video | unknown
    canonical_url: str | None
    source_id: str | None
    slug: str | None
    title_guess: str | None
    share_music_id: str | None
    status: str  # ok | error
    error: str | None = None

    @property
    def music_id(self) -> str | None:
        if self.platform == "tiktok" and self.kind == "music":
            return self.source_id
        return None


def classify_platform(url: str) -> str:
    netloc = urllib.parse.urlparse((url or "").strip()).netloc.lower()
    if not netloc:
        return "unknown"
    host = netloc.split("@")[-1].split(":")[0]
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "instagram"
    if host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be":
        return "youtube"
    return "other"


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects to non-web schemes or private/internal hosts (SSRF)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        if not is_safe_public_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "refused unsafe redirect target", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener():
    handlers = [_SafeRedirectHandler()]
    if _SSL_CONTEXT is not None:
        handlers.append(urllib.request.HTTPSHandler(context=_SSL_CONTEXT))
    return urllib.request.build_opener(*handlers)


_OPENER = _build_opener()


def resolve_url(url: str) -> tuple[str | None, str | None]:
    # SSRF defense-in-depth: the relay already gates submissions, but anything
    # reaching here (incl. local/manual imports) is checked before we fetch.
    if not is_safe_to_fetch(url):
        return None, "URLError: refused unsafe URL (non-web scheme or private/internal host)"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _OPENER.open(request, timeout=25) as response:  # nosec B310 - validated http(s), public host, safe-redirect handler
            final = response.geturl()
        if final and not is_safe_public_url(final):
            return None, "URLError: refused unsafe redirect target"
        return final, None
    except Exception as exc:  # noqa: BLE001 - report any resolution failure verbatim
        return None, f"{type(exc).__name__}: {exc}"


def _strip_query(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", "", ""))


def _error(input_url: str, platform: str, final: str | None, message: str | None) -> ResolvedSource:
    return ResolvedSource(
        input_url=input_url,
        final_url=final,
        platform=platform,
        kind="unknown",
        canonical_url=None,
        source_id=None,
        slug=None,
        title_guess=None,
        share_music_id=None,
        status="error",
        error=message,
    )


def resolve(
    url: str, *, resolver: Resolver = resolve_url, music_resolver: MusicResolver | None = None
) -> ResolvedSource:
    raw = (url or "").strip()
    platform = classify_platform(raw)
    if not raw:
        return _error(url or "", platform, None, "empty url")

    final, err = resolver(raw)
    if err or not final:
        return _error(raw, platform, final, err or "no final url")

    final_platform = classify_platform(final)
    if final_platform != "unknown":
        platform = final_platform

    parsed = urllib.parse.urlparse(final)
    share_music_id = (urllib.parse.parse_qs(parsed.query).get("share_music_id") or [None])[0]

    if platform == "tiktok":
        music = _MUSIC_RE.search(parsed.path.rstrip("/") + "/")
        if music:
            slug = urllib.parse.unquote(music.group("slug"))
            return ResolvedSource(
                input_url=raw,
                final_url=final,
                platform="tiktok",
                kind="music",
                canonical_url=_strip_query(final),
                source_id=music.group("music_id"),
                slug=slug,
                title_guess=slug.replace("-", " ").strip(),
                share_music_id=share_music_id,
                status="ok",
            )
        # A dead/expired short link redirects to the TikTok home (path "/" or
        # "/?_r=1") — don't silently report ok with no id; fail loudly.
        if parsed.path.strip("/") == "":
            return _error(raw, "tiktok", final, "short link expired or invalid (redirected to TikTok home)")

        # It's a VIDEO/photo post. Resolve it to the underlying SOUND so we capture
        # the clean, full /music/ entry instead of the trimmed clip. share_music_id
        # (free, on some share URLs) wins; otherwise the injected resolver (oEmbed).
        music_url = _tiktok_music_url(share_music_id) if share_music_id else None
        if not music_url and music_resolver is not None:
            try:
                music_url = music_resolver(final)
            except Exception:  # noqa: BLE001 - resolution is best-effort
                music_url = None
        if music_url:
            mm = _MUSIC_RE.search(urllib.parse.urlparse(music_url).path.rstrip("/") + "/")
            if mm:
                slug = urllib.parse.unquote(mm.group("slug"))
                return ResolvedSource(
                    input_url=raw,
                    final_url=final,
                    platform="tiktok",
                    kind="music",
                    canonical_url=music_url,
                    source_id=mm.group("music_id"),
                    slug=slug,
                    title_guess=slug.replace("-", " ").strip() or None,
                    share_music_id=share_music_id,
                    status="ok",
                )
        video = _TT_VIDEO_RE.search(parsed.path)
        return ResolvedSource(
            input_url=raw,
            final_url=final,
            platform="tiktok",
            kind="video",
            canonical_url=_strip_query(final),
            source_id=video.group("video_id") if video else None,
            slug=None,
            title_guess=None,
            share_music_id=share_music_id,
            status="ok",
        )

    if platform == "youtube":
        source_id = None
        for pattern in (_YT_WATCH_RE, _YT_SHORT_RE, _YT_SHORTS_RE):
            match = pattern.search(final)
            if match:
                source_id = match.group("id")
                break
        return ResolvedSource(
            input_url=raw,
            final_url=final,
            platform="youtube",
            kind="video",
            canonical_url=final,
            source_id=source_id,
            slug=None,
            title_guess=None,
            share_music_id=None,
            status="ok",
        )

    if platform == "instagram":
        match = _IG_RE.search(parsed.path)
        return ResolvedSource(
            input_url=raw,
            final_url=final,
            platform="instagram",
            kind="video",
            canonical_url=final,
            source_id=match.group("id") if match else None,
            slug=None,
            title_guess=None,
            share_music_id=None,
            status="ok",
        )

    return ResolvedSource(
        input_url=raw,
        final_url=final,
        platform=platform,
        kind="video",
        canonical_url=final,
        source_id=None,
        slug=None,
        title_guess=None,
        share_music_id=None,
        status="ok",
    )

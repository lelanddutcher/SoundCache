from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
import hashlib
import json
import re
from sound_vault.vault.metadata_io import read_json_lenient
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Literal, Mapping

from sound_vault import __version__
from sound_vault.vault.hashtags import (
    enrich_video_record_hashtags,
    unique_hashtags,
)

SidecarMode = Literal["none", "summary", "full"]


def clean_sound_title(value: Any) -> str:
    title = str(value or "").strip()
    for prefix in ("♬", "🎵", "🎶"):
        if title.startswith(prefix):
            title = title[len(prefix) :].strip()
    return title.removeprefix("-").strip()


@dataclass(frozen=True)
class CatalogStats:
    catalog_rows: int
    unique_catalog_ids: int
    duplicate_catalog_rows: int
    malformed_rows: int
    packaged_sound_folders: int


@dataclass(frozen=True)
class AssociatedVideo:
    rank: int
    video_id: str
    author_handle: str
    video_url: str
    description: str
    video_path: Path | None = None
    screenshot_path: Path | None = None
    page_title: str = ""
    captured_at: str = ""
    download_bytes: int | None = None
    hashtags: tuple[str, ...] = ()


def _load_json(text: str | None, kind: type) -> Any:
    """Parsed ``text`` when it is a ``kind`` (dict or list), else an empty one."""
    try:
        data = json.loads(text) if text else None
    except (TypeError, json.JSONDecodeError):
        data = None
    return data if isinstance(data, kind) else kind()


def _load_paths(text: str | None) -> tuple[Path, ...]:
    return tuple(Path(str(p)) for p in _load_json(text, list) if p)


def _load_videos(text: str | None) -> tuple[AssociatedVideo, ...]:
    return tuple(
        AssociatedVideo(
            rank=int(entry.get("rank") or 0),
            video_id=str(entry.get("video_id") or ""),
            author_handle=str(entry.get("author_handle") or ""),
            video_url=str(entry.get("video_url") or ""),
            description=str(entry.get("description") or ""),
            video_path=Path(entry["video_path"]) if entry.get("video_path") else None,
            screenshot_path=Path(entry["screenshot_path"]) if entry.get("screenshot_path") else None,
            page_title=str(entry.get("page_title") or ""),
            captured_at=str(entry.get("captured_at") or ""),
            download_bytes=entry.get("download_bytes"),
            hashtags=tuple(entry.get("hashtags") or ()),
        )
        for entry in _load_json(text, list)
        if isinstance(entry, dict)
    )


def _dump_raw(raw: dict[str, Any]) -> str:
    try:
        return json.dumps(raw or {}, ensure_ascii=False)
    except (TypeError, ValueError):
        return "{}"


def _dump_paths(paths: tuple[Path, ...]) -> str:
    return json.dumps([str(p) for p in paths], ensure_ascii=False)


def _dump_videos(videos: tuple[AssociatedVideo, ...]) -> str:
    rows = [{f.name: getattr(video, f.name) for f in fields(video)} for video in videos]
    return json.dumps(rows, ensure_ascii=False, default=str)  # default: paths


# Fields a record in the index keeps as JSON text and decodes on each read. The list
# never reads them, and decoded they are most of the time and memory a big library takes.
_PACKED_LOADERS: tuple[tuple[str, Callable[[str], Any]], ...] = (
    ("raw", lambda text: _load_json(text, dict)),
    ("evidence_images", _load_paths),
    ("associated_videos", _load_videos),
)


class _PackedFields:
    __slots__ = ("_packed", "_playable")

    def __getattr__(self, name: str) -> Any:  # only called for an unset slot
        for position, (field_name, load) in enumerate(_PACKED_LOADERS):
            if field_name == name:
                return load(object.__getattribute__(self, "_packed")[position])
        raise AttributeError(name)


@dataclass(frozen=True, slots=True)
class SoundRecord(_PackedFields):
    music_id: str
    title: str
    artist: str
    tags: tuple[str, ...]
    status: str
    raw: dict[str, Any]
    associated_video_count: int = 0
    added_at: str = ""
    packaged_at: str = ""
    folder_path: Path | None = None
    local_audio_path: Path | None = None
    artwork_path: Path | None = None
    evidence_images: tuple[Path, ...] = ()
    associated_videos: tuple[AssociatedVideo, ...] = ()
    hashtags: tuple[str, ...] = ()
    usage_count: int | None = None
    source_provider: str = ""
    source_confidence: str = ""
    vault_version: str = ""
    canonical_url: str = ""
    source_music_url: str = ""
    music_page_title: str = ""
    video_manifest_captured_at: str = ""
    transcript_text: str = ""
    transcript_language: str = ""
    transcript_path: Path | None = None
    duration_seconds: float | None = None
    user_notes: str = ""
    # From sound_vault.vault.analysis: tempo (None = unknown) and the waveform.json path.
    bpm: float | None = None
    waveform_path: Path | None = None

    def pack(self, texts: tuple[str, str, str]) -> "SoundRecord":
        """Hold the _PACKED_LOADERS fields as these JSON texts from now on; returns self."""
        object.__setattr__(self, "_packed", texts)
        for name, _load in _PACKED_LOADERS:
            object.__delattr__(self, name)
        return self

    def packed(self) -> tuple[str, str, str]:
        """The JSON texts, packing the record first if it still holds decoded values."""
        try:
            return self._packed
        except AttributeError:
            self.pack((_dump_raw(self.raw), _dump_paths(self.evidence_images), _dump_videos(self.associated_videos)))
            return self._packed

    @property
    def has_playable_pointer(self) -> bool:
        """True when the metadata names audio to play: a local file or a preview URL."""
        if self.local_audio_path is not None:
            return True
        try:
            return self._playable
        except AttributeError:
            # Most sounds without audio name no source at all; the text shows that unparsed.
            packed = getattr(self, "_packed", None)
            playable = (not packed or _PLAYABLE_KEY.search(packed[0]) is not None) and _raw_has_playable_pointer(self.raw)
            object.__setattr__(self, "_playable", playable)
            return playable

    @property
    def search_text(self) -> str:
        post, sound, song = (_dict_at(self.raw, key) for key in ("post", "native_sound", "shazam"))
        if song.get("match") not in ("full", "part"):
            song = {}
        return " ".join(
            part
            for part in [
                self.music_id,
                self.title,
                self.artist,
                self.added_at,
                self.packaged_at,
                str(self.usage_count) if self.usage_count is not None else "",
                self.source_provider,
                self.source_confidence,
                self.vault_version,
                self.canonical_url,
                self.source_music_url,
                self.music_page_title,
                self.transcript_text,
                self.transcript_language,
                self.user_notes,
                f"{self.duration_seconds:.2f}" if self.duration_seconds is not None else "",
                *self.tags,
                *self.hashtags,
                *(f"#{tag}" for tag in self.hashtags),
                *(str(post.get(key) or "") for key in ("caption", "author_name", "author_handle")),
                *(str(source.get(key) or "") for source in (sound, song) for key in ("title", "artist")),
            ]
            if part
        ).lower()


def _dict_at(data: Any, key: str) -> dict[str, Any]:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


_PLAYABLE_KEY = re.compile(r'"(?:preview_url|audio_url|media_url|audio|preview|preview_audio|m4a|file)":')


def _raw_has_playable_pointer(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    for key in ("preview_url", "audio_url", "media_url"):
        value = raw.get(key)
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return True
    paths = raw.get("paths")
    if not isinstance(paths, dict):
        return False
    return any(paths.get(key) for key in ("audio", "preview", "preview_audio", "m4a", "file"))


# Canonical transcript states, shared by the inspector, filters, and health
# metrics so the whole app agrees on what an "empty" transcript box means.
TRANSCRIPT_STATES = ("available", "empty", "no_audio", "pending")


# Words speech recognition invents on music with no singing or talking ("Music Music
# Music", "you", "Thank you."). A transcript made only of these is not speech.
_PHANTOM_TRANSCRIPT_WORDS = frozenset({"music", "you", "thank", "thanks", "bye", "applause", "silence"})
_WORD = re.compile(r"[a-z']+")


def has_speech(text: str | None) -> bool:
    """True when ``text`` holds real words, not just recognition filler on an instrumental."""
    words = _WORD.findall((text or "").lower())
    return bool(words) and not set(words) <= _PHANTOM_TRANSCRIPT_WORDS


def transcript_state(record: "SoundRecord") -> str:
    """Classify a sound's transcript into one of :data:`TRANSCRIPT_STATES`.

    * ``available`` — transcript text exists.
    * ``empty``     — a transcript sidecar exists on disk but holds no text
                      (transcription ran and found no speech → an instrumental).
    * ``no_audio``  — there is no local audio, so nothing can be transcribed.
    * ``pending``   — audio exists but transcription has not run yet.

    Derived entirely from already-persisted fields. The on-disk check on
    ``transcript_path`` distinguishes a real "ran but empty" result from a
    sidecar that was deleted after indexing (which is treated as ``pending``).
    The SQL surfaces in :mod:`sound_vault.db.index_db` mirror this logic, minus
    the file-existence check (a coarse, stat-free approximation).
    """
    if has_speech(record.transcript_text):
        return "available"
    if (record.transcript_text or "").strip():
        return "empty"  # transcription ran; it only heard filler like "Music Music"
    path = record.transcript_path
    if path is not None and path.exists():
        return "empty"
    if record.local_audio_path is None:
        return "no_audio"
    return "pending"


# TikTok localizes "original sound" to the viewer's language.
_ORIGINAL_SOUND_NAMES = frozenset({
    "original sound", "originalton", "originalljud", "son original", "sonido original",
    "som original", "suono originale", "originalsound", "oryginalny dźwięk", "orijinal ses",
    "originele audio", "originallyd", "alkuperäinen ääni", "оригинальный звук", "suara asli",
    "âm thanh gốc", "เสียงต้นฉบับ", "オリジナル楽曲", "原声", "오리지널 사운드",
})
_PAGE_TITLE_COUNT = re.compile(r"^\(\d+\)\s*")
_PAGE_TITLE_SITE = re.compile(r"\s*\|\s*TikTok\s*$", re.IGNORECASE)


def _fold(text: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFKC", text or "").casefold().strip()


def display_title(record: "SoundRecord") -> str:
    """The name to show for a sound.

    Most TikTok sounds have a visible title like "♬ - Keith Whitley", which cleans to
    the creator's name, so the list would read "Keith Whitley / Keith Whitley". The music
    page's title, "(13)Keith Whitley - Miami, My Amy | TikTok", holds the song name;
    this returns "Miami, My Amy" in that case, and the visible title otherwise.
    """
    title = (record.title or "").strip()
    artist = (record.artist or "").strip()
    if title and _fold(title) != _fold(artist):
        return title
    page = _PAGE_TITLE_SITE.sub("", _PAGE_TITLE_COUNT.sub("", record.music_page_title or "")).strip()
    if artist and _fold(page).startswith(_fold(artist) + " - "):
        page = page[len(artist) + 3:].strip()
    elif " - " in page and not artist:
        page = page.split(" - ", 1)[1].strip()
    if _fold(page) in _ORIGINAL_SOUND_NAMES:
        return "original sound"
    if page and _fold(page) != _fold(artist):
        return page
    return title or record.music_id


def _normalize_tags(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        tag = value.strip()
        return (tag,) if tag else ()
    if isinstance(value, (list, tuple)):
        normalized = []
        for tag in value:
            if tag is None:
                continue
            tag_text = str(tag).strip()
            if tag_text:
                normalized.append(tag_text)
        return tuple(normalized)
    return ()


def _record_hashtags(data: dict[str, Any], videos: tuple[AssociatedVideo, ...]) -> tuple[str, ...]:
    tags: list[str] = []
    for value in (data.get("hashtags"), _dict_at(data, "post").get("hashtags"), data.get("associated_video_hashtags")):
        if isinstance(value, str):
            tags.append(value)
        elif isinstance(value, (list, tuple)):
            tags.extend(str(item) for item in value)
    for video in videos:
        tags.extend(video.hashtags)
    return unique_hashtags(tags)


def _safe_int(value: Any, *, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def _optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _audio_duration_seconds(audio_path: Path | None) -> float | None:
    if audio_path is None or not audio_path.exists():
        return None
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=4,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return _optional_float(result.stdout.strip())


def _duration_from_data_or_audio(data: dict[str, Any], audio_path: Path | None) -> float | None:
    duration = _optional_float(data.get("duration_seconds") or data.get("duration"))
    if duration is not None:
        return duration
    # Library indexing must stay fast and safe for first launch. Older V1 builds
    # only parsed catalog metadata; probing thousands of files with ffprobe during
    # a GUI rebuild can look like a hang or trigger target-machine instability.
    # Explicitly opt in for diagnostics/backfill jobs, not normal app indexing.
    if os.getenv("SOUND_VAULT_PROBE_AUDIO_DURATIONS") == "1":
        return _audio_duration_seconds(audio_path)
    return None


# The files whose content the list index reads. Of all others only the names matter to it.
_MANIFEST_NAME = "associated_videos_manifest.json"
_TRANSCRIPT_NAMES = ("transcript.json", "sound_transcript.json", "speech_transcript.json")
_CONTENT_INDEXED = {"metadata.json", _MANIFEST_NAME, *_TRANSCRIPT_NAMES}


class FolderListing:
    """The parts of one sound folder that the index uses, read once.

    Answers "does this file exist?" without another disk call, and gives the folder a
    fingerprint: the names of its files, plus time and size of each file whose content is
    indexed. The same fingerprint means the same index row. Names are compared directly, so
    a coarse folder time on a network share cannot hide an added or deleted file.

    On a network share each call costs milliseconds, so this leaves out what the index does
    not use, such as old transcription attempts. :meth:`covers` tells whether a file is in.
    """

    def __init__(self, folder: Path) -> None:
        self.folder = str(folder)
        self.files: dict[str, list[str]] = {}  # directory path -> sorted names in it
        self._folded: dict[str, set[str]] = {}
        self._stamps: dict[str, tuple[int, int]] = {}
        self.readable = True
        self._read(self.folder, lambda name: name in ("videos", "transcripts"))

    def _read(self, directory: str, wanted: Callable[[str], bool]) -> None:
        names: list[str] = []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink() and not os.path.exists(entry.path):
                        continue  # a broken link does not exist to the indexer
                    names.append(entry.name)
                    if entry.is_dir():
                        if wanted(entry.name):
                            in_transcripts = entry.name == "transcripts"
                            self._read(entry.path, lambda name, go=in_transcripts: go and name.startswith("local"))
                    elif entry.name in _CONTENT_INDEXED:
                        info = entry.stat()
                        self._stamps[entry.path] = (info.st_mtime_ns, info.st_size)
        except OSError:
            self.readable = False
            return
        names.sort()
        self.files[directory] = names
        self._folded[directory] = {name.lower() for name in names}

    def covers(self, path: Path, *, content: bool = False) -> bool:
        """True when the fingerprint changes if this file goes, or (``content``) is edited."""
        if str(path) == self.folder:
            return True
        return str(path) in self._stamps if content else str(path.parent) in self.files

    def names(self, subdirectory: str = "") -> list[str]:
        return self.files.get(f"{self.folder}/{subdirectory}" if subdirectory else self.folder, [])

    def exists(self, path: str) -> bool:
        directory, _, name = path.rpartition("/")
        known = self._folded.get(directory)
        # A plain name missing from the listing does not exist. Anything else (another
        # folder, accents the file system may normalise, "..") is left to the disk.
        if known is None or not name.isascii() or name in ("", ".", ".."):
            return os.path.exists(path)
        return name.lower() in known and (name in self.files[directory] or os.path.exists(path))

    def is_file(self, path: str) -> bool:
        if path.rpartition("/")[0] not in self.files:
            return os.path.isfile(path)
        return self.exists(path) and path not in self.files

    def fingerprint(self, salt: str, *, settled_before_ns: int) -> str:
        """Empty when the folder must be read again next time: it could not be listed, or a
        file is so new that a second edit could still get the same time."""
        if not self.readable or any(mtime >= settled_before_ns for mtime, _size in self._stamps.values()):
            return ""
        return _digest(salt, self.folder, sorted(self.files.items()), sorted(self._stamps.items()))


def _digest(*parts: Any) -> str:
    return hashlib.blake2b(repr(parts).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


def _path_exists(path: Path | str, listing: FolderListing | None) -> bool:
    return listing.exists(str(path)) if listing is not None else os.path.exists(path)


def _path_is_file(path: Path, listing: FolderListing | None) -> bool:
    return listing.is_file(str(path)) if listing is not None else path.is_file()


def _existing_path(value: Any) -> Path | None:
    if not value:
        return None
    try:
        path = Path(str(value))
        return path if path.exists() else None
    except (OSError, ValueError):
        return None


def _existing_or_rebased_path(value: Any, folder: Path | None, listing: FolderListing | None = None) -> Path | None:
    if not value:
        return None
    if listing is not None and str(value).startswith(listing.folder + "/"):
        path = Path(str(value)) if listing.exists(str(value)) else None
    else:
        path = _existing_path(value)
    if path is not None:
        return path
    if folder is None:
        return None
    try:
        rel = Path(str(value))
    except (OSError, ValueError):
        return None
    # Resolve a stored (typically vault-relative) path that didn't exist as-is.
    # Try the full relative path against the vault root then the sound folder
    # (handles sidecars in subdirs, e.g. transcripts/local_*/transcript.json),
    # then fall back to the basename in the folder (legacy direct-child layout).
    candidates: list[Path] = []
    if not rel.is_absolute():
        candidates.append(folder.parent.parent / rel)  # vault_root / "sounds/<name>/..."
        candidates.append(folder / rel)
    if rel.name:
        candidates.append(folder / rel.name)
    for candidate in candidates:
        try:
            if _path_exists(candidate, listing):
                return candidate
        except OSError:
            continue
    return None


def _rebased_path_no_validate(value: Any, folder: Path | None) -> Path | None:
    if not value:
        return None
    try:
        path = Path(str(value))
    except (OSError, ValueError):
        return None
    if folder is None:
        return path
    return folder / path.name


def _looks_like_sounds_root(path: Path) -> bool:
    if not path.exists() or not path.is_dir():
        return False
    try:
        for child in path.iterdir():
            if child.is_dir() and (child / "metadata.json").exists():
                return True
    except OSError:
        return False
    return False


def resolve_vault_root(path: Path) -> Path:
    """Normalize user-selected paths to the vault root."""
    selected = path.expanduser()
    if selected.name.lower() == "sounds" and _looks_like_sounds_root(selected):
        return selected.parent
    return selected


def _folder_from_data(
    vault_root: Path,
    music_id: str,
    data: dict[str, Any],
    folder_hint: Path | None = None,
    folder_lookup: dict[str, Path] | None = None,
    *,
    validate: bool = True,
) -> Path | None:
    if not validate:
        if folder_hint is not None:
            return folder_hint
        if folder_lookup and music_id in folder_lookup:
            return folder_lookup[music_id]
        paths = data.get("paths")
        if isinstance(paths, dict):
            raw = paths.get("folder")
            if raw:
                try:
                    return Path(str(raw))
                except (OSError, ValueError):
                    return None
        return None
    if folder_hint is not None and folder_hint.exists() and folder_hint.is_dir():
        return folder_hint
    paths = data.get("paths")
    if isinstance(paths, dict):
        folder = _existing_path(paths.get("folder"))
        if folder and folder.is_dir():
            return folder
    if folder_lookup and music_id in folder_lookup:
        return folder_lookup[music_id]
    sounds_root = vault_root / "sounds"
    if sounds_root.exists():
        matches = sorted(p for p in sounds_root.glob(f"{music_id} -*") if p.is_dir())
        if matches:
            return matches[0]
    return None


def _audio_from_data(
    folder: Path | None,
    data: dict[str, Any],
    *,
    scan_folder: bool = True,
    validate: bool = True,
    listing: FolderListing | None = None,
) -> Path | None:
    paths = data.get("paths")
    if isinstance(paths, dict):
        for key in ("audio", "preview", "preview_audio", "m4a", "file"):
            raw = paths.get(key)
            if not raw:
                continue
            if validate:
                path = _existing_or_rebased_path(raw, folder)
                if path and path.is_file():
                    return path
            else:
                candidate = _rebased_path_no_validate(raw, folder)
                if candidate is not None:
                    # A file renamed after packaging leaves a stale name in the metadata.
                    # Prefer the audio really in the folder; keep the name if there is none
                    # (the vault may just be offline).
                    if folder and scan_folder and not _path_is_file(candidate, listing):
                        return _folder_audio(folder, listing) or candidate
                    return candidate
    return _folder_audio(folder, listing) if folder and scan_folder else None


def _folder_audio(folder: Path, listing: FolderListing | None = None) -> Path | None:
    # Skip macOS "._name.m4a" shadows: on network volumes they sit beside the real file.
    names = (listing or FolderListing(folder)).names()
    return next((folder / n for n in names if n.endswith(".m4a") and not n.startswith("._")), None)


def _coerce_sidecar_mode(*, load_sidecars: bool, sidecar_mode: SidecarMode | None = None) -> SidecarMode:
    if sidecar_mode is not None:
        if sidecar_mode not in {"none", "summary", "full"}:
            raise ValueError(f"unknown sidecar mode: {sidecar_mode}")
        return sidecar_mode
    return "full" if load_sidecars else "none"


def _associated_videos(
    folder: Path | None,
    data: dict[str, Any],
    *,
    load_sidecars: bool = True,
    listing: FolderListing | None = None,
) -> tuple[AssociatedVideo, ...]:
    manifest_path = None
    paths = data.get("paths")
    if load_sidecars and isinstance(paths, dict):
        manifest_path = _existing_or_rebased_path(paths.get("associated_videos_manifest"), folder)
    if load_sidecars and manifest_path is None and folder:
        candidate = folder / "associated_videos_manifest.json"
        manifest_path = candidate if candidate.exists() else None
    records: list[dict[str, Any]] = []
    if manifest_path and load_sidecars:
        try:
            payload = read_json_lenient(manifest_path)
            if isinstance(payload, dict) and isinstance(payload.get("records"), list):
                records = [r for r in payload["records"] if isinstance(r, dict)]
        except (OSError, json.JSONDecodeError):
            records = []
    if not records:
        assets = data.get("assets")
        if isinstance(assets, list):
            records = [asset for asset in assets if isinstance(asset, dict) and asset.get("asset_type") == "associated_video"]
    if not records and load_sidecars and folder:
        videos_jsonl = folder / "videos.jsonl"
        if videos_jsonl.exists():
            try:
                with videos_jsonl.open("r", encoding="utf-8") as handle:
                    records = [json.loads(line) for line in handle if line.strip()]
                records = [record for record in records if isinstance(record, dict)]
            except (OSError, json.JSONDecodeError):
                records = []
    videos = []
    def video_asset_path(value: Any) -> Path | None:
        path = _existing_or_rebased_path(value, folder, listing)
        if path is not None or not value or folder is None:
            return path
        try:
            name = Path(str(value)).name
        except (OSError, ValueError):
            return None
        if not name:
            return None
        candidate = folder / "videos" / name
        try:
            return candidate if _path_exists(candidate, listing) else None
        except OSError:
            return None

    for idx, record in enumerate(records, start=1):
        record = enrich_video_record_hashtags(record)
        download = record.get("download")
        download_bytes = None
        if isinstance(download, dict):
            download_bytes = _optional_int(download.get("bytes"))
        videos.append(
            AssociatedVideo(
                rank=_safe_int(record.get("rank"), default=idx),
                video_id=str(record.get("video_id") or ""),
                author_handle=str(record.get("author_handle") or record.get("author") or ""),
                video_url=str(record.get("video_url") or record.get("source_url") or ""),
                description=str(record.get("description") or ""),
                video_path=video_asset_path(record.get("downloaded_video_path") or record.get("path")),
                screenshot_path=video_asset_path(record.get("screenshot_path")),
                page_title=str(record.get("page_title") or ""),
                captured_at=str(record.get("captured_at") or ""),
                download_bytes=download_bytes,
                hashtags=unique_hashtags(record.get("hashtags") or ()),
            )
        )
    return tuple(videos)


def _video_manifest_context(
    folder: Path | None,
    data: dict[str, Any],
    *,
    load_sidecars: bool = True,
    listing: FolderListing | None = None,
) -> dict[str, str]:
    if not load_sidecars:
        return {}
    manifest_path = None
    paths = data.get("paths")
    if isinstance(paths, dict):
        manifest_path = _existing_or_rebased_path(paths.get("associated_videos_manifest"), folder, listing)
    if manifest_path is None and folder:
        candidate = folder / "associated_videos_manifest.json"
        manifest_path = candidate if _path_exists(candidate, listing) else None
    if manifest_path is None:
        return {}
    try:
        payload = read_json_lenient(manifest_path)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        "source_music_url": str(payload.get("source_music_url") or ""),
        "music_page_title": str(payload.get("music_page_title") or ""),
        "captured_at": str(payload.get("captured_at") or ""),
    }


def _transcript_context(
    folder: Path | None,
    data: dict[str, Any],
    *,
    load_sidecars: bool = True,
    listing: FolderListing | None = None,
) -> dict[str, Any]:
    paths = data.get("paths")
    transcript_path = None
    if isinstance(paths, dict):
        transcript_path = _existing_or_rebased_path(
            paths.get("transcript") or paths.get("speech_transcript"),
            folder,
            listing,
        )
    v2 = data.get("speech_transcript_v2")
    v2_texts: list[str] = []
    v2_language = ""
    if isinstance(v2, dict):
        v2_language = str(v2.get("language") or v2.get("detected_language") or "")
        best_text = str(v2.get("best_text") or v2.get("text") or v2.get("transcript_text") or "").strip()
        if best_text:
            v2_texts.append(best_text)
        alternates = v2.get("alternates")
        if isinstance(alternates, list):
            for alternate in alternates:
                alternate_text = str(alternate or "").strip()
                if alternate_text and alternate_text not in v2_texts:
                    v2_texts.append(alternate_text)
    inline = data.get("transcript") or data.get("speech_transcript")
    if isinstance(inline, str) and inline.strip():
        text = " ".join(v2_texts + [inline.strip()]) if v2_texts else inline.strip()
        return {"text": text, "language": v2_language, "path": transcript_path}
    if isinstance(inline, dict):
        text = str(inline.get("text") or inline.get("transcript_text") or "").strip()
        if not text and isinstance(inline.get("segments"), list):
            parts = [
                str(segment.get("text") or "").strip()
                for segment in inline["segments"]
                if isinstance(segment, dict)
            ]
            text = " ".join(part for part in parts if part)
        combined = " ".join(v2_texts + ([text] if text else [])) if v2_texts else text
        if combined:
            return {
                "text": combined,
                "language": v2_language or str(inline.get("language") or inline.get("detected_language") or ""),
                "path": transcript_path,
            }
    if v2_texts:
        return {"text": " ".join(v2_texts), "language": v2_language, "path": transcript_path}
    if not load_sidecars:
        return {"text": "", "language": "", "path": transcript_path}
    if transcript_path is None and folder:
        for name in _TRANSCRIPT_NAMES:
            candidate = folder / name
            if _path_exists(candidate, listing):
                transcript_path = candidate
                break
    payload: dict[str, Any] = {}
    if transcript_path:
        try:
            loaded = read_json_lenient(transcript_path)
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, json.JSONDecodeError):
            payload = {}
    inline = data.get("transcript") or data.get("speech_transcript")
    if isinstance(inline, str) and inline.strip():
        payload = {**payload, "text": inline.strip()}
    elif isinstance(inline, dict):
        payload = {**payload, **inline}
    text = str(payload.get("text") or payload.get("transcript_text") or "").strip()
    if not text and isinstance(payload.get("segments"), list):
        parts = [
            str(segment.get("text") or "").strip()
            for segment in payload["segments"]
            if isinstance(segment, dict)
        ]
        text = " ".join(part for part in parts if part)
    return {
        "text": text,
        "language": str(payload.get("language") or payload.get("detected_language") or ""),
        "path": transcript_path,
    }


def _artwork_from_data(
    folder: Path | None,
    data: dict[str, Any],
    *,
    scan_folder: bool = True,
    validate: bool = True,
    listing: FolderListing | None = None,
) -> Path | None:
    paths = data.get("paths")
    if isinstance(paths, dict):
        for key in ("artwork", "cover_art", "cover", "thumbnail", "music_artwork"):
            raw = paths.get(key)
            if not raw:
                continue
            if validate:
                path = _existing_or_rebased_path(raw, folder)
                if path and path.is_file():
                    return path
            else:
                candidate = _rebased_path_no_validate(raw, folder)
                if candidate is not None:
                    return candidate
    assets = data.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            if str(asset.get("asset_type") or "") in {"artwork", "cover_art", "sound_artwork", "music_artwork"}:
                raw = asset.get("path")
                if not raw:
                    continue
                if validate:
                    path = _existing_path(raw)
                    if path and path.is_file():
                        return path
                else:
                    candidate = _rebased_path_no_validate(raw, folder)
                    if candidate is not None:
                        return candidate
    if folder and scan_folder:
        names = (listing or FolderListing(folder)).names()
        for prefix in ("artwork.", "cover.", "cover-art.", "sound-artwork.", "music-artwork.", "thumbnail."):
            for name in names:
                if name.startswith(prefix) and name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    if _path_is_file(folder / name, listing):
                        return folder / name
    return None


def _evidence_images(
    folder: Path | None, videos: tuple[AssociatedVideo, ...], listing: FolderListing | None = None
) -> tuple[Path, ...]:
    images: list[Path] = []
    if folder:
        names = (listing or FolderListing(folder)).names("videos")
        images.extend(folder / "videos" / name for name in names if name.endswith("-music-page.jpg"))
        images.extend(folder / "videos" / name for name in names if name.endswith(".jpg"))
    images.extend(video.screenshot_path for video in videos if video.screenshot_path is not None)
    deduped: list[Path] = []
    seen = set()
    for image in images:
        if image not in seen and _path_exists(image, listing):
            deduped.append(image)
            seen.add(image)
    return tuple(deduped)


def _catalog_music_id(data: dict[str, Any]) -> str:
    return str(data.get("tiktok_music_id") or data.get("music_id") or data.get("id") or "")


def _folder_metadata(folder: Path | None) -> dict[str, Any]:
    if folder is None:
        return {}
    metadata_path = folder / "metadata.json"
    try:
        payload = read_json_lenient(metadata_path)
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _merge_mutable_folder_metadata(catalog_data: dict[str, Any], folder: Path | None) -> dict[str, Any]:
    """Merge folder metadata written by workers over older catalog rows without losing catalog-only context."""
    metadata = _folder_metadata(folder)
    if not metadata:
        return catalog_data
    merged = dict(catalog_data)
    for key, value in metadata.items():
        if value not in (None, "", [], {}):
            merged[key] = value
    if isinstance(catalog_data.get("paths"), dict) or isinstance(metadata.get("paths"), dict):
        paths = {}
        if isinstance(catalog_data.get("paths"), dict):
            paths.update(catalog_data["paths"])
        if isinstance(metadata.get("paths"), dict):
            paths.update({key: value for key, value in metadata["paths"].items() if value not in (None, "")})
        merged["paths"] = paths
    return merged


def _subfolders(root: Path) -> list[Path]:
    """Direct subfolders sorted by name, from one directory read (no stat per folder)."""
    with os.scandir(root) as entries:
        return [root / name for name in sorted(entry.name for entry in entries if entry.is_dir())]


def inspect_catalog_stats(vault_root: Path) -> CatalogStats:
    vault_root = resolve_vault_root(vault_root)
    catalog_path = vault_root / "catalog" / "sounds.jsonl"
    catalog_rows = 0
    malformed_rows = 0
    music_ids: list[str] = []
    if catalog_path.exists():
        with catalog_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    malformed_rows += 1
                    continue
                if not isinstance(data, dict):
                    malformed_rows += 1
                    continue
                music_id = _catalog_music_id(data)
                if not music_id:
                    malformed_rows += 1
                    continue
                catalog_rows += 1
                music_ids.append(music_id)
    sounds_root = vault_root / "sounds"
    packaged_sound_folders = 0
    if sounds_root.exists():
        try:
            packaged_sound_folders = len(_subfolders(sounds_root))
        except OSError:
            packaged_sound_folders = 0
    unique_catalog_ids = len(set(music_ids))
    return CatalogStats(
        catalog_rows=catalog_rows,
        unique_catalog_ids=unique_catalog_ids,
        duplicate_catalog_rows=max(0, catalog_rows - unique_catalog_ids),
        malformed_rows=malformed_rows,
        packaged_sound_folders=packaged_sound_folders,
    )


def _sound_folders(vault_root: Path) -> list[Path]:
    sounds_root = vault_root / "sounds"
    if not sounds_root.exists() and _looks_like_sounds_root(vault_root):
        sounds_root = vault_root
    try:
        return _subfolders(sounds_root)
    except OSError:
        return []


def _sound_folder_lookup(folders: list[Path]) -> dict[str, Path]:
    lookup: dict[str, Path] = {}
    for folder in folders:
        music_id = folder.name.split(" -", 1)[0].strip()
        if music_id and music_id not in lookup:
            lookup[music_id] = folder
    return lookup


def _record_from_data(
    vault_root: Path,
    data: dict[str, Any],
    *,
    folder_hint: Path | None = None,
    folder_lookup: dict[str, Path] | None = None,
    load_sidecars: bool = True,
    sidecar_mode: SidecarMode | None = None,
    listing: FolderListing | None = None,
    metadata_merged: bool = False,
) -> SoundRecord | None:
    music_id = _catalog_music_id(data)
    if not music_id:
        return None
    mode = _coerce_sidecar_mode(load_sidecars=load_sidecars, sidecar_mode=sidecar_mode)
    read_summary = mode in {"summary", "full"}
    read_full = mode == "full"
    folder = _folder_from_data(vault_root, music_id, data, folder_hint, folder_lookup, validate=read_full)
    if read_summary and not metadata_merged:
        data = _merge_mutable_folder_metadata(data, folder)
        folder = _folder_from_data(vault_root, music_id, data, folder_hint, folder_lookup, validate=read_full) or folder
    if read_summary and folder is not None and (listing is None or listing.folder != str(folder)):
        listing = FolderListing(folder)
    audio = _audio_from_data(folder, data, scan_folder=read_summary, validate=read_full, listing=listing)
    videos = _associated_videos(folder, data, load_sidecars=read_full, listing=listing)
    # Summary reads include the small manifest: its music_page_title carries the song
    # name, which the list shows when the visible title is only the creator's name.
    manifest_context = _video_manifest_context(folder, data, load_sidecars=read_summary, listing=listing)
    transcript_context = _transcript_context(folder, data, load_sidecars=read_summary, listing=listing)
    hashtags = _record_hashtags(data, videos)
    artwork = _artwork_from_data(folder, data, scan_folder=read_summary, validate=read_full, listing=listing)
    evidence_images = _evidence_images(folder, videos, listing) if read_summary else ()
    video_count = _safe_int(data.get("associated_video_count"), default=len(videos))
    return SoundRecord(
        music_id=music_id,
        title=clean_sound_title(data.get("tiktok_visible_title") or data.get("title") or ""),
        artist=str(
            data.get("source_artist")
            or data.get("artist")
            or data.get("tiktok_author_or_copyright")
            or ""
        ),
        tags=_normalize_tags(data.get("tags")),
        status=str(data.get("status") or "unreviewed"),
        raw=data,
        associated_video_count=video_count,
        added_at=str(data.get("saved_at") or data.get("added_at") or ""),
        packaged_at=str(data.get("packaged_at") or ""),
        folder_path=folder,
        local_audio_path=audio,
        artwork_path=artwork,
        evidence_images=evidence_images,
        associated_videos=videos,
        hashtags=hashtags,
        usage_count=_optional_int(data.get("usage_count")),
        source_provider=str(data.get("source_provider") or ""),
        source_confidence=str(data.get("source_confidence") or ""),
        vault_version=str(data.get("vault_version") or ""),
        canonical_url=str(data.get("canonical_url") or data.get("mobile_music_url") or ""),
        source_music_url=manifest_context.get("source_music_url", ""),
        music_page_title=manifest_context.get("music_page_title", ""),
        video_manifest_captured_at=manifest_context.get("captured_at", ""),
        transcript_text=transcript_context.get("text", ""),
        transcript_language=transcript_context.get("language", ""),
        transcript_path=transcript_context.get("path"),
        duration_seconds=_duration_from_data_or_audio(data, audio),
        user_notes=str(data.get("user_notes") or ""),
        bpm=_optional_float(data.get("bpm")),
        waveform_path=_waveform_from_data(folder, data, validate=read_full),
    )


def _waveform_from_data(folder: Path | None, data: dict[str, Any], *, validate: bool) -> Path | None:
    paths = data.get("paths")
    raw = paths.get("waveform") if isinstance(paths, dict) else None
    if not raw:
        return None
    return _existing_or_rebased_path(raw, folder) if validate else _rebased_path_no_validate(raw, folder)


def _data_from_record(record: SoundRecord) -> dict[str, Any]:
    data = dict(record.raw) if isinstance(record.raw, dict) else {}
    data.setdefault("tiktok_music_id", record.music_id)
    data.setdefault("tiktok_visible_title", record.title)
    data.setdefault("source_artist", record.artist)
    data.setdefault("tags", list(record.tags))
    data.setdefault("hashtags", list(record.hashtags))
    data.setdefault("status", record.status)
    data.setdefault("associated_video_count", record.associated_video_count)
    data.setdefault("saved_at", record.added_at)
    data.setdefault("packaged_at", record.packaged_at)
    data.setdefault("usage_count", record.usage_count)
    data.setdefault("source_provider", record.source_provider)
    data.setdefault("source_confidence", record.source_confidence)
    data.setdefault("vault_version", record.vault_version)
    data.setdefault("canonical_url", record.canonical_url)
    data.setdefault("user_notes", record.user_notes)
    if record.bpm is not None:
        data.setdefault("bpm", record.bpm)
    paths = dict(data.get("paths") if isinstance(data.get("paths"), dict) else {})
    if record.folder_path is not None:
        paths.setdefault("folder", str(record.folder_path))
    if record.local_audio_path is not None:
        paths.setdefault("audio", str(record.local_audio_path))
    if record.artwork_path is not None:
        paths.setdefault("artwork", str(record.artwork_path))
    if record.transcript_path is not None:
        paths.setdefault("transcript", str(record.transcript_path))
    if record.waveform_path is not None:
        paths.setdefault("waveform", str(record.waveform_path))
    if paths:
        data["paths"] = paths
    return data


def hydrate_record(vault_root: Path, record: SoundRecord) -> SoundRecord:
    """Load full sidecar detail for one selected record without slowing startup indexing."""
    hydrated = _record_from_data(
        resolve_vault_root(vault_root),
        _data_from_record(record),
        folder_hint=record.folder_path,
        load_sidecars=True,
        sidecar_mode="full",
    )
    return hydrated or record


def build_record(vault_root: Path, data: dict[str, Any]) -> SoundRecord | None:
    """Build one SoundRecord from a single catalog/metadata dict.

    Public single-record path used by the ingest flow's incremental upsert. Reuses
    build_index's per-row enrichment (sidecars, hashtags) so a freshly-packaged
    sound indexes identically to a full rebuild.
    """
    return _record_from_data(resolve_vault_root(vault_root), data)


_NETWORK_WORKERS = 24
_SLOW_READ_SECONDS = 0.002  # per sound; a local disk takes about 0.1 ms


def _index_worker_count() -> int | None:
    """Fixed number of threads from the environment, or None to choose by measured speed."""
    try:
        return max(1, min(64, int(os.environ.get("SOUND_VAULT_INDEX_WORKERS", ""))))
    except ValueError:
        return None


def _map_reads(read: Callable[[Any], Any], items: list[Any]) -> list[Any]:
    """``[read(item) for item in items]``, with threads when the disk is what we wait for.

    On a local disk Python itself is the slow part, and threads only make it slower. On a
    network share each read waits, so as soon as a batch is slow the rest go to threads.
    """
    workers = _index_worker_count()
    results: list[Any] = []
    if workers is None or workers == 1:
        while len(results) < len(items):
            started = time.perf_counter()
            batch = items[len(results) : len(results) + 16]
            results += [read(item) for item in batch]
            if workers is None and time.perf_counter() - started > _SLOW_READ_SECONDS * len(batch):
                break
    rest = items[len(results) :]
    if rest:
        with ThreadPoolExecutor(workers or _NETWORK_WORKERS, thread_name_prefix="sound-vault-build-index") as pool:
            results += pool.map(read, rest)
    return results


def build_index(
    vault_root: Path,
    *,
    load_sidecars: bool = True,
    sidecar_mode: SidecarMode | None = None,
) -> list[SoundRecord]:
    return scan_index(vault_root, load_sidecars=load_sidecars, sidecar_mode=sidecar_mode).records


@dataclass(frozen=True)
class IndexScan:
    """What a scan of the vault found."""

    records: list[SoundRecord]  # new or changed sounds; every sound when nothing was known
    fingerprints: dict[str, str]  # music_id -> fingerprint, for ``records``
    unchanged_ids: set[str]  # sounds whose index row is still right


@dataclass(frozen=True)
class _Source:
    """One place a sound comes from: a catalog row, or a packaged folder without one."""

    folder: Path | None
    row: dict[str, Any] | None = None
    row_text: str = ""


# A file changed this recently is read again next time: network shares can store times
# in whole seconds or two, so a second quick edit might not move the time.
_SETTLE_NS = 3_000_000_000


def scan_index(
    vault_root: Path,
    *,
    load_sidecars: bool = True,
    sidecar_mode: SidecarMode | None = None,
    known: Mapping[str, str] | None = None,
) -> IndexScan:
    """Read the vault. ``known`` maps fingerprints from an earlier scan to music IDs; a
    folder that still has a known fingerprint is listed but its files are not read."""
    vault_root = resolve_vault_root(vault_root)
    mode = _coerce_sidecar_mode(load_sidecars=load_sidecars, sidecar_mode=sidecar_mode)
    known = known or {}
    settled_before_ns = time.time_ns() - _SETTLE_NS
    # Another app version or mode may read the same files differently. Probed durations
    # depend on audio content, which fingerprints ignore.
    salt = f"{__version__}:{mode}"
    use_fingerprints = mode == "summary" and os.getenv("SOUND_VAULT_PROBE_AUDIO_DURATIONS") != "1"
    folders = _sound_folders(vault_root)
    folder_lookup = _sound_folder_lookup(folders)

    def read(source: _Source, *, reuse: bool = True) -> tuple[SoundRecord | None, str, str]:
        """(record, fingerprint, music_id when unchanged)."""
        data, folder = source.row, source.folder
        if data is not None:
            folder = _folder_from_data(vault_root, _catalog_music_id(data), data, None, folder_lookup, validate=False)
        listing = FolderListing(folder) if folder is not None and mode != "none" else None
        fingerprint = ""
        if use_fingerprints:
            row_salt = f"{salt}:{source.row_text}"
            if listing is not None:
                fingerprint = listing.fingerprint(row_salt, settled_before_ns=settled_before_ns)
            else:
                fingerprint = _digest(row_salt)
            if reuse and fingerprint in known:
                return None, fingerprint, known[fingerprint]
        if data is None:
            data = _folder_metadata(folder)
            if _catalog_music_id(data) in catalog_ids:
                return None, "", ""
        record = _record_from_data(
            vault_root,
            data,
            folder_hint=folder if source.row is None else None,
            folder_lookup=folder_lookup,
            load_sidecars=load_sidecars,
            sidecar_mode=mode,
            listing=listing,
            metadata_merged=source.row is None,
        )
        if record is not None and fingerprint and not _is_covered(record, listing):
            fingerprint = ""
        return record, fingerprint, ""

    def read_all(sources: list[_Source]) -> list[tuple[_Source, SoundRecord | None, str, str]]:
        results = _map_reads(read, sources) if mode != "none" else [read(source) for source in sources]
        return [(source, *result) for source, result in zip(sources, results)]

    catalog_ids: set[str] = set()
    found = read_all([_Source(None, row, text) for row, text in _catalog_rows(vault_root)])
    catalog_ids |= {record.music_id if record else same_id for _s, record, _f, same_id in found if record or same_id}
    if mode == "full" or not catalog_ids:
        found += read_all([_Source(folder) for folder in folders])

    # Two sources for one sound: the newest wins, so the unchanged one must be read too.
    counts = Counter(record.music_id if record else same_id for _s, record, _f, same_id in found)
    records: list[SoundRecord] = []
    fingerprints: dict[int, str] = {}
    unchanged_ids: set[str] = set()
    for source, record, fingerprint, same_id in found:
        if same_id and counts[same_id] == 1:
            unchanged_ids.add(same_id)
            continue
        if same_id:
            record, fingerprint, _ = read(source, reuse=False)
        if record is not None:
            records.append(record)
            fingerprints[id(record)] = fingerprint
    kept = _deduplicate_records(records)
    return IndexScan(kept, {record.music_id: fingerprints[id(record)] for record in kept}, unchanged_ids)


def _catalog_rows(vault_root: Path) -> list[tuple[dict[str, Any], str]]:
    catalog_path = vault_root / "catalog" / "sounds.jsonl"
    rows: list[tuple[dict[str, Any], str]] = []
    if not catalog_path.exists():
        return rows
    with catalog_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                rows.append((data, line))
    return rows


def _is_covered(record: SoundRecord, listing: FolderListing | None) -> bool:
    """True when the folder's fingerprint covers every file the record was made from."""
    seen = [record.folder_path, *record.evidence_images]
    seen += [path for video in record.associated_videos for path in (video.video_path, video.screenshot_path)]
    paths = record.raw.get("paths")
    manifest = paths.get("associated_videos_manifest") if isinstance(paths, dict) else None
    if listing is None:
        return not manifest and record.transcript_path is None and not any(seen)
    return (
        all(path is None or listing.covers(path) for path in seen)
        and (record.transcript_path is None or listing.covers(record.transcript_path, content=True))
        and (not manifest or Path(str(manifest)).name == _MANIFEST_NAME)
    )


def _deduplicate_records(records: list[SoundRecord]) -> list[SoundRecord]:
    latest_by_id: dict[str, SoundRecord] = {}
    for record in records:
        previous = latest_by_id.get(record.music_id)
        if previous is None or _record_sort_key(record) >= _record_sort_key(previous):
            latest_by_id[record.music_id] = record
    return list(latest_by_id.values())


def _record_sort_key(record: SoundRecord) -> tuple[str, str, int]:
    return (
        record.packaged_at or "",
        record.added_at or "",
        1 if record.local_audio_path is not None else 0,
    )

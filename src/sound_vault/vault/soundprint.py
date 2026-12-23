"""What sound prints and Shazam's answers mean: the song behind a sound, and copies of a sound."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from statistics import median
import subprocess
from typing import Any

# Seconds two recordings of the same length may differ: encoders pad the start and the end.
SAME_LENGTH = 1.5
SAME_SPEED = 0.01  # a print still matches at up to about 5% faster or slower
ALIKE = 0.7  # likeness of two copies: real ones measured 0.78 to 1.0, one with a voice on top 0.22
SAME_PLACE = 0.6  # seconds a part may move and still be the same cut


def song_from_parts(parts: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The song Shazam heard, from its answers about a few parts of the sound.

    ``match`` is "full" when every part is the song, "part" when some parts are (a mix, or a
    voice on top), "maybe" when only one of several parts is (often a wrong match) and "none".
    None when Shazam did not answer about every part: ask again another time.
    """
    if not parts or any("error" in part for part in parts):
        return None
    heard: dict[tuple[str, str], list[tuple[float, dict[str, Any]]]] = {}
    for part in parts:
        names = set()
        for song in part.get("songs") or []:
            name = (str(song.get("title") or "").casefold(), str(song.get("artist") or "").casefold())
            if name[0] and name not in names:
                names.add(name)
                heard.setdefault(name, []).append((float(part.get("at") or 0), song))
    if not heard:
        return {"match": "none"}
    hits = max(heard.values(), key=len)
    at, song = hits[0]
    found = {
        "match": "full" if len(hits) == len(parts) else "part" if len(hits) > 1 else "maybe",
        "title": song["title"],
        "artist": song.get("artist") or "",
        "isrc": song.get("isrc") or "",
        "apple_music_url": song.get("apple_music_url") or "",
        "starts_at": round(max(0.0, float(song.get("offset") or 0) - at), 1),
        "parts": [len(hits), len(parts)],
    }
    speed = median(float(hit.get("skew") or 0) for _at, hit in hits)
    if abs(speed) > SAME_SPEED:
        found["speed"] = round(speed, 3)
    return found


def song_of(record: Any) -> dict[str, Any]:
    """Shazam's stored answer for a library sound, or {} when it was never asked."""
    raw = getattr(record, "raw", None)
    song = raw.get("shazam") if isinstance(raw, dict) else None
    return song if isinstance(song, dict) else {}


@dataclass(frozen=True)
class Relation:
    """How ``sound`` relates to ``other``."""

    sound: str
    other: str
    # "same" becomes "alike" when a closer look finds something else on top.
    kind: str  # "same" recording, "cut" (all of ``sound`` is in ``other``) or "shares" a part
    share: float  # how much of ``sound`` was found, 0 to 1
    shift: float = 0.0  # seconds from the start of ``other`` to the start of ``sound``


def relation(pair: dict[str, Any]) -> Relation:
    """Read one answer of ``SongID.match``."""
    parts = max(1, int(pair["parts"]))
    # Repeats in the music can match in several places. The most common shift is the real one.
    shifts = [(offset - at, at) for at, offset, skew in pair["hits"] if abs(skew) <= SAME_SPEED]
    steady: set[float] = set()
    shift = 0.0
    for candidate, _at in shifts:
        there = {at for other, at in shifts if abs(other - candidate) <= SAME_PLACE}
        if len(there) > len(steady):
            steady, shift = there, candidate
    length, other_length = float(pair["length"]), float(pair["in_length"])
    share = len(steady) / parts
    # A last part shorter than the others often has too little in it to match.
    whole = len(steady) >= parts - (1 if parts > 2 else 0) and steady
    kind = "shares"
    if whole:
        kind = "same" if abs(length - other_length) <= SAME_LENGTH and abs(shift) <= SAME_LENGTH else "cut"
    return Relation(pair["sound"], pair["in"], kind, round(share, 2), round(shift, 2))


def likeness(audio: Path, other: Path, shift: float) -> float | None:
    """How alike two aligned recordings are, 0 to 1, in their most different two seconds that
    are not an edge. A print also matches when a voice lies over the music; this shows the voice.
    None when one of the files can't be read."""
    import numpy as np

    rate, hop = 16000, 400

    def bands(path: Path) -> "np.ndarray":
        command = ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"]
        samples = np.frombuffer(subprocess.run(command, capture_output=True, timeout=60).stdout, np.float32)
        frames = np.lib.stride_tricks.sliding_window_view(samples, 1024)[::hop] * np.hanning(1024)
        power = np.abs(np.fft.rfft(frames)) ** 2
        edges = np.geomspace(4, 512, 25).astype(int)
        return np.log10(np.stack([power[:, a : b + 1].sum(1) for a, b in zip(edges, edges[1:])], 1) + 1e-6)

    try:
        a, b = bands(audio), bands(other)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    best: list[float] = []
    window = 2 * rate // hop
    for step in range(-6, 7):  # the print's shift is right to about a tenth of a second
        lag = round(shift * rate / hop) + step
        left, right = a[max(0, -lag) :], b[max(0, lag) :]
        length = min(len(left), len(right))
        if length < window:
            continue
        parts = [
            float(np.corrcoef(left[i : i + window].ravel(), right[i : i + window].ravel())[0, 1])
            for i in range(0, length - window + 1, window)
        ]
        inner = parts[1:-1] if len(parts) > 3 else parts
        best = max(best, [min(inner)])
    return round(best[0], 2) if best else None


def same_groups(relations: list[Relation]) -> list[list[str]]:
    """Groups of sounds that are the same recording. Each must be found in the other: a clip with
    a voice over it can match the clean one, but seldom the other way round as well."""
    same = {(r.sound, r.other) for r in relations if r.kind in ("same", "alike")}
    near: dict[str, set[str]] = {}
    for sound, other in same:
        if (other, sound) in same:
            near.setdefault(sound, set()).add(other)
    groups, seen = [], set()
    for sound in sorted(near):
        if sound in seen:
            continue
        group, todo = set(), [sound]
        while todo:
            item = todo.pop()
            if item not in group:
                group.add(item)
                todo.extend(near[item] - group)
        seen |= group
        groups.append(sorted(group))
    return groups

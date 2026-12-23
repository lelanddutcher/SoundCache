"""Read a stored waveform. Separate from analysis, which loads numpy, so that the track list
and the app start do not have to."""
from __future__ import annotations

import json
from pathlib import Path


def load_peaks(path: Path | None) -> list[float] | None:
    """Read the values to draw from a waveform.json: ``levels`` when present, else the
    older ``peaks``. None if missing or unreadable."""
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    peaks = payload.get("levels") if isinstance(payload.get("levels"), list) else payload.get("peaks")
    if not isinstance(peaks, list):
        return None
    try:
        return [float(p) for p in peaks]
    except (TypeError, ValueError):
        return None

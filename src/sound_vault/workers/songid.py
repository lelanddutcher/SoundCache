"""Client for SongID.app, the helper that makes sound prints and names songs.

The helper (native/songid) uses Apple's ShazamKit. Comparing sound prints happens on this Mac.
Naming a song sends the print of a few seconds to Apple, never the audio itself.
"""
from __future__ import annotations

import json
import os
import platform
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

_ANSWER_SECONDS = 180.0  # one sound: a slow network read plus five questions


def helper_path() -> Path | None:
    """The helper's executable: the one in the app, or a development build."""
    override = os.environ.get("SOUND_CACHE_SONGID")
    if override is not None:  # "" turns it off
        return Path(override) if override and Path(override).exists() else None
    if sys.platform != "darwin" or int((platform.mac_ver()[0] or "0").split(".")[0]) < 14:
        return None
    if getattr(sys, "frozen", False):
        app = Path(sys.executable).resolve().parents[1] / "Helpers" / "SongID.app"
    else:
        app = Path(__file__).resolve().parents[3] / "build" / "songid" / "SongID.app"
    helper = app / "Contents" / "MacOS" / "SongID"
    return helper if helper.exists() else None


class SongIDError(RuntimeError):
    """The helper is missing, stopped or did not answer."""


class SongID:
    """Starts the helper on the first request and keeps it for the next ones. Thread-safe."""

    def __init__(self, helper: Path | None = None) -> None:
        self._helper = helper or helper_path()
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._answers: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._seq = 0
        self._closed = False

    @property
    def available(self) -> bool:
        return self._helper is not None

    def read(self, audio: Path, *, print_to: Path | None = None, ask: bool = False, now: bool = False) -> dict[str, Any]:
        """Read ``audio`` once. ``print_to`` gets its sound print; ``ask`` asks Shazam,
        with ``now`` before all other questions."""
        answers = self._send({"cmd": "read", "path": str(audio), "print": str(print_to) if print_to else None, "ask": ask, "now": now})
        return self._next(answers)

    def match(self, prints: list[Path], *, only: list[str] | None = None) -> list[dict[str, Any]]:
        """Pairs of sounds that share audio. ``only``: look for these sounds in all the others."""
        answers = self._send({"cmd": "match", "prints": [str(p) for p in prints], "only": only})
        pairs = []
        while not (answer := self._next(answers)).get("done"):
            pairs.append(answer)
        return pairs

    def close(self) -> None:
        with self._lock:
            self._closed = True
            process = self._process
        if process is not None:
            process.kill()  # it keeps no state: a print is written in one step

    def _send(self, request: dict[str, Any]) -> "queue.Queue[dict[str, Any] | None]":
        with self._lock:
            if self._helper is None or self._closed:
                raise SongIDError("song helper is not available")
            if self._process is None or self._process.poll() is not None:
                self._start()
            self._seq += 1
            answers = self._answers[self._seq] = queue.Queue()
            answers.seq = self._seq  # type: ignore[attr-defined]
            line = json.dumps({k: v for k, v in request.items() if v is not None} | {"seq": self._seq})
            try:
                self._process.stdin.write(line + "\n")
                self._process.stdin.flush()
            except (OSError, ValueError) as exc:
                self._answers.pop(self._seq, None)
                raise SongIDError(str(exc)) from exc
        return answers

    def _next(self, answers: "queue.Queue[dict[str, Any] | None]") -> dict[str, Any]:
        try:
            answer = answers.get(timeout=_ANSWER_SECONDS)
        except queue.Empty:
            answer = None
        if answer is None or "cmd" in answer or answer.get("done") or "sound" not in answer:
            with self._lock:
                self._answers.pop(answers.seq, None)  # type: ignore[attr-defined]
        if answer is None:
            raise SongIDError("song helper did not answer")
        return answer

    def _start(self) -> None:
        process = subprocess.Popen(  # noqa: S603 - our own helper
            [str(self._helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8"
        )
        self._process = process
        threading.Thread(target=self._listen, args=(process,), name="songid-answers", daemon=True).start()

    def _listen(self, process: "subprocess.Popen[str]") -> None:
        for line in process.stdout:
            try:
                answer = json.loads(line)
            except json.JSONDecodeError:
                continue
            with self._lock:
                waiting = self._answers.get(answer.get("seq"))
            if waiting is not None:
                waiting.put(answer)
        process.wait()
        with self._lock:  # it stopped: nobody else will answer what is still open
            if self._process is process:
                self._process = None
                for waiting in self._answers.values():
                    waiting.put(None)

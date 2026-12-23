from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import sys
import threading
from typing import Any, Callable

from sound_vault.vault.metadata_io import atomic_write_json, read_json_lenient, update_json
from sound_vault.workers.result import WorkerRunResult, write_worker_run


@dataclass(frozen=True)
class CloudASRConfig:
    provider: str
    base_url: str
    model: str
    api_key: str
    timeout_seconds: int = 120


Transcriber = Callable[[Path, CloudASRConfig], dict[str, Any]]


def transcribe_cloud_batch(vault_root: Path, *, config: CloudASRConfig, transcriber: Transcriber) -> WorkerRunResult:
    ok = 0
    skipped = 0
    empty = 0
    errors: list[str] = []
    verified: list[str] = []
    events: list[dict[str, Any]] = []
    for metadata_path in sorted((vault_root / "sounds").glob("* - */metadata.json")):
        try:
            metadata = _read_json(metadata_path)
            audio = _path_value(metadata, "audio")
            if audio is None or not audio.exists():
                skipped += 1
                _set_transcription_status(metadata, provider=config.provider, model=config.model, status="skipped", has_text=False)
                _write_json(metadata_path, metadata)
                continue
            result = transcriber(audio, config)
            text = str(result.get("text") or "").strip()
            transcript_dir = metadata_path.parent / "transcripts" / f"cloud_{_safe(config.provider)}"
            transcript_path = transcript_dir / "transcript.json"
            transcript_payload = {
                "engine": f"cloud-{config.provider}",
                "provider": config.provider,
                "base_url": _redact_base_url(config.base_url),
                "model": config.model,
                "text": text,
                "language": result.get("language") or "",
                "duration_seconds": result.get("duration_seconds") or 0,
                "segments": result.get("segments") if isinstance(result.get("segments"), list) else [],
                "created_at": _now(),
                "needs_human_review": True,
            }
            transcript_dir.mkdir(parents=True, exist_ok=True)
            _write_json(transcript_path, transcript_payload)
            paths = metadata.setdefault("paths", {})
            if isinstance(paths, dict):
                # Vault-relative (portable); the indexer rebases on read.
                try:
                    paths["transcript"] = str(transcript_path.relative_to(vault_root))
                    paths["cloud_transcript_dir"] = str(transcript_dir.relative_to(vault_root))
                except ValueError:
                    paths["transcript"] = str(transcript_path)
                    paths["cloud_transcript_dir"] = str(transcript_dir)
            metadata["speech_transcript_v2"] = {
                "provider": config.provider,
                "model": config.model,
                "best_text": text,
                "best_variant": "cloud",
                "needs_human_review": True,
                "updated_at": _now(),
            }
            _set_transcription_status(metadata, provider=config.provider, model=config.model, status="ok" if text else "empty", has_text=bool(text))
            _write_json(metadata_path, metadata)
            verified.extend([str(metadata_path), str(transcript_path)])
            events.append({"event": "cloud_asr.transcribed", "metadata": str(metadata_path), "transcript": str(transcript_path), "has_text": bool(text)})
            if text:
                ok += 1
            else:
                empty += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{metadata_path}: {exc!r}")
    status = "ok" if not errors else ("partial" if ok or empty or skipped else "error")
    result = WorkerRunResult(
        worker="cloud_asr",
        status=status,
        counts={"total": ok + empty + skipped + len(errors), "ok": ok, "empty": empty, "skipped": skipped, "errors": len(errors)},
        verified_outputs=verified,
        errors=errors,
        next_actions=[] if status == "ok" else ["review cloud ASR failures; confirm provider key/endpoint without storing credentials in the vault"],
    )
    write_worker_run(vault_root, result, events=events)
    return result.normalized()


def _set_transcription_status(metadata: dict[str, Any], *, provider: str, model: str, status: str, has_text: bool) -> None:
    transcription = metadata.setdefault("transcription", {})
    if not isinstance(transcription, dict):
        transcription = {}
        metadata["transcription"] = transcription
    transcription["cloud"] = {"status": status, "provider": provider, "model": model, "has_text": has_text, "updated_at": _now()}
    audit = metadata.setdefault("audit", {})
    if isinstance(audit, dict):
        audit["missing_transcript"] = not has_text


def _path_value(metadata: dict[str, Any], key: str) -> Path | None:
    paths = metadata.get("paths")
    if not isinstance(paths, dict):
        return None
    value = paths.get(key)
    return Path(str(value)) if value else None


def _safe(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in value) or "provider"


def _redact_base_url(value: str) -> str:
    return value.split("?", 1)[0]


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _read_json(path: Path) -> dict[str, Any]:
    data = read_json_lenient(path)
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write_json(path, data, sort_keys=True)


# --------------------------------------------------------------------------- #
# Local (faster-whisper) per-sound transcription, wired into ingest/re-enrich.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class LocalASRConfig:
    model: str = "base"
    compute_type: str = "int8"
    model_cache_dir: str | None = None


def faster_whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return False
    return True


def _faster_whisper_device() -> tuple[str, str]:
    """Pick (device, compute_type) for CTranslate2. CUDA when an NVIDIA GPU is
    present (float16), else CPU (int8). CTranslate2 has no Metal/Apple-GPU path, so
    on Apple Silicon use the mlx backend instead — see mlx_whisper_transcriber."""
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:  # noqa: BLE001 - any probe failure -> safe CPU default
        pass
    return "cpu", "int8"


def mlx_whisper_available() -> bool:
    """MLX = Apple's on-device ML framework; runs whisper on the Apple-Silicon GPU.
    Only meaningful on arm64 macOS with the mlx-whisper package installed."""
    import platform

    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    try:
        import mlx_whisper  # noqa: F401
    except Exception:
        return False
    return True


# MLX keeps every freed GPU buffer for reuse, and by default may keep nearly all of the
# Mac's memory. Decoding allocates a differently sized buffer per token, so almost nothing
# is reused: ~25 sounds left 40+ GB parked. The limit bounds one long sound; the clear
# after each sound returns the rest.
_MLX_CACHE_LIMIT = 1 << 30
_mlx_lock = threading.Lock()
_mlx_active = 0


@contextmanager
def _mlx_session():
    """Wrap one MLX transcription so its scratch memory goes back to the system after."""
    global _mlx_active
    import mlx.core as mx

    with _mlx_lock:
        _mlx_active += 1
    try:
        mx.set_cache_limit(_MLX_CACHE_LIMIT)
        yield
    finally:
        with _mlx_lock:
            _mlx_active -= 1
        mx.clear_cache()


def release_asr_memory() -> None:
    """Free speech-model memory once transcription goes idle. The caller drops its own
    transcriber first; mlx-whisper also parks its model in a class attribute, cleared here
    unless another thread is transcribing. A no-op if MLX was never loaded."""
    mx = sys.modules.get("mlx.core")
    if mx is None:
        return
    with _mlx_lock:
        if _mlx_active == 0:
            # mlx_whisper exports a function named transcribe over the submodule, so go via sys.modules.
            holder = getattr(sys.modules.get("mlx_whisper.transcribe"), "ModelHolder", None)
            if holder is not None:
                holder.model = None
                holder.model_path = None
    mx.clear_cache()


def _mlx_model_repo(model: str) -> str:
    """Map a model name to an mlx-community HF repo. A value already containing '/'
    is treated as an explicit repo."""
    name = (model or "base").strip()
    if "/" in name:
        return name
    aliases = {
        "turbo": "mlx-community/whisper-large-v3-turbo",
        "large": "mlx-community/whisper-large-v3-mlx",
        "large-v3": "mlx-community/whisper-large-v3-mlx",
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    }
    return aliases.get(name, f"mlx-community/whisper-{name}-mlx")


def mlx_whisper_transcriber(config: LocalASRConfig | None = None) -> "Callable[[Path], dict[str, Any]] | None":
    """A callable(audio_path) -> {text, language, model, engine} using mlx-whisper on
    the Apple-Silicon GPU. The model downloads from HF on first use. Returns None when
    MLX isn't available (non-arm64-mac or package missing)."""
    if not mlx_whisper_available():
        return None
    cfg = config or LocalASRConfig()
    repo = _mlx_model_repo(cfg.model)

    def _transcribe(audio_path: Path, should_stop: "Callable[[], bool] | None" = None) -> dict[str, Any]:
        # mlx_whisper.transcribe is a single blocking GPU call (no segment generator
        # to break on), so the only safe cancel point is before it starts.
        if should_stop is not None and should_stop():
            return {"text": "", "language": "", "model": cfg.model, "engine": "mlx-whisper"}
        import mlx_whisper

        with _mlx_session():
            result = mlx_whisper.transcribe(str(audio_path), path_or_hf_repo=repo)
        return {
            "text": str(result.get("text") or "").strip(),
            "language": str(result.get("language") or ""),
            "model": cfg.model,
            "engine": "mlx-whisper",
        }

    return _transcribe


def qwen3_asr_available() -> bool:
    """Qwen3-ASR via MLX — Apple's on-device framework runs it on the GPU. Only
    meaningful on arm64 macOS with the qwen3-asr-mlx package installed."""
    import platform

    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    try:
        import qwen3_asr_mlx  # noqa: F401
    except Exception:
        return False
    return True


def _qwen3_model_repo(model: str) -> str:
    """Map a model name/alias to a Qwen3-ASR mlx-community HF repo (defaults to 1.7B).
    A value already containing '/' is treated as an explicit repo."""
    name = (model or "").strip()
    if "/" in name:
        return name
    aliases = {
        "qwen3-asr-0.6b": "mlx-community/Qwen3-ASR-0.6B-bf16",
        "qwen3-asr-1.7b": "mlx-community/Qwen3-ASR-1.7B-bf16",
    }
    return aliases.get(name.lower(), "mlx-community/Qwen3-ASR-1.7B-bf16")


def _asr_repo_for(engine: str, model: str) -> str | None:
    """The HuggingFace repo the given (engine, model) downloads, or None when the engine
    fetches its model some other way (faster-whisper uses CTranslate2's own cache)."""
    e = (engine or "").strip().lower()
    if e in ("qwen3-asr", "qwen3", "qwen"):
        return _qwen3_model_repo(model)
    if e in ("mlx-whisper", "mlx", "auto", ""):
        return _mlx_model_repo(model)
    return None


def asr_model_is_cached(engine: str, model: str) -> bool:
    """True if the model for (engine, model) is already fully in the HF cache (so no
    download is needed). Best-effort: unknown/undownloadable engines return True."""
    repo = _asr_repo_for(engine, model)
    if not repo:
        return True
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(repo, local_files_only=True)  # raises if not fully cached
        return True
    except Exception:  # noqa: BLE001 - not cached / offline / hub error -> treat as not cached
        return False


def _hf_repo_total_bytes(repo: str) -> int:
    try:
        from huggingface_hub import HfApi

        info = HfApi().model_info(repo, files_metadata=True)
        return sum(int(getattr(s, "size", 0) or 0) for s in (info.siblings or []))
    except Exception:  # noqa: BLE001 - size is only for the progress denominator
        return 0


def download_asr_model(
    engine: str,
    model: str,
    *,
    on_progress: "Callable[[int, int], None] | None" = None,
) -> dict[str, Any]:
    """Download the (engine, model) HF weights into the cache, reporting byte progress via
    ``on_progress(done_bytes, total_bytes)``. Idempotent — a cached model returns quickly.
    Returns {status: cached|ok|skipped|error, repo, total}."""
    repo = _asr_repo_for(engine, model)
    if not repo:
        return {"status": "skipped", "reason": "engine has no HF model to prefetch"}
    if asr_model_is_cached(engine, model):
        return {"status": "cached", "repo": repo, "total": 0}
    total = _hf_repo_total_bytes(repo)
    done = {"n": 0}
    try:
        from huggingface_hub import snapshot_download
        from tqdm.auto import tqdm as _base_tqdm

        class _ProgressTqdm(_base_tqdm):  # aggregates bytes across all files in the repo
            def update(self, n=1):
                result = super().update(n)
                done["n"] += int(n or 0)
                if on_progress:
                    try:
                        on_progress(done["n"], total)
                    except Exception:  # noqa: BLE001 - a UI hiccup must not fail the download
                        pass
                return result

        snapshot_download(repo, tqdm_class=_ProgressTqdm)
    except Exception as exc:  # noqa: BLE001 - surface a clean error to the UI
        return {"status": "error", "repo": repo, "reason": str(exc)}
    if on_progress:
        try:
            on_progress(total or done["n"], total or done["n"])
        except Exception:  # noqa: BLE001
            pass
    return {"status": "ok", "repo": repo, "total": total or done["n"]}


def _decode_to_wav16k(audio_path: Path) -> Path:
    """Decode any audio to a 16 kHz mono PCM WAV (Qwen3-ASR's native rate) via ffmpeg.

    qwen3_asr_mlx loads audio through libsndfile, which CANNOT decode AAC/.m4a — our
    entire vault format — and dies with "bad data offset". mlx-whisper avoids this by
    shelling out to ffmpeg internally; we do the same here. A ``.wav`` suffix also hits
    qwen3's own native WAV reader, skipping libsndfile entirely. ffmpeg is bundled and on
    PATH (the bare-``ffmpeg`` call matches package.py's proven decode path)."""
    import os
    import subprocess
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix="qwen3asr_")
    os.close(fd)
    proc = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav", tmp],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise RuntimeError(f"ffmpeg decode failed for {Path(audio_path).name}: {(proc.stderr or '')[-200:]}")
    return Path(tmp)


def qwen3_asr_transcriber(config: LocalASRConfig | None = None) -> "Callable[[Path], dict[str, Any]] | None":
    """A callable(audio_path) -> {text, language, model, engine} using Qwen3-ASR on the
    Apple-Silicon GPU (MLX). Unlike speech-tuned Whisper, Qwen3-ASR is trained to
    transcribe SINGING over background music, so it reads lyrics far better. The model
    (~1.7B) downloads from HF on first use and is cached in-process. Returns None when
    unavailable (non-arm64-mac or package missing)."""
    if not qwen3_asr_available():
        return None
    cfg = config or LocalASRConfig()
    repo = _qwen3_model_repo(cfg.model)
    state: dict[str, Any] = {}

    def _transcribe(audio_path: Path, should_stop: "Callable[[], bool] | None" = None) -> dict[str, Any]:
        empty = {"text": "", "language": "", "model": cfg.model, "engine": "qwen3-asr"}
        if should_stop is not None and should_stop():
            return empty
        model = state.get("model")
        if model is None:
            # First use loads + (on a fresh machine) downloads the ~1.7B model; cached after.
            from qwen3_asr_mlx import Qwen3ASR

            model = Qwen3ASR.from_pretrained(repo)
            state["model"] = model
        if should_stop is not None and should_stop():  # a quit during the (slow) load
            return empty
        # Pre-decode to WAV — qwen3_asr_mlx's libsndfile loader can't read our .m4a audio.
        wav = _decode_to_wav16k(Path(audio_path))
        try:
            with _mlx_session():
                result = model.transcribe(str(wav))
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
        return {
            "text": str(getattr(result, "text", "") or "").strip(),
            "language": str(getattr(result, "language", "") or ""),
            "model": cfg.model,
            "engine": "qwen3-asr",
        }

    return _transcribe


def faster_whisper_transcriber(config: LocalASRConfig | None = None) -> "Callable[[Path], dict[str, Any]] | None":
    """A lazy callable(audio_path) -> {text, language, model, engine} using faster-whisper.

    The model is loaded on the FIRST call and cached, so building a service stays
    cheap and the (slow, possibly downloading) model load only happens when a
    transcription actually runs. Returns None if faster-whisper isn't installed.
    """
    if not faster_whisper_available():
        return None
    cfg = config or LocalASRConfig()
    state: dict[str, Any] = {}

    def _transcribe(audio_path: Path, should_stop: "Callable[[], bool] | None" = None) -> dict[str, Any]:
        model = state.get("model")
        if model is None:
            from faster_whisper import WhisperModel

            device, compute_type = _faster_whisper_device()
            try:
                model = WhisperModel(
                    cfg.model, device=device, compute_type=compute_type,
                    download_root=cfg.model_cache_dir or None,
                )
            except Exception:  # noqa: BLE001 - GPU init can fail (missing cuDNN); fall back to CPU
                model = WhisperModel(
                    cfg.model, device="cpu", compute_type=cfg.compute_type,
                    download_root=cfg.model_cache_dir or None,
                )
            state["model"] = model
        # Honor a quit before the (uninterruptible) VAD preprocessing even starts.
        if should_stop is not None and should_stop():
            return {"text": "", "language": "", "model": cfg.model, "engine": "faster-whisper"}
        # model.transcribe(vad_filter=True) runs synchronous VAD preprocessing and
        # then returns a lazy generator — the per-segment compute happens as we
        # consume it. The initial preprocessing can't be interrupted, but checking
        # should_stop between segments makes the bulk of a long transcription
        # promptly cancellable on quit, so a mid-transcribe quit doesn't leave this
        # worker thread running past app teardown (the QThread-destroyed-while-running
        # crash the download path also guards against).
        segments, info = model.transcribe(str(audio_path), vad_filter=True)
        parts: list[str] = []
        for seg in segments:
            if should_stop is not None and should_stop():
                break
            parts.append(seg.text.strip())
        text = " ".join(part for part in parts if part).strip()
        return {
            "text": text,
            "language": getattr(info, "language", "") or "",
            "model": cfg.model,
            "engine": "faster-whisper",
        }

    return _transcribe


def _has_transcript_text(metadata: dict[str, Any]) -> bool:
    v2 = metadata.get("speech_transcript_v2")
    if isinstance(v2, dict) and str(v2.get("text") or v2.get("best_text") or "").strip():
        return True
    inline = metadata.get("transcript") or metadata.get("speech_transcript")
    if isinstance(inline, dict) and str(inline.get("text") or "").strip():
        return True
    if isinstance(inline, str) and inline.strip():
        return True
    return False


def transcribe_sound_folder(
    folder: Path,
    *,
    audio_path: Path | None,
    transcriber: "Callable[[Path], dict[str, Any]]",
    overwrite: bool = False,
    should_stop: "Callable[[], bool] | None" = None,
) -> dict[str, Any]:
    """Transcribe one packaged sound's audio and write the result into its
    metadata.json (speech_transcript_v2 + paths.transcript) and a sidecar.

    Best-effort + idempotent: skips if a transcript already exists (unless
    overwrite) or there's no audio. ``should_stop`` is forwarded into the engine so
    a quit cancels a long transcription promptly. Returns {status, has_text}.
    """
    folder = Path(folder)
    meta_path = folder / "metadata.json"
    if not meta_path.exists():
        return {"status": "skipped", "reason": "no metadata.json"}
    try:
        metadata = read_json_lenient(meta_path)
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "failed", "reason": f"unreadable metadata: {exc}"}
    if not overwrite and _has_transcript_text(metadata):
        return {"status": "skipped", "reason": "already has transcript"}
    if audio_path is None or not Path(audio_path).exists():
        return {"status": "skipped", "reason": "no audio"}

    # Forward should_stop only when set, so transcribers (cloud, test fakes) that
    # take just the audio path keep their exact prior call shape.
    if should_stop is not None:
        try:
            result = transcriber(Path(audio_path), should_stop=should_stop)
        except TypeError:
            result = transcriber(Path(audio_path))
    else:
        result = transcriber(Path(audio_path))
    text = str(result.get("text") or "").strip()
    language = str(result.get("language") or "")
    model = str(result.get("model") or "")
    engine = str(result.get("engine") or "faster-whisper")

    transcript_dir = folder / "transcripts" / f"local_{_safe(engine)}"
    transcript_dir.mkdir(parents=True, exist_ok=True)
    transcript_path = transcript_dir / "transcript.json"
    _write_json(
        transcript_path,
        {"engine": engine, "model": model, "language": language, "text": text, "created_at": _now()},
    )

    with update_json(meta_path) as metadata:  # the file as it is now, not as it was before listening
        metadata["speech_transcript_v2"] = {"text": text, "language": language, "model": model, "engine": engine}
        paths = metadata.setdefault("paths", {})
        if isinstance(paths, dict):
            # Store vault-relative (like package_sound) so the path survives a vault
            # move/remount; the indexer rebases it back to absolute on read.
            try:
                paths["transcript"] = str(transcript_path.relative_to(folder.parent.parent))
            except ValueError:
                paths["transcript"] = str(transcript_path)
        transcription = metadata.setdefault("transcription", {})
        if isinstance(transcription, dict):
            transcription["local"] = {
                "status": "ok" if text else "empty",
                "engine": engine,
                "model": model,
                "has_text": bool(text),
                "updated_at": _now(),
            }
        audit = metadata.setdefault("audit", {})
        if isinstance(audit, dict):
            audit["missing_transcript"] = not text
    return {"status": "ok" if text else "empty", "has_text": bool(text)}

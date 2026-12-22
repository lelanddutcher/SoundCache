"""Speech-model memory must go back to the system. MLX otherwise hoards every freed GPU
buffer: a day-old app was found holding 47 GB after about 25 transcripts."""
import sys
import time
import types

import pytest

from sound_vault.workers import transcription as tr


@pytest.fixture
def fake_mlx(monkeypatch):
    calls: list = []
    core = types.ModuleType("mlx.core")
    core.set_cache_limit = lambda n: calls.append(("limit", n))
    core.clear_cache = lambda: calls.append("clear")
    pkg = types.ModuleType("mlx")
    pkg.core = core
    monkeypatch.setitem(sys.modules, "mlx", pkg)
    monkeypatch.setitem(sys.modules, "mlx.core", core)
    whisper = types.ModuleType("mlx_whisper")
    whisper.transcribe = lambda path, path_or_hf_repo: calls.append("transcribe") or {"text": " hi "}
    sub = types.ModuleType("mlx_whisper.transcribe")
    sub.ModelHolder = type("ModelHolder", (), {"model": object(), "model_path": "repo"})
    monkeypatch.setitem(sys.modules, "mlx_whisper", whisper)
    monkeypatch.setitem(sys.modules, "mlx_whisper.transcribe", sub)
    monkeypatch.setattr(tr, "mlx_whisper_available", lambda: True)
    monkeypatch.setattr(tr, "qwen3_asr_available", lambda: True)
    return types.SimpleNamespace(calls=calls, whisper=whisper, holder=sub.ModelHolder)


def test_whisper_caps_the_cache_and_clears_it_after_each_sound(fake_mlx, tmp_path):
    assert tr.mlx_whisper_transcriber()(tmp_path / "a.m4a")["text"] == "hi"
    assert fake_mlx.calls == [("limit", tr._MLX_CACHE_LIMIT), "transcribe", "clear"]


def test_qwen_clears_the_cache_after_each_sound_even_on_failure(fake_mlx, monkeypatch, tmp_path):
    class Model:
        def transcribe(self, path):
            fake_mlx.calls.append("transcribe")
            raise RuntimeError("bad audio")

    qwen = types.ModuleType("qwen3_asr_mlx")
    qwen.Qwen3ASR = types.SimpleNamespace(from_pretrained=lambda repo: Model())
    monkeypatch.setitem(sys.modules, "qwen3_asr_mlx", qwen)
    wav = tmp_path / "a.wav"
    wav.touch()
    monkeypatch.setattr(tr, "_decode_to_wav16k", lambda path: wav)
    with pytest.raises(RuntimeError):
        tr.qwen3_asr_transcriber()(tmp_path / "a.m4a")
    assert fake_mlx.calls == [("limit", tr._MLX_CACHE_LIMIT), "transcribe", "clear"]
    assert tr._mlx_active == 0


def test_release_unloads_whisper_only_when_nothing_is_transcribing(fake_mlx):
    with tr._mlx_session():
        tr.release_asr_memory()
        assert fake_mlx.holder.model is not None
    tr.release_asr_memory()
    assert fake_mlx.holder.model is None
    assert fake_mlx.calls[-1] == "clear"


def test_queue_worker_unloads_the_model_when_idle_and_reloads_on_demand(monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    import sound_vault.ingest.factory as factory
    from sound_vault.ui.desktop import _TranscriptionQueueWorker

    app = QApplication.instance() or QApplication([])
    built, released, done = [], [], []
    monkeypatch.setattr(factory, "build_transcriber", lambda *a, **k: built.append(1) or (lambda *aa, **kk: {}))
    monkeypatch.setattr(tr, "release_asr_memory", lambda: released.append(1))
    monkeypatch.setattr(_TranscriptionQueueWorker, "IDLE_RELEASE_SECONDS", 0.0)

    class VM:
        def transcribe_one(self, music_id, *a, **k):
            done.append(music_id)
            return True

    def until(cond):
        deadline = time.monotonic() + 5
        while not cond() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert cond()

    worker = _TranscriptionQueueWorker(VM())
    worker.start()
    try:
        worker.enqueue("a", "/f", "/a")
        until(lambda: released)
        time.sleep(0.6)
        assert len(released) == 1  # once per idle spell, not every tick
        worker.enqueue("b", "/f", "/b")
        until(lambda: len(released) == 2)
        assert done == ["a", "b"] and len(built) == 2
    finally:
        worker.requestInterruption()
        assert worker.wait(3000)


def test_relay_polls_do_not_pile_up_dead_threads(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    from sound_vault.ui.desktop import SoundVaultWindow, _PollWorker

    monkeypatch.setenv("SOUND_VAULT_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("SOUND_VAULT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOUND_VAULT_DISABLE_AUTO_INDEX", "1")
    vault = tmp_path / "vault"
    (vault / "catalog").mkdir(parents=True)
    app = QApplication.instance() or QApplication([])
    window = SoundVaultWindow(vault_root=vault)
    window._relay_poll_timer.stop()
    for name in ("relay_base_url", "relay_pair_code", "relay_device_id", "relay_device_secret"):
        monkeypatch.setattr(window.settings, name, lambda: "x")
    monkeypatch.setattr(window.vm, "poll_relay_inbox", lambda **k: [])
    try:
        for _ in range(5):
            window._auto_poll_relay()
            worker = window._poll_worker
            assert worker is not None
            assert worker.wait(3000)
            deadline = time.monotonic() + 3
            while window._poll_in_flight and time.monotonic() < deadline:
                app.processEvents()
            app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert window.findChildren(_PollWorker) == []
    finally:
        window.close()


def test_media_tools_are_on_path_before_the_window_starts_workers():
    import inspect

    from sound_vault.ui import desktop

    src = inspect.getsource(desktop.run_desktop)
    assert src.index("ensure_media_tools_on_path()") < src.index("SoundVaultWindow(")

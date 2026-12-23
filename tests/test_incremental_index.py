"""An incremental index update must give exactly the index a full rebuild gives."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

from sound_vault.ui import view_model
from sound_vault.ui.view_model import LibraryViewModel
from sound_vault.vault import indexer

OLD = time.time() - 3600


def _age(root: Path) -> None:
    """Backdate every file, so that none counts as "changed a moment ago"."""
    for path in root.rglob("*"):
        if path.is_file() and path.stat().st_mtime > OLD + 60:
            os.utime(path, (OLD, OLD))


def _sound(vault: Path, music_id: str, *, name: str | None = None, **extra) -> Path:
    folder = vault / "sounds" / (name or f"{music_id} - song {music_id}")
    folder.mkdir(parents=True)
    (folder / f"{music_id}.m4a").write_bytes(b"x")
    data = {"tiktok_music_id": music_id, "tiktok_visible_title": f"song {music_id}", "hashtags": ["fyp"],
            "saved_at": f"2026-01-{int(music_id) % 28 + 1:02d}", **extra}
    (folder / "metadata.json").write_text(json.dumps(data))
    return folder


def _edit(folder: Path, **changes) -> None:
    path = folder / "metadata.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def _vm(vault: Path, name: str) -> LibraryViewModel:
    return LibraryViewModel(
        vault_root=vault, index_path=vault.parent / f"{name}.sqlite3", inbox_path=vault.parent / f"{name}.jsonl",
        load_sidecars=False, sidecar_mode="summary",
    )


def _contents(vm: LibraryViewModel) -> tuple:
    with sqlite3.connect(vm.index_path) as db:
        db.row_factory = sqlite3.Row
        rows = {row["music_id"]: {k: row[k] for k in row.keys() if k != "fingerprint"} for row in db.execute("SELECT * FROM sounds")}
        search = sorted(tuple(row) for row in db.execute("SELECT music_id, search_text FROM sounds_search"))
    return rows, search, dict(vm._records_by_id)


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    for number in range(1, 13):
        _sound(root, str(number))
    with_videos = root / "sounds" / "3 - song 3"
    (with_videos / "videos").mkdir()
    (with_videos / "videos" / "a-music-page.jpg").write_bytes(b"x")
    (with_videos / "associated_videos_manifest.json").write_text(json.dumps({"music_page_title": "Song Three", "records": []}))
    nested = root / "sounds" / "4 - song 4" / "transcripts" / "local"
    nested.mkdir(parents=True)
    (nested / "transcript.json").write_text(json.dumps({"text": "hello there"}))
    _edit(root / "sounds" / "4 - song 4", paths={"transcript": "sounds/4 - song 4/transcripts/local/transcript.json"})
    _age(root)
    return root


def _reads(monkeypatch) -> list[str]:
    seen: list[str] = []
    real = indexer._folder_metadata
    monkeypatch.setattr(indexer, "_folder_metadata", lambda folder: seen.append(folder.name if folder else "") or real(folder))
    return seen


def _add_catalog(vault: Path) -> None:
    rows = [{"music_id": str(number), "title": f"catalog {number}"} for number in range(1, 13)]
    rows += [{"music_id": "50", "title": "no folder"}, {"music_id": "2", "title": "second row for 2", "added_at": "2027"}]
    (vault / "catalog").mkdir()
    (vault / "catalog" / "sounds.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))


@pytest.mark.parametrize("catalog", [False, True])
def test_update_matches_full_rebuild_after_every_kind_of_change(vault, monkeypatch, catalog):
    if catalog:
        _add_catalog(vault)
    vm = _vm(vault, "incremental")
    vm.rebuild_index()
    sounds = vault / "sounds"

    _edit(sounds / "1 - song 1", tiktok_visible_title="renamed", tags=["new"])  # edited
    shutil.rmtree(sounds / "2 - song 2")  # deleted
    (sounds / "3 - song 3" / "videos" / "b.jpg").write_bytes(b"x")  # new evidence, in a subfolder
    (sounds / "4 - song 4" / "transcripts" / "local" / "transcript.json").write_text(json.dumps({"text": "HELLO there!"}))
    (sounds / "5 - song 5" / "5.m4a").unlink()  # audio gone, metadata untouched
    (sounds / "6 - song 6" / "cover.png").write_bytes(b"x")
    (sounds / "7 - song 7").rename(sounds / "7 - moved")
    _sound(vault, "8", name="8 - a newer copy", packaged_at="2027-01-01")  # second folder for one sound
    _sound(vault, "20")  # added
    if catalog:
        path = vault / "catalog" / "sounds.jsonl"
        path.write_text(path.read_text().replace("catalog 9", "catalog nine") + json.dumps({"music_id": "20"}) + "\n")

    reads = _reads(monkeypatch)
    count = vm.update_index()
    assert not {"10 - song 10", "11 - song 11", "12 - song 12"} & set(reads)  # unchanged: not read

    full = _vm(vault, "full")
    assert full.rebuild_index() == count
    assert _contents(vm) == _contents(full)
    for query in ("", "song", "renamed", "fyp", "hello"):
        assert sorted(r.music_id for r in vm.search(query)) == sorted(r.music_id for r in full.search(query))
    # And a fresh start, which has only the index file, sees the same records.
    fresh = _vm(vault, "incremental")
    assert fresh.update_index() == count
    assert _contents(fresh) == _contents(full)


def test_unchanged_vault_reads_no_metadata(vault, monkeypatch):
    vm = _vm(vault, "a")
    vm.rebuild_index()
    before = _contents(vm)
    reads = _reads(monkeypatch)
    assert vm.update_index() == 12
    assert reads == []
    assert _contents(vm) == before


def test_file_written_a_moment_ago_is_read_again(vault, monkeypatch):
    """Coarse times on a network share: a second edit can keep the same time and size."""
    folder = vault / "sounds" / "1 - song 1"
    _edit(folder, tiktok_visible_title="first")
    stamp = (folder / "metadata.json").stat()
    vm = _vm(vault, "a")
    vm.rebuild_index()
    _edit(folder, tiktok_visible_title="later")
    os.utime(folder / "metadata.json", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    vm.update_index()
    assert vm.db.get("1").title == "later"


def test_row_changed_by_the_app_is_read_again(vault, monkeypatch):
    vm = _vm(vault, "a")
    vm.rebuild_index()
    vm.set_user_notes("1", "my note")
    _age(vault)
    reads = _reads(monkeypatch)
    vm.update_index()
    assert reads == ["1 - song 1"]
    assert vm.db.get("1").user_notes == "my note"
    assert vm.db.get("1").hashtags == ("fyp",)


@pytest.mark.parametrize("full", [False, True])
def test_changes_made_while_a_scan_runs_are_kept(vault, monkeypatch, full):
    vm = _vm(vault, "a")
    vm.rebuild_index()
    vm.db.update_user_notes("5", "old note")
    _edit(vault / "sounds" / "5 - song 5", user_notes="old note")
    _edit(vault / "sounds" / "6 - song 6", tiktok_visible_title="new title")
    real = view_model.scan_index

    def scan_then_edit(*args, **kwargs):
        result = real(*args, **kwargs)
        assert vm.set_user_notes("5", "my new note")
        vm._reindex_one(_sound(vault, "30"))
        shutil.rmtree(vault / "sounds" / "7 - song 7")
        vm.db.delete_many(["7"])
        vm._records_by_id.pop("7", None)
        return result

    monkeypatch.setattr(view_model, "scan_index", scan_then_edit)
    vm.rebuild_index() if full else vm.update_index()
    for records in (vm._records_by_id, {r.music_id: r for r in vm.search("")}):
        assert records["5"].user_notes == "my new note"
        assert records["6"].title == "new title"
        assert "30" in records
        assert "7" not in records
    monkeypatch.setattr(view_model, "scan_index", real)
    vm.update_index()
    fresh = _vm(vault, "b")
    fresh.rebuild_index()
    assert _contents(vm) == _contents(fresh)


def test_sound_that_uses_a_file_outside_its_folder_is_always_read(vault, tmp_path, monkeypatch):
    transcript = tmp_path / "elsewhere.json"
    transcript.write_text(json.dumps({"text": "one"}))
    _edit(vault / "sounds" / "1 - song 1", paths={"transcript": str(transcript)})
    _age(tmp_path)
    vm = _vm(vault, "a")
    vm.rebuild_index()
    transcript.write_text(json.dumps({"text": "two"}))
    vm.update_index()
    assert vm.db.get("1").transcript_text == "two"


@pytest.mark.parametrize("where", ["transcript.json", "transcripts/local_x/transcript.json", "transcripts/cloud/best.json"])
def test_edited_transcript_is_read_again_wherever_it_is(vault, monkeypatch, where):
    folder = vault / "sounds" / "1 - song 1"
    transcript = folder / where
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(json.dumps({"text": "one"}))
    _edit(folder, paths={"transcript": where})
    _age(vault)
    vm = _vm(vault, "a")
    vm.rebuild_index()
    assert vm.db.get("1").transcript_text == "one"
    transcript.write_text(json.dumps({"text": "two!"}))
    vm.update_index()
    assert vm.db.get("1").transcript_text == "two!"


def test_index_from_an_older_version_is_rebuilt_in_full(vault):
    vm = _vm(vault, "a")
    vm.rebuild_index()
    with sqlite3.connect(vm.index_path) as db:
        db.execute("ALTER TABLE sounds DROP COLUMN fingerprint")
        db.execute("ALTER TABLE sounds DROP COLUMN hashtags")
    old = _vm(vault, "a")
    assert old.update_index() == 12
    full = _vm(vault, "full")
    full.rebuild_index()
    assert _contents(old) == _contents(full)


def test_slow_reads_go_to_threads_and_keep_their_order(monkeypatch):
    monkeypatch.delenv("SOUND_VAULT_INDEX_WORKERS", raising=False)
    started = time.perf_counter()
    items = list(range(200))
    assert indexer._map_reads(lambda n: time.sleep(0.01) or n, items) == items
    assert time.perf_counter() - started < 1.5  # one at a time takes 2 s


def test_unordered_search_returns_the_same_sounds(vault):
    vm = _vm(vault, "a")
    vm.rebuild_index()
    for query, filters in (("", {}), ("song", {}), ("song", {"media_filter": "has_audio"}), ("zzz", {})):
        ordered = vm.db.search_ids(query, **filters)
        assert sorted(vm.db.search_ids(query, ordered=False, **filters)) == sorted(ordered)


def test_launch_shows_the_last_index_before_the_scan_ends(vault, tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("SOUND_VAULT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("SOUND_VAULT_DATA_DIR", str(tmp_path / "data"))
    for name in ("RELAY_POLL", "TIKTOK_PROMPT", "TRANSCRIBE", "ONBOARDING", "UPDATE_CHECK", "ANALYSIS"):
        monkeypatch.setenv(f"SOUND_VAULT_DISABLE_{name}", "1")
    monkeypatch.delenv("SOUND_VAULT_DISABLE_AUTO_INDEX", raising=False)
    from PySide6.QtWidgets import QApplication

    from sound_vault.settings import index_path_for_vault
    from sound_vault.ui.desktop import SoundVaultWindow

    app = QApplication.instance() or QApplication([])
    vm = LibraryViewModel(
        vault_root=vault, index_path=index_path_for_vault(vault), load_sidecars=False, sidecar_mode="summary"
    )
    vm.rebuild_index()
    _sound(vault, "20")
    window = SoundVaultWindow(vault_root=vault)
    try:
        assert window.table.rowCount() == 12  # no event loop has run yet
        deadline = time.time() + 10
        while window._index_future is not None and time.time() < deadline:
            app.processEvents()
        assert window.table.rowCount() == 13
    finally:
        window.close()

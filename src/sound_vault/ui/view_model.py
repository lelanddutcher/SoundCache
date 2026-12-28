from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
import re
import shutil
import sqlite3
from threading import Lock
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable

from sound_vault.diagnostics import exception_fields, write_event
from sound_vault.db.index_db import IndexDatabase
from sound_vault.importers.tiktok_archive import (
    FavoriteSoundImportResult,
    write_normalized_favorite_sounds_import,
)
from sound_vault.ingest.shortcut_inbox import ShortcutInboxItem, ShortcutInboxStore
from sound_vault.relay.client import RelayClient, RelayInboxItem, _default_get_json
from sound_vault.settings import inbox_path_for_vault

if TYPE_CHECKING:
    from sound_vault.ingest.service import ReconcileReport
from sound_vault.vault.metadata_io import atomic_write_json, read_json_lenient, update_json
from sound_vault.vault.indexer import (
    CatalogStats,
    SoundRecord,
    build_record,
    hydrate_record,
    inspect_catalog_stats,
    resolve_vault_root,
    scan_index,
    transcript_state,
)
from sound_vault.workers.songid import SongID
from sound_vault.vault.soundprint import ALIKE, Relation, likeness, relation, same_groups, song_from_parts, song_of
from sound_vault.vault.library_collections import LibraryBin, LibraryCollectionsStore
from sound_vault.vault.package_writer import (
    PackageImportResult,
    latest_import_artifact_rows,
    package_imported_sounds,
    package_summary_rows,
)
from sound_vault.workers.oembed import OEmbedEnrichmentResult, enrich_favorite_sounds_oembed
from sound_vault.workers.dedupe_review import (
    DuplicateDecisionStore,
    DuplicateReviewGroup,
    append_manual_duplicate_group,
    load_duplicate_review_groups,
)


class LibraryViewModel:
    def __init__(
        self,
        *,
        vault_root: Path,
        index_path: Path,
        inbox_path: Path | None = None,
        load_sidecars: bool = True,
        sidecar_mode: str | None = None,
    ) -> None:
        self.vault_root = resolve_vault_root(vault_root)
        self.index_path = index_path
        self.load_sidecars = load_sidecars
        self.sidecar_mode = sidecar_mode
        # The inbox queue lives in LOCAL app-data, NOT under the (network-mounted)
        # vault. The relay poll is destructive (it deletes items as it returns
        # them), so if the local write failed because the vault was offline, the
        # pulled items would be lost forever. Keeping the queue local makes
        # polling/queuing reliable regardless of the vault mount; ingestion (which
        # does need the vault) happens separately when the drive is available.
        if inbox_path is not None:
            self.inbox_path = inbox_path
        else:
            self.inbox_path = inbox_path_for_vault(self.vault_root)
            self._migrate_legacy_vault_inbox()
        self.db = IndexDatabase(index_path)
        self.inbox = ShortcutInboxStore(self.inbox_path)
        self.collections = LibraryCollectionsStore(self.vault_root)
        self.duplicate_report_path = self.vault_root / "reports" / "duplicate-candidates.json"
        self.duplicate_decisions = DuplicateDecisionStore(self.vault_root / "reports" / "duplicate-decisions.jsonl")
        self._records_by_id: dict[str, SoundRecord] = {}
        self._catalog_stats = CatalogStats(0, 0, 0, 0, 0)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sound-vault-index")
        self._lock = Lock()
        self.prints_dir = index_path.parent / "prints" / index_path.stem
        self.songid = SongID()
        self._relations: list[Relation] | None = None

    def _migrate_legacy_vault_inbox(self) -> None:
        """One-time, best-effort: copy a pre-existing on-vault inbox to the new
        local location so a queue in flight isn't orphaned. Skipped silently if
        the vault is offline/unreadable (then we just start with a fresh local
        inbox — no data is lost since undelivered relay items are re-pollable)."""
        legacy = self.vault_root / "inbox" / "urls" / "shortcut-inbox.jsonl"
        try:
            if self.inbox_path.exists() or not legacy.exists():
                return
            self.inbox_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(legacy, self.inbox_path)
        except OSError:
            pass

    def close(self) -> None:
        """Shut down the index executor — call before discarding this view model
        (e.g. switching vaults) so its worker thread doesn't leak."""
        try:
            self.songid.close()
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:  # noqa: BLE001 - teardown best-effort
            pass

    def rebuild_index(self) -> int:
        """Read every sound folder again and replace the index."""
        return self._index_vault(known={})

    def update_index(self) -> int:
        """Bring the index up to date, reading only folders that changed since the last
        scan. Gives the same index as :meth:`rebuild_index`."""
        try:
            known = self.db.fingerprints()
        except sqlite3.Error as exc:  # an unreadable index: replace it
            write_event("index.fingerprints_unreadable", **exception_fields(exc))
            known = {}
        return self._index_vault(known=known)

    def _index_vault(self, *, known: dict[str, str]) -> int:
        """``known``: music_id -> folder fingerprint for every row now in the index."""
        incremental = any(known.values())
        write_event(
            "index.rebuild_start",
            vault_root=str(self.vault_root),
            index_path=str(self.index_path),
            load_sidecars=self.load_sidecars,
            sidecar_mode=self.sidecar_mode or "",
            incremental=incremental,
        )
        try:
            with self.db.write_lock:
                self.db.written_ids.clear()
            catalog_stats = inspect_catalog_stats(self.vault_root)
            write_event(
                "index.catalog_inspected",
                vault_root=str(self.vault_root),
                catalog_rows=catalog_stats.catalog_rows,
                unique_catalog_ids=catalog_stats.unique_catalog_ids,
                duplicate_catalog_rows=catalog_stats.duplicate_catalog_rows,
                malformed_rows=catalog_stats.malformed_rows,
                packaged_sound_folders=catalog_stats.packaged_sound_folders,
            )
            scan = scan_index(
                self.vault_root,
                load_sidecars=self.load_sidecars,
                sidecar_mode=self.sidecar_mode,
                known={fingerprint: music_id for music_id, fingerprint in known.items() if fingerprint},
            )
            total = len(scan.records) + len(scan.unchanged_ids)
            write_event(
                "index.records_built", vault_root=str(self.vault_root), records=total, unchanged=len(scan.unchanged_ids)
            )
            for record in scan.records:
                record.has_playable_pointer  # noqa: B018 - remembered, so the list need not work it out
            unloaded = scan.unchanged_ids - self._records_by_id.keys()
            unchanged = {record.music_id: record for record in self.db.get_many(list(unloaded))}
            with self.db.write_lock, self._lock:
                self._catalog_stats = catalog_stats
                # The library stays in use during the scan. What the app saved, added or
                # removed since the scan began is newer than what the scan read.
                written = set(self.db.written_ids)
                changed = {r.music_id: r for r in scan.records if r.music_id not in written}
                newer = {r.music_id: r for r in self.db.get_many(list(written))}
                if incremental:
                    gone = known.keys() - scan.unchanged_ids - changed.keys() - written
                    self.db.delete_many(list(gone))
                    self.db.upsert_many(list(changed.values()), scan.fingerprints)
                    kept = {**unchanged, **self._records_by_id}
                    drop = gone | written
                    self._records_by_id = {**{k: v for k, v in kept.items() if k not in drop}, **changed, **newer}
                else:
                    self._records_by_id = {**changed, **newer}
                    fingerprints = {k: v for k, v in scan.fingerprints.items() if k not in written}
                    self.db.rebuild(list(self._records_by_id.values()), fingerprints)
            write_event("index.db_rebuilt", index_path=str(self.index_path), records=total)
            return total
        except Exception as exc:
            write_event("index.rebuild_exception", **exception_fields(exc))
            raise

    def rebuild_index_async(self, *, full: bool = True) -> Future[int]:
        return self._executor.submit(self.rebuild_index if full else self.update_index)

    @staticmethod
    def play_target_for(record: SoundRecord) -> Path | str | None:
        if record.local_audio_path and record.local_audio_path.exists():
            return record.local_audio_path
        paths = record.raw.get("paths") if isinstance(record.raw, dict) else None
        if isinstance(paths, dict):
            for key in ("audio", "preview", "preview_audio", "m4a", "file"):
                value = paths.get(key)
                if value:
                    path = Path(str(value))
                    if path.exists():
                        return path
        for key in ("preview_url", "audio_url", "media_url"):
            value = record.raw.get(key) if isinstance(record.raw, dict) else None
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        return None

    def search(
        self,
        query: str,
        *,
        duration_filter: str = "all",
        media_filter: str = "all",
        status_filter: str = "all",
        usage_filter: str = "all",
        ordered: bool = True,
    ) -> list[SoundRecord]:
        """Matching sounds, newest first; in no set order with ``ordered=False`` (faster)."""
        # IDs only, then records from the in-memory cache: decoding every row on each
        # keystroke was ~2 s for a 20k-sound library. Only cache misses hit the DB.
        ids = self.db.search_ids(
            query,
            ordered=ordered,
            duration_filter=duration_filter,
            media_filter=media_filter,
            status_filter=status_filter,
            usage_filter=usage_filter,
        )
        with self._lock:
            cached = [self._records_by_id.get(music_id) for music_id in ids]
        if all(cached):
            return cached
        with self._lock:
            missing = [music_id for music_id in ids if music_id not in self._records_by_id]
        fetched = {record.music_id: record for record in self.db.get_many(missing)} if missing else {}
        hydrated: list[SoundRecord] = []
        # Under the lock so this read-modify-write can't tear against the indexer's
        # atomic dict rebind or the import worker's record refreshes.
        with self._lock:
            for music_id in ids:
                record = self._records_by_id.get(music_id)
                if record is None:
                    record = fetched.get(music_id)
                    if record is None:
                        continue
                    self._records_by_id[music_id] = record
                hydrated.append(record)
        return hydrated

    def is_favorite(self, music_id: str) -> bool:
        return self.collections.is_favorite(music_id)

    def toggle_favorite(self, music_id: str) -> bool:
        return self.collections.toggle_favorite(music_id)

    def favorite_music_ids(self) -> tuple[str, ...]:
        return self.collections.favorites()

    def library_bins(self) -> tuple[LibraryBin, ...]:
        return self.collections.bins()

    def create_library_bin(self, name: str) -> LibraryBin:
        return self.collections.create_bin(name)

    def add_to_library_bin(self, bin_id: str, music_id: str) -> bool:
        return self.collections.add_to_bin(bin_id, music_id)

    def library_bin_music_ids(self, bin_id: str) -> tuple[str, ...]:
        return self.collections.bin_music_ids(bin_id)

    def preview_for(self, music_id: str) -> SoundRecord:
        with self._lock:
            record = self._records_by_id.get(music_id)
        if record is None:
            record = self.db.get(music_id)
            if record is None:
                raise KeyError(music_id)
            with self._lock:
                self._records_by_id[record.music_id] = record
        if not record.raw or record.associated_video_count > len(record.associated_videos):
            record = hydrate_record(self.vault_root, record)
            with self._lock:
                self._records_by_id[record.music_id] = record
        return record

    def stats_text(self) -> str:
        stats = self.db.stats()
        return f"{stats.total_sounds:,} sounds • {stats.approved_sounds:,} approved"

    def catalog_stats(self) -> CatalogStats:
        return self._catalog_stats

    def catalog_stats_text(self) -> str:
        catalog = self._catalog_stats
        return (
            f"Catalog: {catalog.catalog_rows:,} rows / {catalog.unique_catalog_ids:,} unique IDs\n"
            f"{catalog.duplicate_catalog_rows:,} duplicate rows • "
            f"{catalog.packaged_sound_folders:,} packaged folders"
        )

    def import_favorite_sounds_export(
        self,
        input_path: Path,
        *,
        date_label: str | None = None,
    ) -> FavoriteSoundImportResult:
        result = write_normalized_favorite_sounds_import(
            input_path,
            self.vault_root / "catalog" / "imports",
            date_label=date_label,
            vault_root=self.vault_root,
        )
        write_event(
            "import.favorite_sounds_normalized",
            source_file=str(input_path),
            records=result.summary.record_count,
            unique_music_ids=result.summary.unique_music_ids,
            blank_ids=result.summary.blank_ids,
            duplicate_music_ids=result.summary.duplicate_music_ids,
            malformed_rows=result.summary.malformed_rows,
            already_in_vault=result.summary.already_in_vault,
            new_to_vault=result.summary.new_to_vault,
            ambiguous_matches=result.summary.ambiguous_matches,
            json_path=str(result.json_path),
            csv_path=str(result.csv_path),
            summary_path=str(result.summary_path),
        )
        return result

    def enrich_favorite_sounds_oembed_async(
        self,
        input_path: Path,
        *,
        date_label: str | None = None,
        delay_seconds: float = 0.6,
    ) -> Future[OEmbedEnrichmentResult]:
        return self._executor.submit(
            enrich_favorite_sounds_oembed,
            input_path,
            self.vault_root / "catalog" / "imports",
            date_label=date_label,
            delay_seconds=delay_seconds,
        )

    def package_imported_sounds_async(self, input_path: Path) -> Future[PackageImportResult]:
        return self._executor.submit(package_imported_sounds, input_path, self.vault_root)

    def sounds_needing_enrichment(self, *, limit: int = 500):
        """Indexed sounds with a link but missing artist, artwork, or popularity. Sites other than
        TikTok rarely say how many videos use a sound, so there the post's details count instead."""
        from sound_vault.ingest.resolve import classify_platform

        out = []
        for r in self.db.search("", limit=10000):
            if not (getattr(r, "canonical_url", "") or "").strip():
                continue
            if r.folder_path is None:
                continue
            has_audio = getattr(r, "local_audio_path", None) is not None
            thin = (
                (r.artist or "").strip() in ("", "Unknown")
                or r.artwork_path is None
                or (
                    r.usage_count is None
                    if classify_platform(r.canonical_url) in ("tiktok", "unknown")
                    else not r.raw.get("post")
                )
                or ((getattr(r, "transcript_text", "") or "").strip() == "" and has_audio)
            )
            if thin:
                out.append(r)
                if len(out) >= limit:
                    break
        return out

    def reenrich_incomplete_async(self, *, music_ids=None, limit: int = 50) -> Future:
        """Re-run metadata enrichment (page scrape + oEmbed) on incomplete sounds, off-thread."""
        return self._executor.submit(self._reenrich_incomplete, music_ids, limit)

    def prepare_asr_model_async(self, *, engine: str, model: str) -> Future:
        """Download the ASR model for (engine, model) if not already cached, off the UI
        thread. While it runs, poll ``self.asr_download_progress`` -> {done, total, active}
        for the status bar. The future yields {status, repo, total}."""
        self.asr_download_progress = {"done": 0, "total": 0, "active": True}

        def _run() -> dict:
            from sound_vault.workers.transcription import download_asr_model

            def _cb(done: int, total: int) -> None:
                self.asr_download_progress = {"done": int(done), "total": int(total), "active": True}

            try:
                result = download_asr_model(engine, model, on_progress=_cb)
            except Exception as exc:  # noqa: BLE001
                result = {"status": "error", "reason": str(exc)}
            last = self.asr_download_progress.get("total", 0)
            self.asr_download_progress = {"done": last, "total": last, "active": False}
            return result

        return self._executor.submit(_run)

    def retranscribe_async(self, *, music_ids=None) -> Future:
        """Force re-transcription (overwrites the existing transcript) with the currently
        configured ASR engine, off the UI thread. ``music_ids=None`` re-runs the WHOLE
        library — the caller MUST have confirmed that, since it re-runs ASR on every sound.
        Returns {scanned, ok, empty, failed}."""
        ids = list(music_ids) if music_ids else None

        def _run() -> dict:
            from sound_vault.workers.transcription import release_asr_memory

            try:
                return self._retranscribe(ids)
            finally:
                release_asr_memory()

        return self._executor.submit(_run)

    def _retranscribe(self, music_ids) -> dict:
        from pathlib import Path as _Path

        from sound_vault.ingest.factory import build_transcriber
        from sound_vault.ingest.service import IngestService
        from sound_vault.workers.transcription import transcribe_sound_folder

        summary: dict[str, Any] = {"scanned": 0, "ok": 0, "empty": 0, "failed": 0}
        try:
            transcriber = build_transcriber()  # reads AppSettings -> the saved local_engine/model
        except Exception:  # noqa: BLE001
            transcriber = None
        if transcriber is None:
            summary["reason"] = "no local ASR backend available"
            return summary
        records = self.db.search("", limit=100000)
        if music_ids:
            wanted = {str(m) for m in music_ids}
            records = [r for r in records if r.music_id in wanted]
        else:
            records = [r for r in records if getattr(r, "local_audio_path", None)]
        summary["scanned"] = len(records)
        for record in records:
            folder = getattr(record, "folder_path", None)
            if not folder:
                summary["failed"] += 1
                write_event("transcribe.skip", music_id=str(record.music_id),
                            status="skipped", reason="no folder path")
                continue
            audio = getattr(record, "local_audio_path", None)
            # The indexed audio path is frequently a STALE absolute /nas/ path from before
            # the vault moved to /Volumes/zpool — the file is still physically present under
            # a folder-relative name. Trust the hint only if it resolves; otherwise glob the
            # folder (skips ._ AppleDouble shadows). Without this, a library-wide re-transcribe
            # mass-fails ~2000 healthy sounds as "no audio".
            if not audio or not _Path(audio).exists():
                audio = IngestService._existing_audio(_Path(folder))
            if not audio:
                summary["failed"] += 1
                write_event("transcribe.skip", music_id=str(record.music_id),
                            status="skipped", reason="no audio file in folder")
                continue
            try:
                result = transcribe_sound_folder(
                    _Path(folder), audio_path=_Path(audio), transcriber=transcriber, overwrite=True
                )
            except Exception as exc:  # noqa: BLE001 - one bad sound must not stop the batch
                summary["failed"] += 1
                write_event("transcribe.error", music_id=str(record.music_id), **exception_fields(exc))
                continue
            if result.get("status") == "ok":
                summary["ok" if result.get("has_text") else "empty"] += 1
            else:
                summary["failed"] += 1
                write_event("transcribe.skip", music_id=str(record.music_id),
                            status=str(result.get("status")), reason=str(result.get("reason") or ""))
            refreshed = self.db.get(record.music_id)
            if refreshed is not None:
                with self._lock:
                    self._records_by_id[record.music_id] = refreshed
        return summary

    def _reenrich_incomplete(self, music_ids, limit: int) -> dict:
        import tempfile

        from sound_vault.ingest.factory import build_ingest_service
        from sound_vault.ingest.resolve import classify_platform
        from sound_vault.ingest.source_info import fetch_source_info
        from sound_vault.workers.oembed import fetch_sound_metadata

        # A question about named sounds must not load the speech model.
        options = {"transcriber": None} if music_ids else {}
        service = build_ingest_service(vault_root=self.vault_root, db=self.db, **options)
        downloader = service.downloader
        if music_ids:  # asked for by name: check them even when nothing looks missing
            targets = [r for r in (self.db.get(str(m)) for m in music_ids) if r is not None and r.folder_path]
        else:
            targets = self.sounds_needing_enrichment(limit=limit)

        summary = {"scanned": len(targets), "enriched": 0, "unchanged": 0, "failed": 0, "details": []}
        for record in targets:
            try:
                with tempfile.TemporaryDirectory(prefix="sc-reenrich-") as td:
                    def fetch_meta(url, _td=td, _mid=record.music_id, _has_cover=record.artwork_path is not None):
                        merged: dict[str, Any] = {}
                        if classify_platform(url) not in ("tiktok", "unknown"):
                            merged = fetch_source_info(url)
                            merged["author"] = merged["post"].get("author_name") or ""
                            if merged.get("thumbnail") and not _has_cover:
                                merged["cover_path"] = service._download_thumbnail(merged["thumbnail"], Path(_td), _mid)
                            return merged
                        cap = getattr(downloader, "capture_metadata_only", None)
                        if cap is not None and url:
                            info = cap(url, dest_dir=Path(_td), music_id=_mid)
                            author = info.get("artist") or info.get("uploader") or ""
                            merged = {
                                "title": info.get("title") or "",
                                "author": author,
                                "usage_count": info.get("usage_count"),
                                "cover_path": info.get("cover_path") or "",
                                "source_provider": info.get("source_provider") or "",
                            }
                            if info.get("title") and "/music/" in url:
                                merged["native_sound"] = {
                                    "title": info["title"], "artist": author, "url": url,
                                    "is_original": info.get("sound_is_original"),
                                }
                            if info.get("is_commercial") is not None:  # TikTok's own record arrived, so "no song" is an answer too
                                merged |= {k: info.get(k) for k in ("spotify_url", "album", "is_commercial")}
                        if not merged.get("author") or not merged.get("title"):
                            ext = fetch_sound_metadata(url) if url else {}
                            if not merged.get("author") and ext.get("author_name"):
                                merged["author"] = ext["author_name"]
                            if not merged.get("title") and ext.get("title"):
                                merged["title"] = ext["title"]
                            merged.setdefault("source_provider", ext.get("provider_name") or "")
                        return merged

                    result = service.reenrich_existing(
                        folder=record.folder_path,
                        music_id=record.music_id,
                        canonical_url=record.canonical_url,
                        fetch_meta=fetch_meta,
                    )
            except Exception as exc:  # noqa: BLE001 - one bad sound shouldn't stop the batch
                summary["failed"] += 1
                summary["details"].append({"music_id": record.music_id, "status": "failed", "reason": str(exc)})
                continue
            status = result.get("status")
            if status == "enriched":
                summary["enriched"] += 1
                refreshed = self.db.get(record.music_id)
                if refreshed is not None:
                    with self._lock:
                        self._records_by_id[record.music_id] = refreshed
            elif status in ("unchanged",):
                summary["unchanged"] += 1
            else:
                summary["failed"] += 1
            summary["details"].append({"music_id": record.music_id, **result})
        return summary

    def add_shortcut_url(self, url: str, *, source: str, relay_id: str | None = None) -> ShortcutInboxItem:
        return self.inbox.add_url(url, source=source, relay_id=relay_id)

    # Hosts a downloaded pack is allowed to reference (the platforms we ingest).
    _PACK_ALLOWED_HOSTS = ("tiktok.com", "instagram.com", "youtube.com", "youtu.be")

    # Grab http(s) links out of arbitrary pasted text, plus bare "tiktok.com/…" forms
    # (share sheets and chat apps mangle links in both directions).
    _LINK_RE = re.compile(
        r"(?:https?://[^\s<>\"']+)"
        r"|(?:\b(?:www\.)?(?:vm\.|vt\.|m\.)?(?:tiktok\.com|instagram\.com|youtube\.com|youtu\.be)/[^\s<>\"']+)",
        re.IGNORECASE,
    )

    def add_manual_links(self, text: str, *, source: str = "manual") -> dict[str, Any]:
        """Queue hand-entered links (paste a URL, a list, or messy text containing them)
        into the SAME inbox the relay feeds, so manual adds inherit the whole chain of
        custody: receipts, dedup, retries, and the existing "Download & import" worker.

        Idempotent — a URL already queued is skipped, not duplicated. Returns
        ``{queued, skipped, rejected, urls}``."""
        from urllib.parse import urlparse

        from sound_vault.url_safety import is_safe_public_url

        counts = {"queued": 0, "skipped": 0, "rejected": 0}
        found = self._LINK_RE.findall(text or "")
        if not found:
            return {**counts, "urls": [], "reason": "no links found in the pasted text"}

        def _host_ok(url: str) -> bool:
            try:
                host = (urlparse(url).hostname or "").lower()
            except ValueError:
                return False
            return any(host == h or host.endswith("." + h) for h in self._PACK_ALLOWED_HOSTS)

        existing = self.inbox.all_items()
        seen_urls = {i.url for i in existing}
        to_add: list[dict] = []
        queued_urls: list[str] = []
        for raw in found:
            url = str(raw).strip().rstrip(").,;'\"")
            if not url:
                continue
            if not url.lower().startswith(("http://", "https://")):
                url = "https://" + url  # bare tiktok.com/… paste
            if not is_safe_public_url(url) or not _host_ok(url):
                counts["rejected"] += 1
                continue
            if url in seen_urls:
                counts["skipped"] += 1
                continue
            to_add.append({"url": url, "source": source, "relay_id": f"{source}:{url}", "note": "Added manually"})
            seen_urls.add(url)
            queued_urls.append(url)
            counts["queued"] += 1
        if to_add:
            self.inbox.add_urls_bulk(to_add)
        write_event("inbox.manual_add", **{k: str(v) for k, v in counts.items()})
        return {**counts, "urls": queued_urls}

    def import_sound_pack(self, path: "Path | str") -> dict[str, Any]:
        """Queue sounds into the inbox so "Download & import" fetches them with the
        user's own session. Accepts EITHER a Sound Cache sound-pack JSON (``packs``)
        OR a TikTok data export (its ``FavoriteSoundList``) — auto-detected, so the
        user doesn't have to pick the right button. Idempotent per sound (by id).

        The input is UNTRUSTED, so every URL is validated through the SSRF guard +
        a platform host allowlist before queuing — no file:// / internal-IP /
        off-platform links reach the ingest path. Returns a summary dict.
        """
        from urllib.parse import urlparse

        from sound_vault.url_safety import is_safe_public_url

        # Untrusted file: cap the size before reading it whole into memory + parsing
        # on the UI thread (real TikTok exports are ~25 MB; reject 100MB+ bombs).
        _MAX_PACK_BYTES = 64 * 1024 * 1024
        path_obj = Path(path)
        try:
            size = path_obj.stat().st_size
        except OSError as exc:
            raise ValueError(f"could not read import file: {exc}") from exc
        if size > _MAX_PACK_BYTES:
            raise ValueError(
                f"import file too large ({size / 1_048_576:.0f} MB, limit {_MAX_PACK_BYTES // 1_048_576} MB)"
            )
        data = read_json_lenient(path_obj)
        if not isinstance(data, dict):
            raise ValueError("not a Sound Cache sound pack (missing 'packs')")

        def _host_ok(url: str) -> bool:
            try:
                host = (urlparse(url).hostname or "").lower()
            except ValueError:
                return False
            return any(host == h or host.endswith("." + h) for h in self._PACK_ALLOWED_HOSTS)

        existing = self.inbox.all_items()
        seen_urls = {i.url for i in existing}
        seen_ids = {i.relay_id for i in existing if i.relay_id}
        counts = {"queued": 0, "skipped": 0, "rejected": 0}
        to_add: list[dict] = []  # accumulate, then one bulk write (avoids O(n²) + UI freeze)

        def _queue(url: str, mid: str, source: str, note: str) -> None:
            url = (url or "").strip()
            if not url or not is_safe_public_url(url) or not _host_ok(url):
                counts["rejected"] += 1
                return
            relay_id = f"{source}:{mid or url}"
            if url in seen_urls or relay_id in seen_ids:
                counts["skipped"] += 1
                return
            to_add.append({"url": url, "source": source, "relay_id": relay_id, "note": note})
            seen_urls.add(url)
            seen_ids.add(relay_id)
            counts["queued"] += 1

        pack_names: list[str] = []
        if isinstance(data.get("packs"), list):
            for pack in data["packs"]:
                if not isinstance(pack, dict):
                    continue
                name = str(pack.get("name") or pack.get("slug") or "Pack").strip()
                slug = re.sub(r"[^a-z0-9]+", "-", str(pack.get("slug") or name).lower()).strip("-") or "pack"
                pack_names.append(name)
                for sound in pack.get("sounds") or []:
                    if isinstance(sound, dict):
                        _queue(str(sound.get("url") or ""), str(sound.get("music_id") or ""), f"pack:{slug}", name)
        else:
            favorites = self._tiktok_favorite_links(data)
            if favorites is None:
                raise ValueError("not a Sound Cache sound pack (missing 'packs')")
            from sound_vault.importers.tiktok_archive import extract_music_id

            pack_names.append("TikTok favorites")
            for row in favorites:
                link = str((row or {}).get("Link") or (row or {}).get("link") or "")
                mid = extract_music_id(link)
                if not mid:
                    counts["rejected"] += 1
                    continue
                _queue(f"https://www.tiktok.com/music/sound-{mid}", mid, "tiktok_favorites", "TikTok favorites")

        if to_add:
            self.inbox.add_urls_bulk(to_add)
        write_event("pack.imported", source="tiktok" if pack_names == ["TikTok favorites"] else "pack", **{k: str(v) for k, v in counts.items()})
        return {"packs": pack_names, **counts}

    @staticmethod
    def _tiktok_favorite_links(data: dict) -> list | None:
        """Return a TikTok data export's FavoriteSoundList (any nesting), or None
        if this isn't a TikTok export — so import_sound_pack can auto-detect it."""
        from sound_vault.importers.tiktok_archive import _favorite_sound_list

        try:
            return _favorite_sound_list(data)
        except ValueError:
            return None

    def set_user_notes(self, music_id: str, notes: str) -> bool:
        """Persist a sound's user notes to metadata.json (file-native truth) + the
        index (so notes are searchable). Returns False if the sound is unknown."""

        record = self.db.get(music_id)
        if record is None:
            return False
        notes = notes or ""
        folder = record.folder_path
        if folder is not None:
            meta_path = Path(folder) / "metadata.json"
            if meta_path.exists():
                try:
                    with update_json(meta_path) as data:
                        data["user_notes"] = notes
                except (OSError, ValueError):
                    pass
        self.db.update_user_notes(music_id, notes)
        refreshed = self.db.get(music_id)
        if refreshed is not None:
            with self._lock:
                self._records_by_id[music_id] = refreshed
        return True

    def poll_relay_inbox(
        self,
        *,
        base_url: str,
        pair_code: str,
        device_id: str,
        device_secret: str,
        get_json: Callable[..., dict[str, Any]] = _default_get_json,
    ) -> list[RelayInboxItem]:
        if not all(value.strip() for value in (base_url, pair_code, device_id, device_secret)):
            return []
        client = RelayClient(
            base_url=base_url,
            pair_code=pair_code,
            device_id=device_id,
            device_secret=device_secret,
            get_json=get_json,
        )
        try:
            return client.poll_to_inbox(self.inbox_path)
        finally:
            # Surfaced by the UI: an expired pairing polls exactly like an empty queue, so
            # without this the desktop reports "nothing waiting" while the phone's shares
            # are being rejected. Stashed rather than returned to keep the signature (and
            # every caller/test) unchanged.
            self.last_relay_pairing_state = getattr(client, "pairing_state", "unknown")

    def pending_inbox(self) -> list[ShortcutInboxItem]:
        return self.inbox.pending()

    def failed_inbox(self) -> list[ShortcutInboxItem]:
        return self.inbox.failed()

    def retry_inbox_item(self, item_id: str) -> bool:
        """Re-queue one failed inbox item (back to pending) so the next import retries it."""
        return self.inbox.requeue(item_id)

    def retry_all_failed_inbox(self) -> int:
        """Re-queue every failed inbox item for a bulk retry (e.g. after an upstream fix).
        Returns how many were re-queued."""
        return self.inbox.requeue_all_failed()

    def reconcile_inbox(self) -> "ReconcileReport":
        """Verify that everything the relay delivered actually landed in the vault, and
        re-queue anything that didn't (stranded deliveries, phantom folders, imports
        whose audio went missing). Non-destructive: re-ingest is idempotent, so a
        healthy sound just re-confirms as a duplicate. Returns a ReconcileReport the
        UI can summarize."""
        from sound_vault.ingest.factory import build_ingest_service

        service = build_ingest_service(vault_root=self.vault_root, db=self.db, transcriber=None)
        return service.reconcile(self.inbox)

    def inbox_text(self) -> str:
        count = len(self.pending_inbox())
        suffix = "link" if count == 1 else "links"
        return f"{count:,} pending Shortcut {suffix}"

    def review_queue_rows(self) -> list[tuple[str, int, str, str, str]]:
        health = self.db.archive_health_counts()
        rows = [(status, count, "Review status", status, "all") for status, count in self.db.status_counts()]
        duplicate_count = len(self.duplicate_review_groups())
        if duplicate_count:
            rows.append(("Potential duplicates", duplicate_count, "Open duplicate review tab", "all", "all"))
        if health["missing_audio"]:
            rows.append(("Missing local audio", health["missing_audio"], "Add or repair audio file", "all", "missing_audio"))
        if health["missing_evidence"]:
            rows.append(("Missing evidence", health["missing_evidence"], "Add screenshots or source proof", "all", "missing_evidence"))
        if health["missing_artwork"]:
            rows.append(("Missing artwork", health["missing_artwork"], "Backfill true TikTok music-page artwork", "all", "missing_artwork"))
        if health["pending_transcript"]:
            # Only sounds that *can* be transcribed (have audio, none yet) are
            # actionable; instrumentals (empty) aren't a gap to chase.
            rows.append(("Not transcribed yet", health["pending_transcript"], "Run local ASR sidecar worker", "all", "pending_transcript"))
        if health["missing_associated_videos"]:
            rows.append(("Missing associated videos", health["missing_associated_videos"], "Backfill example/trend video evidence", "all", "missing_videos"))
        return rows or [("No review items", 0, "Archive is empty or fully reviewed", "all", "all")]

    def archive_health_rows(self) -> list[tuple[str, str]]:
        health = self.db.archive_health_counts()
        catalog = self.catalog_stats()
        return [
            ("Vault root", str(self.vault_root)),
            ("Index database", str(self.index_path)),
            *latest_import_artifact_rows(self.vault_root),
            ("Indexed unique sounds", f"{health['total']:,}"),
            ("Catalog rows", f"{catalog.catalog_rows:,}"),
            ("Catalog unique IDs", f"{catalog.unique_catalog_ids:,}"),
            ("Duplicate catalog rows", f"{catalog.duplicate_catalog_rows:,}"),
            ("Malformed catalog rows", f"{catalog.malformed_rows:,}"),
            ("Packaged sound folders", f"{catalog.packaged_sound_folders:,}"),
            *package_summary_rows(self.vault_root),
            ("Approved sounds", f"{health['approved']:,}"),
            ("Missing local audio", f"{health['missing_audio']:,}"),
            ("Missing evidence", f"{health['missing_evidence']:,}"),
            ("Missing artwork", f"{health['missing_artwork']:,}"),
            ("Not transcribed yet", f"{health['pending_transcript']:,}"),
            ("Instrumental (no speech)", f"{health['empty_transcript']:,}"),
            ("Missing associated videos", f"{health['missing_associated_videos']:,}"),
            ("Pending inbox links", f"{len(self.pending_inbox()):,}"),
        ]

    def copyable_metadata(self, record: SoundRecord) -> str:
        gaps = []
        if self.play_target_for(record) is None:
            gaps.append("missing audio")
        if not record.evidence_images:
            gaps.append("missing evidence")
        if record.artwork_path is None:
            gaps.append("missing artwork")
        tstate = transcript_state(record)
        if tstate == "pending":
            gaps.append("transcript not run yet")
        elif tstate == "empty":
            gaps.append("instrumental (no speech)")
        elif tstate == "no_audio":
            gaps.append("missing transcript")
        if record.associated_video_count == 0:
            gaps.append("missing associated videos")
        lines = [
            f"Sound: {record.title or record.music_id}",
            f"Artist/source: {record.artist or 'unknown'}",
            f"Music ID: {record.music_id}",
            f"Status: {record.status}",
            f"Usage count: {record.usage_count:,}" if record.usage_count is not None else "Usage count: unknown",
            f"Canonical URL: {record.canonical_url or 'missing'}",
            f"Folder: {record.folder_path}" if record.folder_path else "Folder: missing",
            f"Local audio: {record.local_audio_path}" if record.local_audio_path else "Local audio: missing",
            f"Artwork: {record.artwork_path}" if record.artwork_path else "Artwork: missing",
            f"Tags: {', '.join(record.tags) if record.tags else 'none'}",
            f"Quality gaps: {', '.join(gaps) if gaps else 'none'}",
        ]
        return "\n".join(lines)

    def record_duplicate_decision(
        self,
        *,
        group_id: str,
        decision: str,
        keep_music_id: str = "",
        duplicate_music_ids: list[str] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        return self.duplicate_decisions.record_decision(
            group_id=group_id,
            decision=decision,
            keep_music_id=keep_music_id,
            duplicate_music_ids=duplicate_music_ids or [],
            notes=notes,
        )

    def create_manual_duplicate_group(self, music_ids: list[str] | tuple[str, ...]) -> DuplicateReviewGroup:
        candidates = []
        seen: set[str] = set()
        for music_id in music_ids:
            clean_id = str(music_id or "").strip()
            if not clean_id or clean_id in seen:
                continue
            seen.add(clean_id)
            try:
                record = self.preview_for(clean_id)
            except KeyError:
                continue
            candidates.append(self._duplicate_candidate_from_record(record))
        group = append_manual_duplicate_group(self.duplicate_report_path, candidates)
        write_event(
            "duplicate.manual_group_created",
            group_id=group.group_id,
            candidates=len(group.candidates),
            report_path=str(self.duplicate_report_path),
        )
        return group

    def duplicate_review_groups(self) -> list[DuplicateReviewGroup]:
        reviewed_group_ids = self._reviewed_duplicate_group_ids()
        groups = [*self._print_groups(), *load_duplicate_review_groups(self.duplicate_report_path)]
        with self._lock:
            known = set(self._records_by_id)
        shown: set[frozenset[str]] = set()
        result = []
        for group in groups:
            ids = frozenset(str(candidate.get("music_id") or "") for candidate in group.candidates)
            # A sound print and an old report can name the same pair, or a sound that is gone.
            if group.group_id in reviewed_group_ids or ids in shown or (known and len(ids & known) < 2):
                continue
            shown.add(ids)
            result.append(group)
        return result

    @staticmethod
    def _duplicate_candidate_from_record(record: SoundRecord) -> dict[str, Any]:
        transcript_excerpt = " ".join(record.transcript_text.split())
        return {
            "music_id": record.music_id,
            "title": record.title,
            "artist": record.artist,
            "folder": str(record.folder_path) if record.folder_path else "",
            "local_audio_path": str(record.local_audio_path) if record.local_audio_path else "",
            "artwork_path": str(record.artwork_path) if record.artwork_path else "",
            "transcript_excerpt": transcript_excerpt[:700],
            "duration_seconds": record.duration_seconds,
            "status": record.status,
            "canonical_url": record.canonical_url,
            "source_music_url": record.source_music_url,
        }

    def _reviewed_duplicate_group_ids(self) -> set[str]:
        terminal_decisions = {"duplicates", "not_duplicates", "quarantined_duplicates"}  # the last one: up to 0.5
        reviewed: set[str] = set()
        for row in self.duplicate_decisions.read_decisions():
            group_id = str(row.get("group_id") or "")
            decision = str(row.get("decision") or "")
            if group_id and decision in terminal_decisions:
                reviewed.add(group_id)
            elif decision == "undone":
                reviewed.discard(group_id)
        return reviewed

    def mark_inbox_imported(self, item_id: str) -> None:
        self.inbox.mark_imported(item_id)

    def apply_dedupe_decision(
        self,
        *,
        group_id: str,
        keep_music_id: str,
        duplicate_music_ids: list[str],
        notes: str = "",
        dry_run: bool = False,
    ) -> Any:
        """Record a keep/duplicate verdict AND act on it: archive duplicates, drop from cache."""
        from sound_vault.workers.dedupe_actions import DedupeService

        self.record_duplicate_decision(
            group_id=group_id,
            decision="duplicates",
            keep_music_id=keep_music_id,
            duplicate_music_ids=duplicate_music_ids,
            notes=notes,
        )
        result = DedupeService(self.vault_root).apply_decision(
            keep_music_id=keep_music_id, duplicate_music_ids=duplicate_music_ids, dry_run=dry_run
        )
        if not dry_run and result.archived:
            self.db.delete_many(result.archived)
            with self._lock:
                for music_id in result.archived:
                    self._records_by_id.pop(music_id, None)
                self._catalog_stats = inspect_catalog_stats(self.vault_root)
        return result

    def keep_one(self, *, group_id: str, keep: str, others: list[str]) -> list[dict[str, Any]]:
        """Archive the other copies of a sound. The kept one takes over their favorite mark, bins
        and notes. Returns what :meth:`undo_keep_one` needs."""
        keeper = self.preview_for(keep)
        if keeper.local_audio_path is None or not Path(keeper.local_audio_path).exists():
            raise ValueError("The sound to keep has no audio on this Mac or drive right now.")
        others = [music_id for music_id in others if music_id and music_id != keep]
        favorites = set(self.favorite_music_ids())
        if keep not in favorites and favorites & set(others):
            self.collections.add_favorite(keep)
        for collection in self.library_bins():
            if set(self.library_bin_music_ids(collection.id)) & set(others):
                self.collections.add_to_bin(collection.id, keep)
        notes = [keeper.user_notes.strip()]
        for music_id in others:
            note = self.preview_for(music_id).user_notes.strip()
            if note and note not in "\n".join(notes):
                notes.append(note)
        if len(notes) > 1:
            self.set_user_notes(keep, "\n".join(note for note in notes if note))
        result = self.apply_dedupe_decision(group_id=group_id, keep_music_id=keep, duplicate_music_ids=others)
        return [{**entry, "group_id": group_id} for entry in result.undo_entries]

    def undo_keep_one(self, entries: list[dict[str, Any]]) -> None:
        """Bring archived copies back. What the kept sound took over stays with it."""
        from sound_vault.workers.dedupe_actions import DedupeService

        service = DedupeService(self.vault_root)
        for entry in entries:
            service.undo(entry)
            self._reindex_one(Path(entry["original_folder"]))
        for group_id in {str(entry["group_id"]) for entry in entries}:
            self.record_duplicate_decision(group_id=group_id, decision="undone")

    # ------------------------------------------------------------ sound prints and song names
    def print_path(self, music_id: str) -> Path:
        """Sound prints stay on this Mac, next to the index. They can always be made again."""
        return self.prints_dir / f"{urllib.parse.quote(music_id, safe='')}.plist"

    def sounds_to_read(self, *, name_songs: bool) -> list[tuple[str, bool, bool]]:
        """(music_id, needs a sound print, needs a song name) for sounds with audio, newest first."""
        try:
            printed = {entry.name for entry in os.scandir(self.prints_dir)}
        except OSError:
            printed = set()
        with self._lock:
            records = list(self._records_by_id.values())
        todo = []
        for record in records:
            if record.local_audio_path is None or record.folder_path is None:
                continue
            needs_print = self.print_path(record.music_id).name not in printed
            needs_name = name_songs and not song_of(record)
            if needs_print or needs_name:
                todo.append((record.added_at or record.packaged_at, record.music_id, needs_print, needs_name))
        return [item[1:] for item in sorted(todo, reverse=True)]

    def read_sound(self, music_id: str, *, make_print: bool = True, name_song: bool = False, now: bool = False) -> dict[str, Any] | None:
        """Read one sound's audio once, for its print and its song. Returns the song (see
        ``song_from_parts``), or None when Shazam was not asked or did not answer.
        ``now``: the user waits for this one."""
        record = self.db.get(music_id)
        if record is None or record.local_audio_path is None or record.folder_path is None:
            return None
        if make_print:
            self.prints_dir.mkdir(parents=True, exist_ok=True)
        answer = self.songid.read(
            Path(record.local_audio_path), print_to=self.print_path(music_id) if make_print else None, ask=name_song, now=now
        )
        if answer.get("error"):
            raise OSError(f"the audio can't be read: {answer['error']}")
        song = song_from_parts(answer.get("parts") or []) if name_song else None
        if song is None:
            return None
        song["checked_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        with update_json(Path(record.folder_path) / "metadata.json") as data:
            data["shazam"] = song
        self._reindex_one(Path(record.folder_path))
        return song

    def compare_prints(self, new: "set[str] | None" = None) -> int:
        """Compare all sound prints with each other, or only the ``new`` sounds with the rest.
        It happens on this Mac. Returns how many pairs share audio."""
        with self._lock:
            known = {self.print_path(music_id).name for music_id in self._records_by_id}
        paths = [self.prints_dir / entry.name for entry in os.scandir(self.prints_dir) if entry.name in known]
        rows = []
        if new and self.has_relations():
            rows = [[r.sound, r.other, r.kind, r.share, r.shift] for r in self.relations() if not {r.sound, r.other} & new]
            names = {self.print_path(music_id).stem for music_id in new}
            pairs = self.songid.match(paths, only=sorted(names))
            # The other way round as well: a copy must be found in both directions.
            near = {pair["in"] for pair in pairs} - names
            if near:
                few = [path for path in paths if path.stem in near | names]
                pairs += [pair for pair in self.songid.match(few, only=sorted(near)) if pair["in"] in names]
        else:
            pairs = self.songid.match(paths)
        found = [relation(pair) for pair in pairs]
        checked: dict[frozenset[str], bool] = {}
        for r in found:  # a closer look at the few that seem to be copies
            pair = frozenset((r.sound, r.other))
            if r.kind == "same" and pair not in checked:
                files = [self.db.get(urllib.parse.unquote(name)) for name in (r.sound, r.other)]
                score = likeness(files[0].local_audio_path, files[1].local_audio_path, r.shift)
                checked[pair] = score is None or score >= ALIKE
        rows += [
            [urllib.parse.unquote(r.sound), urllib.parse.unquote(r.other),
             "alike" if r.kind == "same" and not checked[frozenset((r.sound, r.other))] else r.kind, r.share, r.shift]
            for r in found
        ]
        atomic_write_json(self.prints_dir / "relations.json", rows, indent=None)
        self._relations = None
        return len(rows)

    def has_relations(self) -> bool:
        return (self.prints_dir / "relations.json").exists()

    def forget_relations(self) -> None:
        """Compare all sound prints again on the next run."""
        (self.prints_dir / "relations.json").unlink(missing_ok=True)

    def relations(self) -> list[Relation]:
        if self._relations is None:
            rows = []
            if (self.prints_dir / "relations.json").exists():
                rows = read_json_lenient(self.prints_dir / "relations.json", default=[])
            self._relations = [Relation(*row) for row in rows]
        return self._relations

    def related_sounds(self, music_id: str) -> list[Relation]:
        """Other sounds in the library with the same audio in them, the closest first. In each
        one ``sound`` is ``music_id``, so "cut" means that the other sound is the longer one."""
        found: dict[str, Relation] = {}
        for r in self.relations():
            if r.sound == music_id:
                found[r.other] = r
        for r in self.relations():
            if r.other == music_id and r.sound not in found:
                found[r.sound] = Relation(music_id, r.sound, "holds" if r.kind == "cut" else r.kind, r.share, -r.shift)
        with self._lock:
            known = [r for r in found.values() if r.other in self._records_by_id]
        order = {"same": 0, "alike": 0, "cut": 1, "holds": 1, "shares": 2}
        return sorted(known, key=lambda r: (order[r.kind], -r.share))

    def _print_groups(self) -> list[DuplicateReviewGroup]:
        with self._lock:
            records = dict(self._records_by_id)
        relations = [r for r in self.relations() if r.sound in records and r.other in records]
        alike = {r.sound for r in relations if r.kind == "alike"}
        groups = []
        for ids in same_groups(relations):
            name = hashlib.sha1("|".join(ids).encode()).hexdigest()[:12]  # noqa: S324 - a name, not a secret
            groups.append(DuplicateReviewGroup(
                group_id=f"print-{name}", score=1.0,
                reason="Listen first: one may have something on top" if alike & set(ids) else "Same recording",
                candidates=tuple(self._duplicate_candidate_from_record(records[music_id]) for music_id in ids),
            ))
        return groups

    def import_pending(
        self,
        *,
        reporter: Any = None,
        should_stop: "Callable[[], bool] | None" = None,
        on_item: "Callable[[Any], None] | None" = None,
    ) -> list[Any]:
        """Drain pending inbox links: resolve -> download -> package -> cache upsert.

        Returns the per-item ingest outcomes. Newly ingested sounds are refreshed
        into the in-memory record map so previews work without a full rebuild. If a
        reporter is given, each successful ingest reports an anonymized save event.
        """
        from sound_vault.ingest.factory import build_ingest_service

        # ASR is decoupled from the interactive import: the GUI pipelines a separate
        # transcription pass per downloaded item (transcriber=None skips the inline
        # attempt so a CPU-bound whisper run never blocks the next download).
        service = build_ingest_service(vault_root=self.vault_root, db=self.db, transcriber=None)

        def _per_item(outcome: Any) -> None:
            # Refresh the freshly-ingested record into the in-memory map (so previews
            # work without a full rebuild) + report telemetry. Runs per item so a live
            # progress/transcription hook sees an up-to-date map. The caller's on_item
            # runs OUTSIDE the lock to avoid any re-entrant deadlock, and report_save
            # (a network call) is likewise kept off the lock.
            if outcome.status == "ingested" and outcome.music_id:
                with self._lock:
                    record = self.db.get(outcome.music_id)
                    if record is not None:
                        self._records_by_id[outcome.music_id] = record
                if reporter is not None and record is not None:
                    platform = str(record.raw.get("platform") or "") if isinstance(record.raw, dict) else ""
                    reporter.report_save(
                        sound_id=outcome.music_id,
                        platform=platform,
                        title=record.title,
                        artist=record.artist,
                    )
            if on_item is not None:
                on_item(outcome)

        results = service.drain_inbox(self.inbox, should_stop=should_stop, on_item=_per_item)
        with self._lock:
            # A transient FS/mount hiccup here must not fail a completed import.
            try:
                self._catalog_stats = inspect_catalog_stats(self.vault_root)
            except OSError as exc:
                write_event("import.catalog_refresh_failed", **exception_fields(exc))
        return [outcome for _item, outcome in results]

    def poll_and_import(
        self,
        *,
        base_url: str,
        pair_code: str,
        device_id: str,
        device_secret: str,
        get_json: Callable[..., dict[str, Any]] = _default_get_json,
    ) -> list[Any]:
        """Pull new links from the relay into the inbox, then ingest them."""
        self.poll_relay_inbox(
            base_url=base_url,
            pair_code=pair_code,
            device_id=device_id,
            device_secret=device_secret,
            get_json=get_json,
        )
        return self.import_pending()

    def transcription_targets(self, music_ids: "list[str] | None" = None) -> list[tuple[str, Path, Path]]:
        """Sounds that still need transcription: audio present, no transcript yet.

        Returns ``(music_id, folder, audio_path)`` tuples. Pass ``music_ids`` to
        scope to a specific set (e.g. a freshly-imported batch); omit to scan the
        whole index. Used to drive a bounded background transcription pass."""
        with self._lock:
            if music_ids is None:
                records = list(self._records_by_id.values())
            else:
                records = [self._records_by_id.get(m) for m in music_ids]
        targets: list[tuple[str, Path, Path]] = []
        for record in records:
            if record is None or transcript_state(record) != "pending":
                continue
            folder = record.folder_path
            audio = record.local_audio_path
            if folder is not None and audio is not None:
                targets.append((record.music_id, Path(folder), Path(audio)))
        return targets

    def transcribe_targets(
        self,
        targets: "list[tuple[str, Path, Path]]",
        *,
        transcriber: "Callable[[Path], dict[str, Any]] | None" = None,
        progress: "Callable[[int, int, str], None] | None" = None,
        should_stop: "Callable[[], bool] | None" = None,
    ) -> int:
        """Transcribe a bounded list of sounds in place (writes metadata.json).

        Idempotent (skips sounds that already have a transcript) and best-effort
        per item, so one failure never aborts the batch. Builds the local
        faster-whisper transcriber once unless one is injected. Returns how many
        sounds gained a transcript result."""
        if not targets:
            return 0
        from sound_vault.workers.transcription import transcribe_sound_folder

        if transcriber is None:
            from sound_vault.ingest.factory import build_transcriber

            transcriber = build_transcriber()
        if transcriber is None:
            return 0
        done = 0
        total = len(targets)
        for index, (music_id, folder, audio) in enumerate(targets):
            if should_stop is not None and should_stop():
                break
            try:
                result = transcribe_sound_folder(
                    Path(folder), audio_path=Path(audio), transcriber=transcriber, should_stop=should_stop
                )
                if result.get("status") in ("ok", "empty"):
                    done += 1
                else:
                    write_event(
                        "transcribe.skip", music_id=str(music_id),
                        status=str(result.get("status")), reason=str(result.get("reason") or ""),
                    )
            except Exception as exc:  # noqa: BLE001 - per-item best-effort, but never silent
                write_event("transcribe.error", music_id=str(music_id), **exception_fields(exc))
            if progress is not None:
                progress(index + 1, total, music_id)
        return done

    def transcribe_one(
        self,
        music_id: str,
        folder: "Path | str",
        audio: "Path | str",
        *,
        transcriber: "Callable[[Path], dict[str, Any]]",
        should_stop: "Callable[[], bool] | None" = None,
    ) -> bool:
        """Transcribe a single just-downloaded sound and refresh its index row so the
        transcript surfaces incrementally — no full vault rebuild. Idempotent (skips
        if already transcribed) and best-effort. Returns True if transcript text was
        produced. Safe to call from a dedicated transcription thread: IndexDatabase
        opens a fresh connection per call (WAL), so the upsert can't collide with the
        import thread's own writes."""
        from sound_vault.workers.transcription import transcribe_sound_folder

        if should_stop is not None and should_stop():
            return False
        try:
            result = transcribe_sound_folder(
                Path(folder), audio_path=Path(audio), transcriber=transcriber, should_stop=should_stop
            )
        except Exception as exc:  # noqa: BLE001 - per-item best-effort, but never silent
            write_event("transcribe.error", music_id=str(music_id), **exception_fields(exc))
            return False
        status = result.get("status")
        if status not in ("ok", "empty"):
            write_event(
                "transcribe.skip", music_id=str(music_id),
                status=str(status), reason=str(result.get("reason") or ""),
            )
            return False
        self._reindex_one(Path(folder))
        return status == "ok"

    def analysis_targets(self, priority: "list[str] | None" = None) -> list[tuple[str, Path, Path]]:
        """Sounds with local audio that may need a waveform: ``(music_id, folder, audio_path)``.
        Drives the background backfill.

        Order: sounds with no waveform at all first, then sounds analysed by an older
        version (read from the indexed metadata, no file I/O). Within each group, ids in
        ``priority`` (the rows on screen, in display order) come first."""
        from sound_vault.vault.analysis import needs_analysis

        with self._lock:
            records = list(self._records_by_id.values())
        rank = {mid: i for i, mid in enumerate(priority or ())}
        missing: list[tuple[str, Path, Path]] = []
        stale: list[tuple[str, Path, Path]] = []
        for record in records:
            if record.folder_path is None or record.local_audio_path is None:
                continue
            target = (record.music_id, Path(record.folder_path), Path(record.local_audio_path))
            if record.waveform_path is None:
                missing.append(target)
            elif needs_analysis(record.raw if isinstance(record.raw, dict) else {}):
                stale.append(target)
        order = lambda t: rank.get(t[0], len(rank))  # noqa: E731 - local sort key
        return sorted(missing, key=order) + sorted(stale, key=order)

    def analyze_one(self, music_id: str, folder: "Path | str", audio: "Path | str") -> bool:
        """Compute waveform + BPM for one sound and refresh its index row. Best-effort;
        returns True when new analysis was written."""
        from sound_vault.vault.analysis import analyze_sound_folder

        try:
            result = analyze_sound_folder(Path(folder), Path(audio))
        except Exception as exc:  # noqa: BLE001 - per-item best-effort, never fatal
            write_event("analysis.error", music_id=str(music_id), **exception_fields(exc))
            return False
        if result is None:
            return False
        self._reindex_one(Path(folder))
        return True

    def _reindex_one(self, folder: Path) -> None:
        """Rebuild + upsert one sound's index row from its on-disk metadata (used
        after an incremental transcription so the new transcript is queryable without
        a full vault rebuild)."""
        import json

        meta_path = Path(folder) / "metadata.json"
        try:
            metadata = read_json_lenient(meta_path)
        except (OSError, json.JSONDecodeError):
            return
        record = build_record(self.vault_root, metadata)
        if record is None:
            return
        self.db.upsert(record)
        with self._lock:
            self._records_by_id[record.music_id] = record

    def inbox_progress(self) -> dict[str, int]:
        """Status tally for the global import progress bar (file-backed, restart-safe):
        ``{total, pending, imported, failed}``."""
        return self.inbox.counts()

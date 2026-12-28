from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from pathlib import Path
from sys import intern
from threading import RLock

from sound_vault.vault.indexer import SoundRecord


@dataclass(frozen=True)
class IndexStats:
    total_sounds: int
    approved_sounds: int


MAX_RESULTS = 50_000
_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


# Column order shared by rebuild() and upsert() so they never drift apart.
_COLUMNS = (
    "music_id", "title", "artist", "tags", "status", "associated_video_count",
    "added_at", "packaged_at", "folder_path", "local_audio_path", "artwork_path",
    "evidence_image_count", "usage_count", "source_provider", "source_confidence",
    "vault_version", "canonical_url", "source_music_url", "music_page_title",
    "video_manifest_captured_at", "transcript_text", "transcript_language",
    "transcript_path", "duration_seconds", "user_notes", "search_text",
    "raw_json", "evidence_paths", "associated_videos", "bpm", "waveform_path", "hashtags",
    "fingerprint",
)

# Columns selected for read (everything except search_text and fingerprint), in _row_to_record order.
_READ_COLUMNS = (
    "music_id", "title", "artist", "tags", "status", "associated_video_count",
    "added_at", "packaged_at", "folder_path", "local_audio_path", "artwork_path",
    "usage_count", "source_provider", "source_confidence", "vault_version",
    "canonical_url", "source_music_url", "music_page_title", "video_manifest_captured_at",
    "transcript_text", "transcript_language", "transcript_path", "duration_seconds",
    "user_notes", "raw_json", "evidence_paths", "associated_videos", "bpm", "waveform_path",
    "hashtags",
)


def _record_values(record: SoundRecord, fingerprint: str = "") -> tuple:
    evidence_image_count = len(record.evidence_images)
    raw_json, evidence_paths, associated_videos = record.packed()
    return (
        record.music_id,
        record.title,
        record.artist,
        ",".join(record.tags),
        record.status,
        record.associated_video_count,
        record.added_at,
        record.packaged_at,
        str(record.folder_path) if record.folder_path else "",
        str(record.local_audio_path) if record.local_audio_path else "",
        str(record.artwork_path) if record.artwork_path else "",
        evidence_image_count,
        record.usage_count,
        record.source_provider,
        record.source_confidence,
        record.vault_version,
        record.canonical_url,
        record.source_music_url,
        record.music_page_title,
        record.video_manifest_captured_at,
        record.transcript_text,
        record.transcript_language,
        str(record.transcript_path) if record.transcript_path else "",
        record.duration_seconds,
        record.user_notes,
        record.search_text,
        raw_json,
        evidence_paths,
        associated_videos,
        record.bpm,
        str(record.waveform_path) if record.waveform_path else "",
        json.dumps(record.hashtags, ensure_ascii=False) if record.hashtags else "",
        fingerprint,
    )


class IndexDatabase:
    def __init__(self, path: Path) -> None:
        self.write_lock = RLock()
        # Sounds written since a scan last cleared this: what the scan read of them may be old.
        self.written_ids: set[str] = set()
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._ensure_schema()
        except sqlite3.DatabaseError:
            self._reset_cache_file()
            self._ensure_schema()

    def rebuild(self, records: list[SoundRecord], fingerprints: dict[str, str] | None = None) -> None:
        deduped = {record.music_id: record for record in records}
        fingerprints = fingerprints or {}
        with self._connect() as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DROP TABLE IF EXISTS sounds_rebuild")
                db.execute("DROP TABLE IF EXISTS sounds_search_rebuild")
                self._create_sounds_table(db, "sounds_rebuild")
                self._create_search_table(db, "sounds_search_rebuild")
                self._insert_records(db, "sounds_rebuild", list(deduped.values()), fingerprints)
                self._insert_search_records(db, "sounds_search_rebuild", list(deduped.values()))
                db.execute("DROP TABLE sounds")
                db.execute("DROP TABLE IF EXISTS sounds_search")
                db.execute("ALTER TABLE sounds_rebuild RENAME TO sounds")
                db.execute("ALTER TABLE sounds_search_rebuild RENAME TO sounds_search")
                self._ensure_query_indexes(db)
                db.commit()
            except Exception:
                db.rollback()
                db.execute("DROP TABLE IF EXISTS sounds_rebuild")
                db.execute("DROP TABLE IF EXISTS sounds_search_rebuild")
                db.commit()
                raise

    def upsert(self, record: SoundRecord) -> None:
        """Insert or update a single sound without rebuilding the whole cache."""
        self.upsert_many([record])

    def fingerprints(self) -> dict[str, str]:
        """music_id -> folder fingerprint from the last scan ("" = read the folder again)."""
        with self._connect() as db:
            return dict(db.execute("SELECT music_id, fingerprint FROM sounds").fetchall())

    def upsert_many(self, records: list[SoundRecord], fingerprints: dict[str, str] | None = None) -> None:
        """Without ``fingerprints`` the rows are read from disk again on the next update."""
        deduped = {record.music_id: record for record in records}
        if not deduped:
            return
        placeholders = ", ".join("?" for _ in _COLUMNS)
        update_clause = ", ".join(f"{column}=excluded.{column}" for column in _COLUMNS if column != "music_id")
        sql = (
            f"INSERT INTO sounds ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
            f"ON CONFLICT(music_id) DO UPDATE SET {update_clause}"
        )
        fingerprints = fingerprints or {}
        with self.write_lock, self._connect() as db:
            self.written_ids |= deduped.keys()
            db.executemany(
                sql, (_record_values(record, fingerprints.get(record.music_id, "")) for record in deduped.values())
            )
            # keep the standalone FTS5 table in sync (delete-then-insert)
            self._delete_ids(db, "sounds_search", list(deduped))
            self._insert_search_records(db, "sounds_search", list(deduped.values()))
            db.commit()

    @staticmethod
    def _delete_ids(db: sqlite3.Connection, table_name: str, ids: list[str]) -> None:
        # In chunks: the search table has no index on music_id, so each statement reads it all.
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            db.execute(f"DELETE FROM {table_name} WHERE music_id IN ({', '.join('?' for _ in chunk)})", chunk)

    def delete_many(self, music_ids: list[str]) -> None:
        ids = [mid for mid in music_ids if mid]
        if not ids:
            return
        with self.write_lock, self._connect() as db:
            self.written_ids.update(ids)
            self._delete_ids(db, "sounds", ids)
            self._delete_ids(db, "sounds_search", ids)
            db.commit()

    def _insert_records(
        self,
        db: sqlite3.Connection,
        table_name: str,
        records: list[SoundRecord],
        fingerprints: dict[str, str],
    ) -> None:
        placeholders = ", ".join("?" for _ in _COLUMNS)
        db.executemany(
            f"INSERT INTO {table_name} ({', '.join(_COLUMNS)}) VALUES ({placeholders})",
            (_record_values(record, fingerprints.get(record.music_id, "")) for record in records),
        )

    def _insert_search_records(
        self,
        db: sqlite3.Connection,
        table_name: str,
        records: list[SoundRecord],
    ) -> None:
        db.executemany(
            f"INSERT INTO {table_name} (music_id, search_text) VALUES (?, ?)",
            ((record.music_id, record.search_text) for record in records),
        )

    def _select_columns(self, prefix: str = "sounds.") -> str:
        return ", ".join(f"{prefix}{column}" for column in _READ_COLUMNS)

    def search(self, query: str, **filters) -> list[SoundRecord]:
        """Full records matching ``query`` + filters, newest first."""
        sql, params = self._search_sql(self._select_columns(), query, **filters)
        with self._connect() as db:
            rows = db.execute(sql, params).fetchall()
        return [self._row_to_record(row) for row in rows]

    def search_ids(self, query: str, *, ordered: bool = True, **filters) -> list[str]:
        """Just the music IDs ``search`` would return, in the same order. A caller that
        sorts the rows itself passes ``ordered=False``, which skips the sort here.

        Decoding a full row (three JSON blobs + paths) costs ~80 µs; for a 20k-row
        library that is most of a refresh. Callers with an in-memory record cache (the
        view model) use this and only decode the IDs they don't have."""
        with self._connect() as db:
            if not ordered:
                sql, params = self._search_sql("sounds.music_id", query, ordered=False, **filters)
                rows = db.execute(sql, params).fetchall()
                if len(rows) < MAX_RESULTS:  # past the limit, the order decides which rows are kept
                    return [row[0] for row in rows]
            sql, params = self._search_sql("sounds.music_id", query, **filters)
            return [row[0] for row in db.execute(sql, params).fetchall()]

    def get_many(self, music_ids: list[str]) -> list[SoundRecord]:
        """Full records for ``music_ids`` (any order; missing IDs are skipped)."""
        out: list[SoundRecord] = []
        ids = list(dict.fromkeys(str(m) for m in music_ids))
        with self._connect() as db:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                marks = ", ".join("?" for _ in chunk)
                sql = f"SELECT {self._select_columns()} FROM sounds WHERE music_id IN ({marks})"
                out.extend(self._row_to_record(row) for row in db.execute(sql, chunk).fetchall())
        return out

    def _search_sql(
        self,
        columns: str,
        query: str,
        *,
        limit: int | None = None,
        ordered: bool = True,
        duration_filter: str = "all",
        media_filter: str = "all",
        status_filter: str = "all",
        usage_filter: str = "all",
    ) -> tuple[str, tuple]:
        normalized = query.strip().lower()
        if limit is not None:
            limit = max(1, min(int(limit), 10000))
        else:
            limit = MAX_RESULTS
        fts_query = self._fts_query(normalized)
        sql = f"SELECT {columns} FROM sounds"
        clauses: list[str] = []
        params_list: list[object] = []
        if fts_query:
            sql += " JOIN sounds_search ON sounds_search.music_id = sounds.music_id"
            clauses.append("sounds_search MATCH ?")
            params_list.append(fts_query)
        if duration_filter == "under_30":
            clauses.append("sounds.duration_seconds IS NOT NULL AND sounds.duration_seconds < 30")
        elif duration_filter == "30_plus":
            clauses.append("sounds.duration_seconds IS NOT NULL AND sounds.duration_seconds >= 30")
        if media_filter == "has_audio":
            clauses.append("COALESCE(sounds.local_audio_path, '') != ''")
        elif media_filter == "missing_audio":
            clauses.append("COALESCE(sounds.local_audio_path, '') = ''")
        elif media_filter == "has_artwork":
            clauses.append("COALESCE(sounds.artwork_path, '') != ''")
        elif media_filter == "missing_artwork":
            clauses.append("COALESCE(sounds.artwork_path, '') = ''")
        elif media_filter == "has_transcript":
            clauses.append("COALESCE(sounds.transcript_text, '') != ''")
        elif media_filter == "missing_transcript":
            clauses.append("COALESCE(sounds.transcript_text, '') = ''")
        elif media_filter == "empty_transcript":
            # Transcribed (a sidecar path exists) but no text -> instrumental.
            # Stat-free mirror of indexer.transcript_state's "empty".
            clauses.append(
                "COALESCE(sounds.transcript_text, '') = '' AND COALESCE(sounds.transcript_path, '') != ''"
            )
        elif media_filter == "pending_transcript":
            # Has audio, no transcript sidecar yet -> not transcribed.
            clauses.append(
                "COALESCE(sounds.transcript_text, '') = '' "
                "AND COALESCE(sounds.transcript_path, '') = '' "
                "AND COALESCE(sounds.local_audio_path, '') != ''"
            )
        elif media_filter == "has_song":
            clauses.append(
                """(sounds.raw_json LIKE '%"match": "full"%' OR sounds.raw_json LIKE '%"match": "part"%'"""
                """ OR sounds.raw_json LIKE '%"spotify_url": "https://open.spotify.com/track/%')"""
            )
        elif media_filter == "has_videos":
            clauses.append("sounds.associated_video_count > 0")
        elif media_filter == "missing_videos":
            clauses.append("sounds.associated_video_count = 0")
        elif media_filter == "has_evidence":
            clauses.append("COALESCE(sounds.evidence_image_count, 0) > 0")
        elif media_filter == "missing_evidence":
            clauses.append("COALESCE(sounds.evidence_image_count, 0) = 0")
        if status_filter and status_filter != "all":
            clauses.append("COALESCE(NULLIF(sounds.status, ''), 'unreviewed') = ?")
            params_list.append(status_filter)
        if usage_filter == "unknown_usage":
            clauses.append("sounds.usage_count IS NULL")
        elif usage_filter == "under_1k":
            clauses.append("sounds.usage_count IS NOT NULL AND sounds.usage_count < 1000")
        elif usage_filter == "over_1k":
            clauses.append("sounds.usage_count IS NOT NULL AND sounds.usage_count >= 1000")
        elif usage_filter == "over_100k":
            clauses.append("sounds.usage_count IS NOT NULL AND sounds.usage_count >= 100000")
        elif usage_filter == "over_1m":
            clauses.append("sounds.usage_count IS NOT NULL AND sounds.usage_count >= 1000000")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        if not ordered:
            return f"{sql} LIMIT ?", (*params_list, limit)
        sql += """
            ORDER BY COALESCE(NULLIF(sounds.packaged_at, ''), NULLIF(sounds.added_at, ''), sounds.title) DESC,
                     sounds.title COLLATE NOCASE
            LIMIT ?
        """
        return sql, (*params_list, limit)

    @staticmethod
    def _fts_query(query: str) -> str:
        tokens = [token for token in _FTS_TOKEN_RE.findall(query.lower()) if token]
        if not tokens:
            return ""
        return " ".join(f"{token}*" for token in tokens)

    def update_user_notes(self, music_id: str, notes: str) -> bool:
        """Set a sound's user notes + refresh its search row so notes are searchable."""
        from dataclasses import replace

        with self.write_lock:
            record = self.get(music_id)
            if record is None:
                return False
            self.upsert(replace(record, user_notes=notes))
        return True

    def count_usage_at_least(self, threshold: int) -> int:
        """Cheap COUNT for the popularity stat — avoids building full records just to len()."""
        with self._connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM sounds WHERE usage_count IS NOT NULL AND usage_count >= ?",
                (int(threshold),),
            ).fetchone()
        return int(row[0]) if row else 0

    def get(self, music_id: str) -> SoundRecord | None:
        sql = f"SELECT {self._select_columns()} FROM sounds WHERE music_id = ? LIMIT 1"
        with self._connect() as db:
            rows = db.execute(sql, (music_id,)).fetchall()
        if not rows:
            return None
        return self._row_to_record(rows[0])

    @staticmethod
    def _row_to_record(row: sqlite3.Row | tuple) -> SoundRecord:
        def path(value: str | None) -> Path | None:
            return Path(value) if value else None

        # intern(): these hold a handful of values across the library, so share the strings.
        return SoundRecord(
            music_id=str(row[0]),
            title=str(row[1] or ""),
            artist=str(row[2] or ""),
            tags=tuple(intern(tag) for tag in str(row[3] or "").split(",") if tag),
            status=intern(str(row[4] or "unreviewed")),
            associated_video_count=int(row[5] or 0),
            added_at=str(row[6] or ""),
            packaged_at=str(row[7] or ""),
            folder_path=path(row[8]),
            local_audio_path=path(row[9]),
            artwork_path=path(row[10]),
            usage_count=int(row[11]) if row[11] is not None else None,
            source_provider=intern(str(row[12] or "")),
            source_confidence=intern(str(row[13] or "")),
            vault_version=intern(str(row[14] or "")),
            canonical_url=str(row[15] or ""),
            source_music_url=str(row[16] or ""),
            music_page_title=str(row[17] or ""),
            video_manifest_captured_at=str(row[18] or ""),
            transcript_text=str(row[19] or ""),
            transcript_language=intern(str(row[20] or "")),
            transcript_path=path(row[21]),
            duration_seconds=float(row[22]) if row[22] is not None else None,
            user_notes=str(row[23] or ""),
            raw={},  # packed below
            bpm=float(row[27]) if row[27] is not None else None,
            waveform_path=path(row[28]),
            hashtags=tuple(json.loads(row[29])) if row[29] else (),
        ).pack((row[24] or "", row[25] or "", row[26] or ""))

    def stats(self) -> IndexStats:
        with self._connect() as db:
            total = int(db.execute("SELECT COUNT(*) FROM sounds").fetchone()[0])
            approved = int(db.execute("SELECT COUNT(*) FROM sounds WHERE status = 'approved'").fetchone()[0])
        return IndexStats(total_sounds=total, approved_sounds=approved)

    def status_counts(self) -> list[tuple[str, int]]:
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT COALESCE(NULLIF(status, ''), 'unreviewed') AS queue, COUNT(*)
                FROM sounds
                GROUP BY queue
                ORDER BY COUNT(*) DESC, queue COLLATE NOCASE
                """
            ).fetchall()
        return [(str(row[0]), int(row[1])) for row in rows]

    def archive_health_counts(self) -> dict[str, int]:
        with self._connect() as db:
            row = db.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END) AS approved,
                    SUM(CASE WHEN COALESCE(local_audio_path, '') = '' THEN 1 ELSE 0 END) AS missing_audio,
                    SUM(CASE WHEN COALESCE(evidence_image_count, 0) = 0 THEN 1 ELSE 0 END) AS missing_evidence,
                    SUM(CASE WHEN COALESCE(artwork_path, '') = '' THEN 1 ELSE 0 END) AS missing_artwork,
                    SUM(CASE WHEN COALESCE(transcript_text, '') = '' THEN 1 ELSE 0 END) AS missing_transcript,
                    SUM(CASE WHEN COALESCE(associated_video_count, 0) = 0 THEN 1 ELSE 0 END) AS missing_associated_videos,
                    -- Split the empty-transcript total into the two actionable buckets
                    -- (stat-free mirror of indexer.transcript_state).
                    SUM(CASE WHEN COALESCE(transcript_text, '') = ''
                             AND COALESCE(transcript_path, '') != '' THEN 1 ELSE 0 END) AS empty_transcript,
                    SUM(CASE WHEN COALESCE(transcript_text, '') = ''
                             AND COALESCE(transcript_path, '') = ''
                             AND COALESCE(local_audio_path, '') != '' THEN 1 ELSE 0 END) AS pending_transcript
                FROM sounds
                """
            ).fetchone()
        return {
            "total": int(row[0] or 0),
            "approved": int(row[1] or 0),
            "missing_audio": int(row[2] or 0),
            "missing_evidence": int(row[3] or 0),
            "missing_artwork": int(row[4] or 0),
            "missing_transcript": int(row[5] or 0),
            "missing_associated_videos": int(row[6] or 0),
            "empty_transcript": int(row[7] or 0),
            "pending_transcript": int(row[8] or 0),
        }

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5.0)
        db.execute("PRAGMA busy_timeout = 5000")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
        return db

    def _ensure_schema(self) -> None:
        with self._connect() as db:
            self._create_sounds_table(db, "sounds", if_not_exists=True)
            columns = {row[1] for row in db.execute("PRAGMA table_info(sounds)").fetchall()}
            migrations = {
                "added_at": "ALTER TABLE sounds ADD COLUMN added_at TEXT NOT NULL DEFAULT ''",
                "packaged_at": "ALTER TABLE sounds ADD COLUMN packaged_at TEXT NOT NULL DEFAULT ''",
                "folder_path": "ALTER TABLE sounds ADD COLUMN folder_path TEXT NOT NULL DEFAULT ''",
                "local_audio_path": "ALTER TABLE sounds ADD COLUMN local_audio_path TEXT NOT NULL DEFAULT ''",
                "artwork_path": "ALTER TABLE sounds ADD COLUMN artwork_path TEXT NOT NULL DEFAULT ''",
                "evidence_image_count": "ALTER TABLE sounds ADD COLUMN evidence_image_count INTEGER NOT NULL DEFAULT 0",
                "usage_count": "ALTER TABLE sounds ADD COLUMN usage_count INTEGER",
                "source_provider": "ALTER TABLE sounds ADD COLUMN source_provider TEXT NOT NULL DEFAULT ''",
                "source_confidence": "ALTER TABLE sounds ADD COLUMN source_confidence TEXT NOT NULL DEFAULT ''",
                "vault_version": "ALTER TABLE sounds ADD COLUMN vault_version TEXT NOT NULL DEFAULT ''",
                "canonical_url": "ALTER TABLE sounds ADD COLUMN canonical_url TEXT NOT NULL DEFAULT ''",
                "source_music_url": "ALTER TABLE sounds ADD COLUMN source_music_url TEXT NOT NULL DEFAULT ''",
                "music_page_title": "ALTER TABLE sounds ADD COLUMN music_page_title TEXT NOT NULL DEFAULT ''",
                "video_manifest_captured_at": "ALTER TABLE sounds ADD COLUMN video_manifest_captured_at TEXT NOT NULL DEFAULT ''",
                "transcript_text": "ALTER TABLE sounds ADD COLUMN transcript_text TEXT NOT NULL DEFAULT ''",
                "transcript_language": "ALTER TABLE sounds ADD COLUMN transcript_language TEXT NOT NULL DEFAULT ''",
                "transcript_path": "ALTER TABLE sounds ADD COLUMN transcript_path TEXT NOT NULL DEFAULT ''",
                "duration_seconds": "ALTER TABLE sounds ADD COLUMN duration_seconds REAL",
                "user_notes": "ALTER TABLE sounds ADD COLUMN user_notes TEXT NOT NULL DEFAULT ''",
                "search_text": "ALTER TABLE sounds ADD COLUMN search_text TEXT NOT NULL DEFAULT ''",
                "raw_json": "ALTER TABLE sounds ADD COLUMN raw_json TEXT NOT NULL DEFAULT ''",
                "evidence_paths": "ALTER TABLE sounds ADD COLUMN evidence_paths TEXT NOT NULL DEFAULT ''",
                "associated_videos": "ALTER TABLE sounds ADD COLUMN associated_videos TEXT NOT NULL DEFAULT ''",
                "bpm": "ALTER TABLE sounds ADD COLUMN bpm REAL",
                "waveform_path": "ALTER TABLE sounds ADD COLUMN waveform_path TEXT NOT NULL DEFAULT ''",
                "hashtags": "ALTER TABLE sounds ADD COLUMN hashtags TEXT NOT NULL DEFAULT ''",
                "fingerprint": "ALTER TABLE sounds ADD COLUMN fingerprint TEXT NOT NULL DEFAULT ''",
            }
            for column, statement in migrations.items():
                if column not in columns:
                    db.execute(statement)
            db.execute(
                """
                UPDATE sounds
                SET search_text = LOWER(
                    TRIM(
                        COALESCE(music_id, '') || ' ' ||
                        COALESCE(title, '') || ' ' ||
                        COALESCE(artist, '') || ' ' ||
                        COALESCE(added_at, '') || ' ' ||
                        COALESCE(packaged_at, '') || ' ' ||
                        COALESCE(CAST(usage_count AS TEXT), '') || ' ' ||
                        COALESCE(source_provider, '') || ' ' ||
                        COALESCE(source_confidence, '') || ' ' ||
                        COALESCE(vault_version, '') || ' ' ||
                        COALESCE(canonical_url, '') || ' ' ||
                        COALESCE(source_music_url, '') || ' ' ||
                        COALESCE(music_page_title, '') || ' ' ||
                        COALESCE(video_manifest_captured_at, '') || ' ' ||
                        COALESCE(transcript_text, '') || ' ' ||
                        COALESCE(transcript_language, '') || ' ' ||
                        REPLACE(COALESCE(tags, ''), ',', ' ')
                    )
                )
                WHERE search_text = ''
                """
            )
            self._ensure_search_table(db)
            self._ensure_query_indexes(db)
            db.commit()

    def _create_sounds_table(
        self,
        db: sqlite3.Connection,
        table_name: str,
        *,
        if_not_exists: bool = False,
    ) -> None:
        if table_name not in {"sounds", "sounds_rebuild"}:
            raise ValueError(f"unexpected table name: {table_name}")
        existence_clause = "IF NOT EXISTS " if if_not_exists else ""
        db.execute(
            f"""
                CREATE TABLE {existence_clause}{table_name} (
                    music_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    artist TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    status TEXT NOT NULL,
                    associated_video_count INTEGER NOT NULL DEFAULT 0,
                    added_at TEXT NOT NULL DEFAULT '',
                    packaged_at TEXT NOT NULL DEFAULT '',
                    folder_path TEXT NOT NULL DEFAULT '',
                    local_audio_path TEXT NOT NULL DEFAULT '',
                    artwork_path TEXT NOT NULL DEFAULT '',
                    evidence_image_count INTEGER NOT NULL DEFAULT 0,
                    usage_count INTEGER,
                    source_provider TEXT NOT NULL DEFAULT '',
                    source_confidence TEXT NOT NULL DEFAULT '',
                    vault_version TEXT NOT NULL DEFAULT '',
                    canonical_url TEXT NOT NULL DEFAULT '',
                    source_music_url TEXT NOT NULL DEFAULT '',
                    music_page_title TEXT NOT NULL DEFAULT '',
                    video_manifest_captured_at TEXT NOT NULL DEFAULT '',
                    transcript_text TEXT NOT NULL DEFAULT '',
                    transcript_language TEXT NOT NULL DEFAULT '',
                    transcript_path TEXT NOT NULL DEFAULT '',
                    duration_seconds REAL,
                    user_notes TEXT NOT NULL DEFAULT '',
                    search_text TEXT NOT NULL,
                    raw_json TEXT NOT NULL DEFAULT '',
                    evidence_paths TEXT NOT NULL DEFAULT '',
                    associated_videos TEXT NOT NULL DEFAULT '',
                    bpm REAL,
                    waveform_path TEXT NOT NULL DEFAULT '',
                    hashtags TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL DEFAULT ''
                )
                """
        )

    def _create_search_table(self, db: sqlite3.Connection, table_name: str) -> None:
        if table_name not in {"sounds_search", "sounds_search_rebuild"}:
            raise ValueError(f"unexpected search table name: {table_name}")
        db.execute(
            f"""
                CREATE VIRTUAL TABLE {table_name}
                USING fts5(music_id UNINDEXED, search_text, tokenize='unicode61')
                """
        )

    def _ensure_search_table(self, db: sqlite3.Connection) -> None:
        exists = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'sounds_search' LIMIT 1"
        ).fetchone()
        if exists:
            return
        self._create_search_table(db, "sounds_search")
        db.execute(
            """
                INSERT INTO sounds_search (music_id, search_text)
                SELECT music_id, search_text FROM sounds
                """
        )

    @staticmethod
    def _ensure_query_indexes(db: sqlite3.Connection) -> None:
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_status ON sounds(status)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_usage_count ON sounds(usage_count)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_duration ON sounds(duration_seconds)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_audio ON sounds(local_audio_path)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_artwork ON sounds(artwork_path)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_videos ON sounds(associated_video_count)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_sounds_packaged_added ON sounds(packaged_at, added_at)")

    def _reset_cache_file(self) -> None:
        for candidate in (self.path, self.path.with_name(f"{self.path.name}-wal"), self.path.with_name(f"{self.path.name}-shm")):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass

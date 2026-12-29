"""Track repository queries."""

from __future__ import annotations
import os
import re
import logging
logger = logging.getLogger(__name__)


from datetime import datetime
from typing import Any, Iterable, Set

from helpers.normalization_service import (
    normalize_artist,
    normalize_title_for_lookup,
    normalize_album,
)

from sqlalchemy import text

from db.engine import db_session

from services.metadata.tag_file_service import ( 
    update_file_tags
)


def get_ids_with_unconfirmed_local_edits(
    track_ids: Iterable[str], *, session: Any | None = None
) -> set[str]:
    """Track ids among *track_ids* whose local metadata edit is not yet verified.

    ``metadata_dirty_for_navidrome`` is set by the album save before its file
    phase and cleared only by a tag sync that confirms the files. Stale-row
    cleanup must not delete these: the database edit would be lost with them.

    Uses SQLAlchemy's expanding IN, so production (PostgreSQL) and the SQLite
    test engine compile the same statement; no dialect branch in callers.
    """
    ids = sorted({str(value) for value in track_ids or [] if str(value or "").strip()})
    if not ids:
        return set()
    from sqlalchemy import select

    from db.models import Track

    def _query(active: Any) -> set[str]:
        rows = active.execute(
            select(Track.id).where(
                Track.id.in_(ids),
                Track.metadata_dirty_for_navidrome.is_(True),
            )
        ).all()
        return {str(row[0]) for row in rows or [] if row and row[0] is not None}

    if session is not None:
        return _query(session)
    with db_session() as active_session:
        return _query(active_session)


def _file_path_identity(value: Any) -> str:
    """A comparable key for one physical file, or ``""`` when there is none.

    Paths reach the DB from several writers (Navidrome, the MP3 import, manual
    edits) with either separator, so the comparison is separator- and
    case-insensitive. Queued placeholders are NOT files and never collapse.
    """
    text_value = str(value or "").strip()
    if not text_value or text_value.startswith("__queued_for_download__"):
        return ""
    return text_value.replace("\\", "/").casefold()


def _track_row_completeness(row: dict[str, Any]) -> tuple[bool, bool, bool, str]:
    """How much a duplicate ROW is worth keeping for display.

    Prefer a row that carries the identifiers the page and the scans need, then
    one with a duration, then the most recently scanned.
    """
    def _has(name: str) -> bool:
        return bool(str(row.get(name) or "").strip())

    return (
        _has("recording_mbid") or _has("mbid"),
        bool(row.get("duration")),
        _has("title"),
        str(row.get("last_scanned") or ""),
    )


def dedupe_track_rows_by_file_path(
    rows: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse rows that point at the SAME file into one.

    ⭐ ONE FILE IS ONE TRACK, whatever the table says.

    A re-import whose metadata differed from the stored row (the MP3 import used
    to match on title/artist/album only) can leave TWO rows with the identical
    ``file_path``. The album page then rendered the same song twice, and the
    duplicate badge called it "downloaded more than once" — although there is
    one file on disk. The extra row is a bookkeeping duplicate, not another
    copy, so it must not be shown (or recommended for file deletion) as one.

    The database rows are left alone: the existing duplicate-row cleanup
    (``/api/database/cleanup-duplicates``) removes them. This function keeps the
    most complete one for the page, preserving the first occurrence's position.
    """
    kept: list[dict[str, Any]] = []
    index_by_path: dict[str, int] = {}

    for row in rows:
        key = _file_path_identity(row.get("file_path"))
        if not key:
            kept.append(row)
            continue

        existing = index_by_path.get(key)
        if existing is None:
            index_by_path[key] = len(kept)
            kept.append(row)
            continue

        if _track_row_completeness(row) > _track_row_completeness(kept[existing]):
            kept[existing] = row

    return kept


def upsert_track_payload(
    track_payload: dict[str, Any],
) -> bool:
    """Persist a Navidrome track payload via the popularity repository.

    Delegates to ``popularity_repository.save_to_db`` which handles
    schema-aware dynamic upserts and protects popularity/scoring columns
    when ``_navidrome_sync`` is set in the payload.
    """
    from db.repositories.popularity_repository import save_to_db
    return save_to_db(track_payload)

def insert_or_update_track(track_id: str, track_data: dict[str, Any]) -> None:
    """Insert or update a track's popularity/enrichment data.

    Delegates to ``popularity_repository.save_to_db`` which handles
    schema-aware dynamic upserts for all known column names.
    """
    from db.repositories.popularity_repository import save_to_db
    track_data["id"] = track_id
    save_to_db(track_data)


def upsert_tracks_bulk(track_payloads: list[dict[str, Any]]) -> bool:
    """Persist a batch of track payloads in ONE session + commit.

    Delegates to ``popularity_repository.upsert_tracks_bulk``.  The scan
    runner batches each album's per-track writes into a single transaction
    instead of one commit per track.
    """
    from db.repositories.popularity_repository import upsert_tracks_bulk as _bulk
    return _bulk(track_payloads)


class DeferredPersistSink:
    """Thread-safe accumulator for deferred per-track DB payloads.

    The scan runner's per-track workers run in a thread pool; each used to
    open its own session + commit per track (~50k transactions for a full
    library scan).  With batching enabled the workers push their payload into
    this sink instead and the runner flushes the whole album in one
    ``upsert_tracks_bulk`` call.
    """

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self._payloads: list[dict[str, Any]] = []

    def add(self, payload: dict[str, Any]) -> None:
        """Append one deferred track payload (called from worker threads)."""
        with self._lock:
            self._payloads.append(payload)

    def drain(self) -> list[dict[str, Any]]:
        """Return and clear all accumulated payloads (called on the main thread)."""
        with self._lock:
            payloads, self._payloads = self._payloads, []
        return payloads


def get_tracks_by_artist(artist_id: str) -> list[Any]:
    """Return all tracks for an artist_id."""
    with db_session() as session:
        result = session.execute(
            text("SELECT * FROM tracks WHERE artist_id = :artist_id"),
            {"artist_id": artist_id},
        )
        return result.fetchall() or []


def get_top_tracks(limit: int = 10) -> list[Any]:
    """Return top tracks ordered by final_score descending."""
    with db_session() as session:
        result = session.execute(
            text("""
                SELECT title, final_score, stars
                FROM tracks
                ORDER BY final_score DESC NULLS LAST
                LIMIT :limit
            """),
            {"limit": limit},
        )
        return result.fetchall() or []


def get_all_ratings() -> list[dict[str, Any]]:
    """Return all tracks with a non-null star rating > 0.

    Returns:
        List of dicts with ``id`` and ``stars`` keys.
    """
    try:
        with db_session() as session:
            result = session.execute(
                text("SELECT id, stars FROM tracks WHERE stars IS NOT NULL AND stars > 0")
            )
            return [dict(row._mapping) for row in result.fetchall() or []]
    except Exception as exc:
        logger.error("Failed to fetch rated tracks: %s", exc, exc_info=True)
        return []


def get_current_track_rating(track_id: str) -> int:
    """Return current track star rating, or 0 if unavailable."""
    try:
        with db_session() as session:
            result = session.execute(
                text("SELECT stars FROM tracks WHERE id = :id"),
                {"id": track_id},
            )
            row = result.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as exc:
        logger.debug(
            "Failed to get current rating for track %s: %s",
            track_id,
            exc,
        )
    return 0


_DELETE_TRACKS_CHUNK_SIZE = 250


def delete_tracks_by_id(track_ids: Set[str], *, context: str, session: Any | None = None) -> int:
    """Delete tracks by ID.

    Large stale-artist cleanups can hold thousands of ids; one ``DELETE ...
    WHERE id IN (...)`` statement timed out on PostgreSQL and rolled the whole
    cleanup back. Chunking bounds each statement, and on PostgreSQL
    ``FOR UPDATE SKIP LOCKED`` leaves rows held by a concurrent Navidrome
    import for the next pass instead of waiting on them.

    Args:
        track_ids: Set of track IDs to delete.
        context: Description for logging (e.g., artist name).
        session: Optional SQLAlchemy session. If None, opens one per chunk.

    Returns:
        Number of rows ACTUALLY deleted.

    Raises:
        Exception: Re-raised from the driver.  The previous implementation
            swallowed every error, logged it, and returned ``0`` — which the
            scan reported as "nothing to do".  A refused DELETE (constraint
            violation, dropped connection, lock) therefore looked identical to
            a successful no-op and deleted rows stayed in the database.
    """
    ids = list(dict.fromkeys(str(tid) for tid in track_ids or [] if str(tid or "").strip()))
    if not ids:
        return 0

    # Check reference tables BEFORE any DML. Reflecting after the DELETE on the
    # shared SQLite test connection can reset the transaction, and on Postgres
    # we only need the answer once for the whole cleanup.
    _has_playlist_entries = False
    _has_download_queue_track_ref = False
    try:
        from sqlalchemy import inspect as sa_inspect

        with db_session() as _inspect_session:
            _inspector = sa_inspect(_inspect_session.get_bind())
            _has_playlist_entries = bool(_inspector.has_table("playlist_entries"))
            if _inspector.has_table("download_queue"):
                _dq_cols = {
                    str(col.get("name") or "")
                    for col in (_inspector.get_columns("download_queue") or [])
                }
                _has_download_queue_track_ref = "collection_track_id" in _dq_cols
    except Exception:
        pass

    def _cleanup_references(sess: Any, chunk: list[str]) -> None:
        """Drop playlist links and detach queued downloads for deleted tracks."""
        if _has_playlist_entries:
            try:
                with sess.begin_nested():
                    sess.execute(
                        text(
                            "DELETE FROM playlist_entries WHERE track_id IN "
                            f"({', '.join(f':r{i}' for i in range(len(chunk)))})"
                        ),
                        {f"r{i}": tid for i, tid in enumerate(chunk)},
                    )
            except Exception as exc:
                logger.debug("Playlist entry cleanup failed: %s", exc)
        if _has_download_queue_track_ref:
            try:
                with sess.begin_nested():
                    sess.execute(
                        text(
                            "UPDATE download_queue SET collection_track_id = NULL "
                            "WHERE collection_track_id IN "
                            f"({', '.join(f':r{i}' for i in range(len(chunk)))})"
                        ),
                        {f"r{i}": tid for i, tid in enumerate(chunk)},
                    )
            except Exception as exc:
                logger.debug("Queue track reference cleanup failed: %s", exc)

    def _delete_chunk(sess: Any, chunk: list[str]) -> int:
        placeholders = ", ".join([f":id_{i}" for i in range(len(chunk))])
        params = {f"id_{i}": tid for i, tid in enumerate(chunk)}
        is_postgres = False
        get_bind = getattr(sess, "get_bind", None)
        if callable(get_bind):
            try:
                is_postgres = sess.get_bind().dialect.name == "postgresql"
            except Exception:
                is_postgres = False
        if is_postgres:
            statement = text(
                f"WITH locked AS ("
                f"  SELECT id FROM tracks WHERE id IN ({placeholders}) "
                f"  FOR UPDATE SKIP LOCKED"
                f") DELETE FROM tracks WHERE id IN (SELECT id FROM locked)"
            )
        else:
            statement = text(f"DELETE FROM tracks WHERE id IN ({placeholders})")
        result = sess.execute(statement, params)
        # Report the real row count: a DELETE that matched nothing must not be
        # counted as a successful removal of len(chunk) tracks.
        try:
            deleted_count = int(result.rowcount or 0)
        except Exception:
            deleted_count = len(chunk)
        if deleted_count:
            _cleanup_references(sess, chunk)
        return deleted_count

    deleted = 0
    step = max(1, int(_DELETE_TRACKS_CHUNK_SIZE))
    if session is not None:
        for start in range(0, len(ids), step):
            deleted += _delete_chunk(session, ids[start:start + step])
    else:
        for start in range(0, len(ids), step):
            with db_session() as sess:
                deleted += _delete_chunk(sess, ids[start:start + step])

    _expected = len(ids)
    if deleted < _expected:
        logger.warning(
            "delete_tracks_by_id removed fewer rows than requested for %s: "
            "requested=%s deleted=%s (rows were already gone, locked, or the ids do not match)",
            context,
            _expected,
            deleted,
        )
    return deleted

# db/repositories/tracks.py
def update_track_single_status(
    track_id: str,
    is_single: bool,
    confidence: Any,
    extra: dict[str, Any] | None = None,
) -> None:
    """[COMPLIANT] Persist single-detection results for a track.

    ``confidence`` is a string label (``'high'``/``'medium'``/``'low'``/
    ``'user'``) matching what the star-rating stage and templates compare
    against. Numeric confidence values are also accepted and mapped here.

    ``extra`` carries the SPEC §12 dimensions (identity/campaign confidence,
    timing/class, match type, release date). Only known columns are written.
    """
    if not track_id:
        return
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        if confidence >= 0.9:
            confidence = "high"
        elif confidence >= 0.5:
            confidence = "medium"
        else:
            confidence = "low"
    fields: dict[str, Any] = {
        "is_single": is_single,
        "single_confidence": confidence,
    }
    allowed = {
        "single_identity_confidence",
        "single_campaign_confidence",
        "single_timing_class",
        "single_confidence_class",
        "single_match_type",
        "single_release_date",
    }
    for key, value in (extra or {}).items():
        if key in allowed:
            fields[key] = value
    assignments = ", ".join(f"{column} = :{column}" for column in fields)
    params = dict(fields)
    params["id"] = track_id
    with db_session() as session:
        session.execute(
            text(f"UPDATE tracks SET {assignments} WHERE id = :id"),
            params,
        )

def clear_disc_number(artist, album, force_clear=False):
        with db_session() as session:

            # ------------------------------------------------------------------
            # Safety check (multi-disc detection)
            # ------------------------------------------------------------------
            result = session.execute(
                text("""
                    SELECT
                        COUNT(DISTINCT CASE
                            WHEN disc_number IS NOT NULL
                            AND TRIM(CAST(disc_number AS TEXT)) != ''
                            AND CAST(disc_number AS TEXT) != '0'
                            THEN CAST(disc_number AS TEXT)
                        END),
                        MAX(CASE
                            WHEN disc_number IS NOT NULL
                            AND TRIM(CAST(disc_number AS TEXT)) != ''
                            AND CAST(disc_number AS TEXT) != '0'
                            THEN CAST(disc_number AS TEXT)
                        END)
                    FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                    AND album = :album
                """),
                {"artist": artist, "album": album},
            )
            row = result.fetchone() or (0, None)

            distinct_disc_values = int(row[0] or 0)
            max_disc_value = str(row[1] or "").strip()

            likely_multi_disc = (
                distinct_disc_values > 1 or
                (max_disc_value.isdigit() and int(max_disc_value) > 1)
            )

            if likely_multi_disc and not force_clear:
                return {
                    "success": False,
                    "needs_manual_review": True,
                    "distinct_disc_values": distinct_disc_values,
                    "max_disc_value": max_disc_value or None,
                }, 409

            # ------------------------------------------------------------------
            # Fetch affected rows BEFORE update
            # ------------------------------------------------------------------
            result = session.execute(
                text("""
                    SELECT id, file_path
                    FROM tracks
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                    AND album = :album
                    AND disc_number IS NOT NULL
                    AND TRIM(CAST(disc_number AS TEXT)) != ''
                    AND CAST(disc_number AS TEXT) != '0'
                """),
                {"artist": artist, "album": album},
            )
            rows = result.fetchall() or []

            if not rows:
                return {
                    "success": True,
                    "cleared": 0,
                    "message": "No tracks found with disc_number"
                }, 200

            affected = [
                {"id": r[0], "file_path": r[1]} for r in rows
            ]

            # ------------------------------------------------------------------
            # Clear DB values
            # ------------------------------------------------------------------
            result = session.execute(
                text("""
                    UPDATE tracks
                    SET disc_number = NULL
                    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
                    AND album = :album
                    AND disc_number IS NOT NULL
                    AND TRIM(CAST(disc_number AS TEXT)) != ''
                    AND CAST(disc_number AS TEXT) != '0'
                """),
                {"artist": artist, "album": album},
            )
            cleared_count = result.rowcount

        # ✅ Outside DB context → handle file updates
        files_updated = 0

        try:
            for row in affected:
                path = row["file_path"]
                if path and os.path.exists(path):
                    try:
                        update_file_tags(path, {"disc_number": None})
                        files_updated += 1
                    
                    except Exception:
                        logger.debug(
                            "Failed updating tags for %s",
                            path,
                        )
        except Exception:
            pass

        return {
            "success": True,
            "cleared": cleared_count,
            "files_updated": files_updated,
        }, 200
    
# ---------------------------------------------------------------------------
# Merged:
#   find_track_in_collection()
#   find_library_track()
# ---------------------------------------------------------------------------


#: Match the caller's artist against EITHER credit column.
#:
#: A Various Artists compilation stores "Various Artists" in ``album_artist``
#: and the performer in ``artist`` (e.g. artist="Coldplay",
#: album_artist="Various Artists"). Queue rows and playlist imports carry the
#: PERFORMER, so a ``COALESCE(album_artist, artist)``-only lookup made every VA
#: track invisible: it was reported missing, re-queued and re-downloaded even
#: though the track was already in the library. Matching either column keeps
#: ordinary albums working (both columns hold the same artist) and lets a track
#: match across a DIFFERENT album — the album is a preference, not identity.
_ARTIST_CREDIT_MATCH_SQL = """
    (
        LOWER(COALESCE(NULLIF(artist, ''), album_artist)) = :artist
        OR LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = :artist
    )
"""


def _normalized_artist_like_pattern(artist_norm: str) -> str | None:
    tokens = re.findall(r"[^\W_]+", str(artist_norm or ""))
    if not tokens:
        return None
    return "%" + "%".join(tokens) + "%"


def _row_matches_normalized_artist(row: dict[str, Any], artist_norm: str) -> bool:
    for field in ("artist", "album_artist"):
        value = str(row.get(field) or "").strip()
        if value and normalize_artist(value) == artist_norm:
            return True
    return False


def _best_library_candidate(
    candidates: list[Any],
    *,
    raw_title_cf: str,
    title_norm: str,
    album_norm: str | None,
    strict_album: bool,
) -> Any | None:
    try:
        from rapidfuzz import fuzz as _fz  # type: ignore[import-untyped]
    except ImportError:
        _fz = None

    best_row = None
    best_rank: tuple[int, int, int, float] | None = None
    for cand in candidates:
        mapping = cand._mapping if hasattr(cand, "_mapping") else cand
        cand_title_raw = str(mapping.get("title") or "")
        cand_title_norm = normalize_title_for_lookup(cand_title_raw)
        if not cand_title_norm:
            continue
        exact_norm = cand_title_norm == title_norm
        if exact_norm:
            score = 1.0
        elif _fz is not None:
            score = _fz.token_set_ratio(title_norm, cand_title_norm) / 100.0
        else:
            continue
        if score < 0.92:
            continue
        album_hit = bool(
            strict_album
            and album_norm
            and normalize_album(str(mapping.get("album") or "")) == album_norm
        )
        raw_exact = cand_title_raw.strip().casefold() == raw_title_cf
        rank = (
            1 if album_hit else 0,
            1 if raw_exact else 0,
            1 if exact_norm else 0,
            score,
        )
        if best_rank is None or rank > best_rank:
            best_row = cand
            best_rank = rank
    return best_row


def find_library_track(
    *,
    artist: str,
    title: str,
    album: str | None = None,
    strict_album: bool = True,
) -> dict[str, Any] | None:
    """
    Find an existing track in the local collection.

    Matching strategy:

    1. Artist + Title + Album (if strict_album=True)
    2. Artist + Title (fallback)
    3. Fuzzy Title with the same artist (>= 0.92)

    "Artist" matches EITHER credit column. A Various Artists compilation stores
    the performer in ``artist`` and "Various Artists" in ``album_artist``, so a
    ``COALESCE(album_artist, artist)``-only lookup never found it — the track
    was reported missing and re-downloaded. The album is a PREFERENCE: steps 2
    and 3 find the same performer + title on another release.

    Returns:
        Track row dictionary if found.
        None if not found.
    """

    if not artist or not title:
        return None

    artist_norm = normalize_artist(
        artist
    )

    title_norm = normalize_title_for_lookup(
        title
    )

    album_norm = (
        normalize_album(album)
        if album
        else None
    )

    try:
        with db_session() as session:

            # ---------------------------------------------------------
            # PASS 1
            # Artist + Title + Album
            # ---------------------------------------------------------

            if strict_album and album_norm:

                result = session.execute(
                    text(f"""
                        SELECT *
                        FROM tracks
                        WHERE {_ARTIST_CREDIT_MATCH_SQL}
                          AND LOWER(title) = :title
                          AND LOWER(
                                COALESCE(album, '')
                          ) = :album
                          AND file_path IS NOT NULL
                          AND file_path NOT LIKE '__queued_for_download__%%'
                        LIMIT 1
                    """),
                    {
                        "artist": artist_norm,
                        "title": title_norm,
                        "album": album_norm,
                    },
                )

                row = result.fetchone()

                if row:
                    return dict(row._mapping)

            # ---------------------------------------------------------
            # PASS 2
            # Artist + Title fallback
            # ---------------------------------------------------------

            result = session.execute(
                text(f"""
                    SELECT *
                    FROM tracks
                    WHERE {_ARTIST_CREDIT_MATCH_SQL}
                      AND LOWER(title) = :title
                      AND file_path IS NOT NULL
                      AND file_path NOT LIKE '__queued_for_download__%%'
                    LIMIT 1
                """),
                {
                    "artist": artist_norm,
                    "title": title_norm,
                },
            )

            row = result.fetchone()

            if row:
                return dict(row._mapping)

            # ---------------------------------------------------------
            # PASS 3
            # Normalized / fuzzy title fallback within the same artist
            # ---------------------------------------------------------
            raw_title_cf = str(title or "").strip().casefold()
            try:
                result = session.execute(
                    text(f"""
                        SELECT *
                        FROM tracks
                        WHERE {_ARTIST_CREDIT_MATCH_SQL}
                          AND file_path IS NOT NULL
                          AND file_path NOT LIKE '__queued_for_download__%%'
                        LIMIT 500
                    """),
                    {"artist": artist_norm},
                )
                candidates = result.fetchall() or []
            except Exception:
                candidates = []
            best_row = _best_library_candidate(
                candidates,
                raw_title_cf=raw_title_cf,
                title_norm=title_norm,
                album_norm=album_norm,
                strict_album=strict_album,
            )
            if best_row is not None:
                return dict(best_row._mapping)

            pattern = _normalized_artist_like_pattern(artist_norm)
            if pattern:
                try:
                    result = session.execute(
                        text("""
                            SELECT *
                            FROM tracks
                            WHERE (
                                LOWER(COALESCE(NULLIF(artist, ''), album_artist)) LIKE :pattern
                                OR LOWER(COALESCE(NULLIF(album_artist, ''), artist)) LIKE :pattern
                            )
                              AND file_path IS NOT NULL
                              AND file_path NOT LIKE '__queued_for_download__%%'
                            LIMIT 2000
                        """),
                        {"pattern": pattern},
                    )
                    normalized_candidates = [
                        row
                        for row in (result.fetchall() or [])
                        if _row_matches_normalized_artist(
                            dict(row._mapping), artist_norm
                        )
                    ]
                except Exception:
                    normalized_candidates = []
                best_row = _best_library_candidate(
                    normalized_candidates,
                    raw_title_cf=raw_title_cf,
                    title_norm=title_norm,
                    album_norm=album_norm,
                    strict_album=strict_album,
                )
                if best_row is not None:
                    return dict(best_row._mapping)

    except Exception as exc:
        logger.error(
            "[find_library_track] %s",
            exc,
        )

    return None

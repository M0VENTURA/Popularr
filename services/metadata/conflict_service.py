"""
Metadata conflict detection and resolution service (Shadow Table Pattern).

Provides a "gatekeeper" that prevents background scans from silently
overwriting curated local metadata.  When an external provider (MusicBrainz,
Last.fm, etc.) reports a value that differs from the local canonical value
for a protected field, the conflict is recorded in the ``metadata_conflicts``
shadow table instead of being applied automatically.
"""

from __future__ import annotations

from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session

logger = structlog.get_logger(__name__)


def _conflicts_table_available() -> bool:
    """True when the ``metadata_conflicts`` table exists."""
    try:
        from db.schema_helpers import table_exists
        with db_session() as session:
            return bool(table_exists(session, "metadata_conflicts"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Protected fields — never auto-overwrite by an external provider
# ---------------------------------------------------------------------------

PROTECTED_FIELDS: frozenset[str] = frozenset({
    "genre",
    "genres",
    "manual_genres",
    "year",
    "release_year",
    "album",
    "album_artist",
    "artist",
    "title",
    "track_number",
    "disc_number",
    "mood",
    "mbid",
    "musicbrainz_album_mbid",
    "musicbrainz_artistid",
    "musicbrainz_albumartistid",
    "musicbrainz_releasegroupid",
    "musicbrainz_albumtype",    # ADDED: Protect album type
    "spotify_album_type",       # ADDED: Protect extended album type
    "releasetype",              # ADDED: Protect base release type
})

# Fields that are safe to auto-update without human review
SAFE_FIELDS: frozenset[str] = frozenset({
    "last_scanned",
    "spotify_score",
    "lastfm_score",
    "listenbrainz_score",
    "age_score",
    "final_score",
    "stars",
    "popularity",
    "popularity_frozen",
    "is_single",
    "single_confidence",
    "duration",
    "file_path",
})

RESOLVABLE_FIELDS: frozenset[str] = PROTECTED_FIELDS | SAFE_FIELDS


# ---------------------------------------------------------------------------
# Gatekeeper
# ---------------------------------------------------------------------------

def _same_value(field: str, local_value: Any, remote_value: Any) -> bool:
    """True when the two values differ only in typography, not in meaning.

    MusicBrainz routinely writes U+2010/U+2011/U+2013 where a file has an ASCII
    hyphen (reported: "So Long, Good-Bye" vs "So Long, Good‐Bye"), and smart
    quotes where a tag has straight ones. A raw string compare turned every one
    of those into a permanent correction. Title uses the shared review rule;
    other fields fold Unicode punctuation, case and whitespace only, so a real
    album/artist difference is still a conflict.
    """
    local_text = str(local_value or "")
    remote_text = str(remote_value or "")
    if local_text == remote_text:
        return True
    try:
        from helpers.normalization_service import (
            normalize_unicode_punctuation,
            titles_match_for_review,
        )

        if str(field or "").casefold() == "title":
            return bool(titles_match_for_review(local_text, remote_text))
        left = " ".join(normalize_unicode_punctuation(local_text).casefold().split())
        right = " ".join(normalize_unicode_punctuation(remote_text).casefold().split())
        return left == right
    except Exception:
        return False


def _detect_conflict_rows(
    track_id: str,
    provider: str,
    local_data: dict[str, Any],
    remote_data: dict[str, Any],
    *,
    artist_name: str | None = None,
    album_name: str | None = None,
    track_title: str | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    conflicts: list[dict[str, Any]] = []
    safe_updates: list[str] = []
    blocked_fields: list[str] = []

    for field, remote_value in remote_data.items():
        if remote_value is None:
            continue

        local_value = local_data.get(field)

        if _same_value(field, local_value, remote_value):
            continue

        if not local_value or str(local_value).strip() == "":
            safe_updates.append(field)
            continue

        if field in PROTECTED_FIELDS:
            conflicts.append({
                "track_id": track_id,
                "provider": provider,
                "field_name": field,
                "local_value": str(local_value),
                "remote_value": str(remote_value),
                "artist_name": artist_name or "",
                "album_name": album_name or "",
                "track_title": track_title or "",
            })
            blocked_fields.append(field)
        elif field not in SAFE_FIELDS:
            conflicts.append({
                "track_id": track_id,
                "provider": provider,
                "field_name": field,
                "local_value": str(local_value),
                "remote_value": str(remote_value),
                "artist_name": artist_name or "",
                "album_name": album_name or "",
                "track_title": track_title or "",
            })
            blocked_fields.append(field)
        else:
            safe_updates.append(field)
    return conflicts, safe_updates, blocked_fields


def detect_and_record_conflicts(
    track_id: str,
    provider: str,
    local_data: dict[str, Any],
    remote_data: dict[str, Any],
    *,
    artist_name: str | None = None,
    album_name: str | None = None,
    track_title: str | None = None,
    session: Any | None = None,
) -> dict[str, Any]:
    """Compare incoming provider data against local values and record conflicts."""
    conflicts, safe_updates, blocked_fields = _detect_conflict_rows(
        track_id,
        provider,
        local_data,
        remote_data,
        artist_name=artist_name,
        album_name=album_name,
        track_title=track_title,
    )

    recorded = 0
    if conflicts:
        recorded = _insert_conflicts_batch(conflicts, session=session)

    return {
        "conflicts_recorded": recorded,
        "safe_updates": safe_updates,
        "blocked_fields": blocked_fields,
    }


def build_conflict_rows(
    track_id: str,
    provider: str,
    local_data: dict[str, Any],
    remote_data: dict[str, Any],
    *,
    artist_name: str | None = None,
    album_name: str | None = None,
    track_title: str | None = None,
) -> list[dict[str, Any]]:
    """Pure conflict build (no DB write) for callers batching one transaction."""
    conflicts, _safe, _blocked = _detect_conflict_rows(
        track_id,
        provider,
        local_data,
        remote_data,
        artist_name=artist_name,
        album_name=album_name,
        track_title=track_title,
    )
    return conflicts


def record_conflict_rows(
    conflicts: list[dict[str, Any]], *, session: Any | None = None
) -> int:
    """Insert pre-built conflict rows, optionally into the caller's session."""
    return _insert_conflicts_batch(conflicts, session=session)


def _insert_conflicts_batch(
    conflicts: list[dict[str, Any]], *, session: Any | None = None
) -> int:
    """Upsert conflicts into the shadow table."""
    if not conflicts:
        return 0

    _INSERT_SQL = text("""
                        INSERT INTO metadata_conflicts
                            (track_id, provider, field_name,
                             local_value, remote_value,
                             artist_name, album_name, track_title,
                             status, created_at)
                        VALUES
                            (:track_id, :provider, :field_name,
                             :local_value, :remote_value,
                             :artist_name, :album_name, :track_title,
                             'pending', CURRENT_TIMESTAMP)
                        ON CONFLICT (track_id, provider, field_name)
                        DO UPDATE SET
                            remote_value = EXCLUDED.remote_value,
                            local_value = EXCLUDED.local_value
                        WHERE metadata_conflicts.status = 'pending'
                    """)

    def _write(active: Any) -> int:
        count = 0
        for c in conflicts:
            try:
                params = {
                    "track_id": c["track_id"],
                    "provider": c["provider"],
                    "field_name": c["field_name"],
                    "local_value": c["local_value"],
                    "remote_value": c["remote_value"],
                    "artist_name": c.get("artist_name", ""),
                    "album_name": c.get("album_name", ""),
                    "track_title": c.get("track_title", ""),
                }
                if session is not None:
                    # Savepoint so a missing/refused conflict statement cannot
                    # poison the caller's outer transaction.
                    with active.begin_nested():
                        active.execute(_INSERT_SQL, params)
                else:
                    active.execute(_INSERT_SQL, params)
                count += 1
            except Exception as exc:
                logger.warning(
                    "Failed to record conflict",
                    track_id=c.get("track_id"), field=c.get("field_name"), error=str(exc),
                )
        return count

    if session is not None:
        return _write(session)
    with db_session() as active:
        return _write(active)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def fetch_pending_conflicts(
    *,
    limit: int = 100,
    offset: int = 0,
    provider: str | None = None,
    artist: str | None = None,
) -> list[dict[str, Any]]:
    """Return unresolved conflicts, newest first."""
    if not _conflicts_table_available():
        return []
    clauses: list[str] = ["status = 'pending'"]
    params: dict[str, Any] = {"limit": limit, "offset": offset}

    if provider:
        clauses.append("provider = :provider")
        params["provider"] = provider
    if artist:
        clauses.append("artist_name ILIKE :artist")
        params["artist"] = f"%{artist}%"

    where = " AND ".join(clauses)

    with db_session() as session:
        result = session.execute(
            text(f"""
                SELECT id, track_id, provider, field_name,
                       local_value, remote_value,
                       artist_name, album_name, track_title,
                       status, created_at
                FROM metadata_conflicts
                WHERE {where}
                ORDER BY created_at DESC
                LIMIT :limit OFFSET :offset
            """),
            params,
        )
        return [dict(row._mapping) for row in result.fetchall() or []]


def count_pending_conflicts(
    provider: str | None = None,
    artist: str | None = None,
) -> int:
    """Return the number of unresolved conflicts."""
    if not _conflicts_table_available():
        return 0
    clauses: list[str] = ["status = 'pending'"]
    params: dict[str, Any] = {}

    if provider:
        clauses.append("provider = :provider")
        params["provider"] = provider
    if artist:
        clauses.append("artist_name ILIKE :artist")
        params["artist"] = f"%{artist}%"

    where = " AND ".join(clauses)

    with db_session() as session:
        result = session.execute(
            text(f"SELECT COUNT(*) FROM metadata_conflicts WHERE {where}"),
            params,
        )
        row = result.fetchone()
        return int(row[0]) if row else 0


def get_conflict_stats() -> dict[str, Any]:
    """Return aggregate stats about pending conflicts for the corrections page."""
    if not _conflicts_table_available():
        return {"total_pending": 0, "by_provider": [], "by_field": []}
    with db_session() as session:
        total = session.execute(
            text("SELECT COUNT(*) FROM metadata_conflicts WHERE status = 'pending'")
        ).scalar() or 0

        by_provider = session.execute(
            text("""
                SELECT provider, COUNT(*)
                FROM metadata_conflicts
                WHERE status = 'pending'
                GROUP BY provider
                ORDER BY COUNT(*) DESC
            """)
        ).fetchall() or []

        by_field = session.execute(
            text("""
                SELECT field_name, COUNT(*)
                FROM metadata_conflicts
                WHERE status = 'pending'
                GROUP BY field_name
                ORDER BY COUNT(*) DESC
            """)
        ).fetchall() or []

    return {
        "total_pending": int(total),
        "by_provider": [dict(row._mapping) for row in by_provider],
        "by_field": [dict(row._mapping) for row in by_field],
    }


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

def resolve_conflict(
    conflict_id: int,
    *,
    accepted_value: str | None = None,
    resolved_by: str = "webui",
) -> dict[str, Any]:
    """Mark a single conflict as resolved and optionally apply the accepted value."""
    with db_session() as session:
        result = session.execute(
            text("SELECT * FROM metadata_conflicts WHERE id = :id"),
            {"id": conflict_id},
        )
        row = result.fetchone()
        if not row:
            return {"success": False, "error": "Conflict not found"}

        conflict = dict(row._mapping)

        if accepted_value is not None:
            field = conflict["field_name"]
            if field not in RESOLVABLE_FIELDS:
                return {"success": False, "error": f"Field '{field}' is not resolvable"}
            session.execute(
                text(f"UPDATE tracks SET {field} = :value WHERE id = :track_id"),
                {"value": accepted_value, "track_id": conflict["track_id"]},
            )

        session.execute(
            text("""
                UPDATE metadata_conflicts
                SET status = 'resolved',
                    resolved_at = CURRENT_TIMESTAMP,
                    resolved_by = :resolved_by
                WHERE id = :id
            """),
            {"id": conflict_id, "resolved_by": resolved_by},
        )

    return {
        "success": True,
        "conflict_id": conflict_id,
        "track_id": conflict["track_id"],
        "field": conflict["field_name"],
        "applied_value": accepted_value,
    }


def resolve_conflicts_batch(
    track_id: str,
    resolutions: dict[str, str],
    *,
    resolved_by: str = "webui",
) -> dict[str, Any]:
    """Resolve all pending conflicts for a track by applying user-chosen values."""
    updated_fields: list[str] = []
    resolved_count = 0

    with db_session() as session:
        for field, accepted_value in resolutions.items():
            if not field or field not in RESOLVABLE_FIELDS:
                continue

            session.execute(
                text(f"UPDATE tracks SET {field} = :value WHERE id = :track_id"),
                {"value": accepted_value, "track_id": track_id},
            )

            result = session.execute(
                text("""
                    UPDATE metadata_conflicts
                    SET status = 'resolved',
                        resolved_at = CURRENT_TIMESTAMP,
                        resolved_by = :resolved_by
                    WHERE track_id = :track_id
                      AND field_name = :field
                      AND status = 'pending'
                    RETURNING id
                """),
                {
                    "track_id": track_id,
                    "field": field,
                    "resolved_by": resolved_by,
                },
            )
            resolved_count += result.rowcount or 0
            updated_fields.append(field)

    return {
        "success": True,
        "resolved_count": resolved_count,
        "updated_fields": updated_fields,
    }


def ignore_conflict(conflict_id: int, *, resolved_by: str = "webui") -> dict[str, Any]:
    """Mark a conflict as ignored (keep local value, don't apply remote)."""
    with db_session() as session:
        session.execute(
            text("""
                UPDATE metadata_conflicts
                SET status = 'ignored',
                    resolved_at = CURRENT_TIMESTAMP,
                    resolved_by = :resolved_by
                WHERE id = :id
            """),
            {"id": conflict_id, "resolved_by": resolved_by},
        )
    return {"success": True, "conflict_id": conflict_id, "status": "ignored"}

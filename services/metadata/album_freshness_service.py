"""Compare an album's database freshness with its physical files' mtimes.

WHY
---
A non-forced scan can skip an album whose DB rows look complete even when a
file was edited/replaced outside Popularr — the skip gate looks at stored values,
not the files. And a forced rescan re-queries MusicBrainz even when nothing on
disk has changed since the last completed scan, which is wasted work during an
outage.

This module answers ONE question for both flows:

    "Is the newest file mtime later than the newest database stamp for this
     album?"

The database reference is the newest of:
  * ``album_scan_state.last_scanned_at`` (the last COMPLETED scan), and
  * the per-track stamps that record the DB's last contact with the file:
    ``file_tags_synced_at``, ``navidrome_imported_at``,
    ``local_tags_written_at`` and ``recording_mbid_checked_at``.

A 2-second tolerance absorbs filesystem timestamp granularity (a file written
immediately BEFORE the DB stamp is not "changed").

⚠️ MTIME IS A HINT, NOT A HASH. A copy/restore can preserve an old mtime, and a
metadata-only edit updates it (which is what we want). It is deliberately cheap:
no file is hashed, so this stays usable per album during a scan.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session

logger = structlog.get_logger(__name__)

#: Allowance for filesystem timestamp granularity / clock skew.
_TOLERANCE = timedelta(seconds=2)

#: Per-track columns that record when the DB last touched this file.
_STAMP_FIELDS = (
    "file_tags_synced_at",
    "navidrome_imported_at",
    "local_tags_written_at",
    "recording_mbid_checked_at",
)


def _as_datetime(value: Any) -> datetime | None:
    """A naive UTC datetime from a DB value, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    return value.replace(tzinfo=timezone.utc).isoformat()


def _resolve_file(path: Any) -> str:
    """An existing absolute path for a stored ``file_path``, or ``""``."""
    text_path = str(path or "").strip()
    if not text_path:
        return ""
    if os.path.isfile(text_path):
        return text_path
    try:
        from services.metadata.tag_file_service import resolve_music_file_path

        resolved = resolve_music_file_path(text_path)
        if resolved and os.path.isfile(resolved):
            return resolved
    except Exception:
        pass
    return text_path if os.path.isfile(text_path) else ""


def _newest_mtime(paths: list[Any]) -> tuple[datetime | None, int, int]:
    """(newest mtime, files checked, files missing/unreadable)."""
    newest: datetime | None = None
    checked = 0
    missing = 0
    for path in paths or []:
        resolved = _resolve_file(path)
        if not resolved:
            missing += 1
            continue
        try:
            mtime = datetime.utcfromtimestamp(os.path.getmtime(resolved))
        except OSError:
            missing += 1
            continue
        checked += 1
        if newest is None or mtime > newest:
            newest = mtime
    return newest, checked, missing


def _newest_stamp(values: list[Any]) -> datetime | None:
    stamps = [dt for dt in (_as_datetime(v) for v in values) if dt is not None]
    return max(stamps) if stamps else None


def _album_scan_reference(artist: str, album: str) -> datetime | None:
    """The newest COMPLETED scan time for this album, across scan types."""
    try:
        from services.scanning.scan_history_service import album_scan_state

        state = album_scan_state()
    except Exception:
        return None
    if not state:
        return None
    artist_key = str(artist or "").strip().casefold()
    album_key = str(album or "").strip().casefold()
    whens = [
        when
        for (scan_type, a_key, al_key), when in state.items()
        if a_key == artist_key and al_key == album_key and when is not None
    ]
    return max(whens) if whens else None


def _album_rows(artist: str, album: str) -> list[dict[str, Any]]:
    with db_session() as session:
        rows = session.execute(
            text(
                "SELECT file_path, file_tags_synced_at, navidrome_imported_at, "
                "       local_tags_written_at, recording_mbid_checked_at "
                "FROM tracks "
                "WHERE LOWER(TRIM(COALESCE(NULLIF(TRIM(album_artist), ''), "
                "                            TRIM(artist)))) = LOWER(:artist) "
                "  AND LOWER(TRIM(COALESCE(album, ''))) = LOWER(:album)"
            ),
            {"artist": artist, "album": album},
        ).mappings().all()
    return [dict(row) for row in rows]


def album_freshness(artist: str, album: str) -> dict[str, Any]:
    """The database timestamp, newest file mtime, and whether files changed.

    Never raises: a failure returns ``files_changed: False`` with an ``error``,
    so a caller can fail open and let the scan proceed.
    """
    result: dict[str, Any] = {
        "artist": artist,
        "album": album,
        "db_last_updated": "",
        "newest_file_mtime": "",
        "files_checked": 0,
        "files_missing": 0,
        "files_changed": False,
        "tolerance_seconds": int(_TOLERANCE.total_seconds()),
    }
    try:
        rows = _album_rows(artist, album)
        db_ref = _newest_stamp(
            [row.get(field) for row in rows for field in _STAMP_FIELDS]
        )
        scan_ref = _album_scan_reference(artist, album)
        if scan_ref is not None:
            db_ref = scan_ref if db_ref is None else max(db_ref, scan_ref)

        newest, checked, missing = _newest_mtime(
            [row.get("file_path") for row in rows]
        )
        result.update(
            {
                "db_last_updated": _iso(db_ref),
                "newest_file_mtime": _iso(newest),
                "files_checked": checked,
                "files_missing": missing,
                # No readable file → nothing to compare → do NOT treat as changed.
                # A file newer than every DB stamp (or no DB stamp at all) is a
                # change the DB does not know about.
                "files_changed": bool(
                    newest is not None and (db_ref is None or newest > db_ref + _TOLERANCE)
                ),
            }
        )
    except Exception as exc:
        logger.debug("Album freshness check failed", artist=artist, album=album, error=str(exc))
        result["error"] = str(exc)
    return result


def album_files_changed_since_scan(
    tracks: list[dict[str, Any]],
    *,
    artist: str = "",
    album: str = "",
) -> tuple[bool, dict[str, Any]]:
    """Has any file changed since the DB last recorded it?

    Used by the scan's skip gate: when the file is newer than every per-track
    stamp (and the last completed scan), the album must not be skipped even
    though its DB rows look complete — the change happened outside Popularr.

    Returns ``(changed, detail)``. A missing/unreadable file, or no DB stamp to
    compare against, is NOT treated as a change (fail safe: keep the normal skip
    behaviour rather than forcing every album forever).
    """
    detail: dict[str, Any] = {
        "reason": "",
        "db_last_updated": "",
        "newest_file_mtime": "",
        "files_checked": 0,
        "files_missing": 0,
    }
    db_ref = _newest_stamp(
        [track.get(field) for track in (tracks or []) for field in _STAMP_FIELDS]
    )
    if db_ref is None and artist and album:
        db_ref = _album_scan_reference(artist, album)
    newest, checked, missing = _newest_mtime(
        [track.get("file_path") for track in (tracks or [])]
    )
    detail.update(
        {
            "db_last_updated": _iso(db_ref),
            "newest_file_mtime": _iso(newest),
            "files_checked": checked,
            "files_missing": missing,
        }
    )
    if newest is None:
        detail["reason"] = "no readable files"
        return False, detail
    if db_ref is None:
        detail["reason"] = "no database timestamp"
        return False, detail
    if newest > db_ref + _TOLERANCE:
        detail["reason"] = "newest file is newer than the last database update"
        return True, detail
    return False, detail

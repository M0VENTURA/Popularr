"""Finish album-save file writes whose background phase was lost to a crash.

The album save's DB phase commits, then its file-tag phase runs as an in-process
background task (``album_file_sync_service``). If the process dies before that
task finishes, the rows stay ``metadata_dirty_for_navidrome`` and nothing
re-enqueues them — the pending badge never clears and Navidrome keeps the old
tags.

This module runs ONCE on the leader after boot: it groups still-dirty albums,
rewrites their file tags from the stored (authoritative) values, clears the
dirty flag, and requests a rescan. It is bounded by an album cap and a time
budget so one startup can never rewrite an unbounded library.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session

logger = structlog.get_logger(__name__)

_STARTED = False
_START_LOCK = threading.Lock()


def _enabled() -> bool:
    try:
        from helpers.config_helpers import get_config

        value = (get_config() or {}).get("album_save", {}).get(
            "reconcile_pending_file_writes", True
        )
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    except Exception:
        return True


def _dirty_albums(limit: int) -> list[tuple[str, str]]:
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT COALESCE(NULLIF(album_artist, ''), artist) AS a, "
                    "album, MAX(local_tags_written_at) AS newest "
                    "FROM tracks "
                    "WHERE COALESCE(metadata_dirty_for_navidrome, FALSE) = TRUE "
                    "AND COALESCE(local_tags_written_at, '') <> '' "
                    "AND COALESCE(album, '') <> '' "
                    "GROUP BY 1, 2 ORDER BY newest DESC LIMIT :lim"
                ),
                {"lim": int(limit)},
            ).fetchall() or []
    except Exception as exc:
        logger.debug("Pending file-write reconciliation query failed", error=str(exc))
        return []
    out: list[tuple[str, str]] = []
    for row in rows:
        mapping = getattr(row, "_mapping", None) or {}
        artist = str(mapping.get("a") if mapping else row[0] or "")
        album = str(mapping.get("album") if mapping else row[1] or "")
        if artist and album:
            out.append((artist, album))
    return out


def _album_rows(artist: str, album: str) -> list[dict[str, Any]]:
    with db_session() as session:
        rows = session.execute(
            text(
                "SELECT * FROM tracks "
                "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :a "
                "AND album = :al"
            ),
            {"a": artist, "al": album},
        ).mappings().all()
    return [dict(row) for row in rows]


def reconcile_pending_file_writes(
    *,
    max_albums: int = 50,
    time_budget_seconds: float = 600.0,
) -> dict[str, int]:
    """Rewrite file tags for albums left dirty by a crash. Blocking."""
    from services.albums.album_save_file_phase import _write_album_track_file_tags
    from services.metadata.album_file_sync_service import album_file_sync_enqueued
    from services.scanning.reconciliation import confirm_local_writes

    started = time.monotonic()
    stats = {"albums": 0, "tracks": 0, "written": 0, "failed": 0, "cleared": 0}

    for artist, album in _dirty_albums(max_albums):
        if time.monotonic() - started >= time_budget_seconds:
            logger.info(
                "Pending file-write reconciliation hit its time budget",
                albums=stats["albums"],
            )
            break
        if album_file_sync_enqueued(artist, album):
            # A live album-save worker owns it; do not race the same files.
            continue
        try:
            rows = _album_rows(artist, album)
        except Exception as exc:
            logger.debug(
                "Pending file-write reconciliation could not load album",
                artist=artist, album=album, error=str(exc),
            )
            continue
        dirty = [
            row for row in rows
            if bool(row.get("metadata_dirty_for_navidrome"))
            and str(row.get("file_path") or "").strip()
        ]
        if not dirty:
            continue
        try:
            _discs = [int(row.get("disc_number") or 0) for row in rows]
            strip_disc_numbers = max(_discs or [0]) <= 1
        except (TypeError, ValueError):
            strip_disc_numbers = False

        written_ids: list[str] = []
        for row in dirty:
            track_id = str(row.get("id") or "")
            if not track_id:
                continue
            try:
                ok, _path = _write_album_track_file_tags(
                    track_id, row, row, strip_disc_numbers=strip_disc_numbers
                )
            except Exception as exc:
                logger.debug(
                    "Pending file write failed",
                    track_id=track_id, error=str(exc),
                )
                ok = False
            stats["tracks"] += 1
            if ok:
                written_ids.append(track_id)
                stats["written"] += 1
            else:
                stats["failed"] += 1
        if written_ids:
            stats["cleared"] += confirm_local_writes(written_ids)
            stats["albums"] += 1

    if stats["written"]:
        try:
            from services.scanning.navidrome_rescan_service import request_rescan

            request_rescan(reason="recovered album-save file writes")
        except Exception as exc:
            logger.debug("Post-reconciliation rescan request failed", error=str(exc))
        logger.info("Recovered album-save file writes after a restart", **stats)
    return stats


def start_pending_file_write_reconciliation(*, delay_seconds: float = 30.0) -> bool:
    """Start the one-shot boot repair in a daemon thread (leader only)."""
    global _STARTED
    with _START_LOCK:
        if _STARTED:
            return False
        _STARTED = True
    if not _enabled():
        logger.info("Pending file-write reconciliation is disabled")
        return False

    def _run() -> None:
        # Let the server finish starting and let any save triggered by the
        # first request establish its own job before we touch files.
        time.sleep(max(0.0, float(delay_seconds)))
        try:
            reconcile_pending_file_writes()
        except Exception as exc:
            logger.warning(
                "Pending file-write reconciliation failed", error=str(exc)
            )

    threading.Thread(
        target=_run, name="pending-file-write-reconciler", daemon=True
    ).start()
    return True

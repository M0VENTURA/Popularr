"""Scanning cleanup orchestration helpers.

Provides safe wrappers around repository cleanup operations for
artist row normalization, file path sanitisation, and duplicate
removal during scanning.
"""

from __future__ import annotations

import os
from typing import Any, Iterable

import structlog

from db.repositories.scan_repository import (
    normalize_existing_artist_rows,
    sanitize_artist_file_paths_and_duplicates,
)
from db.repositories.tracks import (
    delete_tracks_by_id,
    get_ids_with_unconfirmed_local_edits,
)
from helpers.logging_config import log_unified

logger = structlog.get_logger(__name__)


def _ids_with_unconfirmed_local_edits(
    track_ids: Iterable[str], *, session: Any | None = None
) -> set[str]:
    """Fail-safe wrapper: if the query fails, preserve every candidate.

    Deleting on an unknown state is how the reported database edit was lost.
    """
    candidates = [str(value) for value in track_ids or [] if str(value or "").strip()]
    if not candidates:
        return set()
    try:
        return get_ids_with_unconfirmed_local_edits(candidates, session=session)
    except Exception as exc:
        logger.warning(
            "Could not check local-edit protection — preserving stale rows",
            error=str(exc), count=len(candidates),
        )
        return set(candidates)


def normalize_existing_artist_rows_safe(*, artist_name: str, canonical_artist_name: str) -> None:
    """Best-effort wrapper around artist row normalization."""
    try:
        updated_rows = normalize_existing_artist_rows(
            canonical_artist_name=canonical_artist_name,
            aliases=[artist_name],
        )
        if updated_rows:
            logger.info(
                "Normalized existing artist rows",
                canonical_artist=canonical_artist_name,
                alias=artist_name,
                updated_rows=updated_rows,
            )
    except Exception as err:
        logger.debug("Artist row normalization skipped", canonical_artist=canonical_artist_name, error=str(err))


def sanitize_artist_rows_safe(*, canonical_artist_name: str) -> None:
    """Best-effort stale path and duplicate cleanup wrapper."""
    try:
        summary = sanitize_artist_file_paths_and_duplicates(canonical_artist_name)
        path_updates, duplicates_removed = normalize_sanitize_summary(summary)
        if path_updates or duplicates_removed:
            logger.info(
                "Sanitized artist rows and file paths",
                canonical_artist=canonical_artist_name,
                path_updates=path_updates,
                duplicates_removed=duplicates_removed,
            )
    except Exception as err:
        logger.debug("Artist row sanitization skipped", canonical_artist=canonical_artist_name, error=str(err))


from functools import wraps

from services.catalogue_mutation_lock import (
    catalogue_mutation_lock,
    process_holds_catalogue_lock,
)


def _cleanup_lock(reason: str = "destructive_cleanup"):
    """Lock destructive cleanup unless the calling process already owns the lock.

    Navidrome import holds the catalogue lock while its album worker threads
    call these helpers. A thread-local re-entry check sees no owner there and
    every worker waited 30s then skipped cleanup; the process-wide check lets
    them proceed under the import's lock. When the lock belongs to another
    process the cleanup is deferred immediately rather than retried inline.
    """

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if process_holds_catalogue_lock("navidrome_import"):
                return fn(*args, **kwargs)
            with catalogue_mutation_lock(reason, nonblocking=True) as acquired:
                if not acquired:
                    logger.debug(
                        "Destructive cleanup deferred — catalogue mutation lock is held",
                        reason=reason,
                    )
                    return None
                return fn(*args, **kwargs)

        return wrapper

    return decorator


@_cleanup_lock("destructive_cleanup")
def cleanup_stale_album_tracks_if_needed(
    *,
    artist_name: str,
    album_name: str,
    cached_ids_for_album: set[str],
    navidrome_tracks: list[dict[str, Any]],
    live_track_ids: set[str] | None = None,
    allow_cleanup: bool = True,
    session: Any | None = None,
) -> None:
    """Delete DB tracks that no longer exist in a Navidrome album.

    ``live_track_ids`` (optional) is the set of track ids Navidrome still holds
    ANYWHERE for this artist; normally every id the import fetched. A track id
    in it is alive under SOME album, so it must never be deleted here even when
    the album NAME no longer matches: an album renamed upstream (e.g. Navidrome
    appending a disambiguation/version suffix that this import now strips) lands
    in the diff's removed set under its OLD name while its tracks are re-homed
    under the new one. Deleting on name alone would destroy rows the import has
    just rewritten.
    """
    nav_ids = {track.get("id") for track in navidrome_tracks if track.get("id")}
    if not allow_cleanup:
        logger.debug(
            "Stale album cleanup skipped — import is not a verified full reconciliation",
            artist=artist_name, album=album_name,
        )
        return
    if live_track_ids:
        nav_ids |= set(live_track_ids)
    stale_ids = cached_ids_for_album - nav_ids
    if not stale_ids:
        return

    try:
        protected = _ids_with_unconfirmed_local_edits(stale_ids, session=session)
    except TypeError:
        # Older/test doubles accept only the positional id list.
        protected = _ids_with_unconfirmed_local_edits(stale_ids)
    if protected:
        try:
            from services.scanning.stale_reconciliation import enqueue

            enqueue(
                protected, artist=artist_name, album=album_name,
                reason="unconfirmed_local_edit", state="REVIEW_REQUIRED",
            )
        except Exception as exc:
            logger.debug("Stale reconciliation enqueue failed", error=str(exc))
        logger.warning(
            "[NAVIDROME_IMPORT] Preserving stale rows with unconfirmed local edits",
            artist=artist_name,
            album=album_name,
            count=len(protected),
            track_ids=sorted(protected)[:8],
            hint="the database edit was never confirmed in the file tags; "
                 "saving the album again (or a tag sync) will write them",
        )
        stale_ids -= protected
        if not stale_ids:
            return

    # A failed DELETE must not abort the rest of the artist's cleanup (other
    # albums still need pruning), but it must NOT be silent either — the
    # repository re-raises, so log the failure loudly and carry on.
    try:
        try:
            removed = delete_tracks_by_id(
                stale_ids,
                context=f"album '{album_name}' (diff_mode)",
                session=session,
            )
        except TypeError:
            removed = delete_tracks_by_id(
                stale_ids, context=f"album '{album_name}' (diff_mode)"
            )
    except Exception as err:
        logger.error(
            "Failed to remove stale album tracks — rows were NOT deleted",
            artist=artist_name,
            album=album_name,
            stale_count=len(stale_ids),
            error=str(err),
        )
        return

    if removed:
        log_unified(f"Navidrome Import - {artist_name} - Removed {removed} stale track(s) from album '{album_name}'")


@_cleanup_lock("destructive_cleanup")
def cleanup_stale_artist_tracks_if_needed(
    *,
    artist_name: str,
    existing_track_ids: set[str],
    navidrome_track_ids: set[str],
    allow_cleanup: bool = True,
    session: Any | None = None,
) -> None:
    """Delete DB tracks that no longer exist in Navidrome for an artist."""
    if not allow_cleanup:
        logger.debug(
            "Stale artist cleanup skipped — import is not a verified full reconciliation",
            artist=artist_name,
        )
        return
    if not existing_track_ids:
        return
    if not navidrome_track_ids:
        logger.warning(
            "Navidrome returned no track IDs — skipping stale-track cleanup to preserve existing local tracks",
            artist=artist_name,
            existing_count=len(existing_track_ids),
        )
        return

    stale_ids = existing_track_ids - navidrome_track_ids
    if not stale_ids:
        return

    try:
        protected = _ids_with_unconfirmed_local_edits(stale_ids, session=session)
    except TypeError:
        protected = _ids_with_unconfirmed_local_edits(stale_ids)
    if protected:
        logger.warning(
            "[NAVIDROME_IMPORT] Preserving stale rows with unconfirmed local edits",
            artist=artist_name,
            count=len(protected),
            track_ids=sorted(protected)[:8],
        )
        stale_ids -= protected
        if not stale_ids:
            return

    try:
        try:
            removed = delete_tracks_by_id(
                stale_ids, context=f"artist '{artist_name}'", session=session
            )
        except TypeError:
            removed = delete_tracks_by_id(
                stale_ids, context=f"artist '{artist_name}'"
            )
    except Exception as err:
        logger.error(
            "Failed to remove stale artist tracks — rows were NOT deleted",
            artist=artist_name,
            stale_count=len(stale_ids),
            error=str(err),
        )
        return

    if removed:
        log_unified(f"Navidrome Import - {artist_name} - Removed {removed} stale track(s) no longer in library")


def cleanup_empty_artist_dirs(
    *,
    artist_name: str,
    canonical_artist_name: str,
    allow_cleanup: bool = True,
) -> None:
    """Remove empty album directories under the artist folder."""
    if not allow_cleanup:
        logger.debug(
            "Empty-directory cleanup skipped — import is not a verified full reconciliation",
            artist=artist_name,
        )
        return
    try:
        try:
            from services.infrastructure.filesystem_service import resolve_music_dir

            music_root = resolve_music_dir()
        except Exception:
            music_root = ""
        if not music_root:
            music_root = os.environ.get("MUSIC_FOLDER") or os.environ.get("MUSIC_ROOT") or "/music"
        artist_dir = os.path.join(music_root, canonical_artist_name)
        if not os.path.isdir(artist_dir):
            return

        for dirpath, _, _ in os.walk(artist_dir, topdown=False):
            if dirpath == artist_dir or os.listdir(dirpath):
                continue
            try:
                os.rmdir(dirpath)
                log_unified(f"Navidrome Import - {artist_name} - Removed empty directory: {os.path.basename(dirpath)}")
            except OSError as err:
                logger.debug("Could not remove directory", path=dirpath, error=str(err))
    except Exception as err:
        logger.debug("Empty-folder cleanup skipped", artist=artist_name, error=str(err))


def normalize_sanitize_summary(summary: Any) -> tuple[int, int]:
    """Return (path_updates, duplicates_removed) from dict/tuple summary."""
    if isinstance(summary, dict):
        return (
            int(summary.get("path_updates", 0) or 0),
            int(summary.get("duplicates_removed", 0) or summary.get("duplicate_deletes", 0) or 0),
        )
    if isinstance(summary, tuple):
        return (
            int(summary[0] or 0) if len(summary) > 0 else 0,
            int(summary[1] or 0) if len(summary) > 1 else 0,
        )
    return 0, 0

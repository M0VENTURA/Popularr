"""Re-import an owned track for a queue row instead of searching Soulseek.

When a track already exists in the collection on ANOTHER album, downloading it
again is pointless: the same audio can be copied into the downloads folder and
re-imported for the target album. The normal completion pipeline then moves and
tags it exactly like a Soulseek download, so the target album gets its own,
correctly tagged copy while the source file is left untouched.

The copy is only taken when it would have been accepted as a download:

* the file must pass the configured quality gate (allowed formats and the
  quality-priority filter);
* the full metadata matcher must accept it (track artist + title, edition and
  variant compatibility, duration);
* when the queue row carries an expected duration, the file's duration must be
  known and within the shared configured tolerance — a different-length take
  is not the requested recording;
* a candidate on the TARGET album is skipped: the track is already there.

Returns ``None`` whenever no owned copy on another album qualifies and the
track is not already on its target album, so the caller falls through to the
normal Soulseek search. A track already on the target album is settled as
``in_collection`` instead.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from typing import Any

import structlog
from sqlalchemy import text

from db.engine import db_session
from helpers.normalization_service import (
    normalize_album,
    normalize_artist,
    normalize_title_for_lookup,
    queue_duration_seconds,
    track_duration_seconds,
)

logger = structlog.get_logger(__name__)

#: Queue sources handled by their own import paths, never by a library copy.
_SKIP_SOURCES = frozenset({"local", "discovered"})

#: Queue statuses that are already terminal (never re-copy).
_TERMINAL_STATUSES = frozenset({
    "completed", "imported", "in_collection", "matched", "deleted", "removed",
})

_UNSAFE_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_component(value: Any, default: str = "Unknown") -> str:
    text_value = _UNSAFE_FILENAME.sub("_", str(value or "")).strip(" .")
    return text_value or default


def _album_form(album_name: Any) -> tuple[bool, bool]:
    """``(is_live_or_alternate, is_acoustic)`` for an album name.

    A live take must not satisfy a studio queue row just because performer and
    title agree.
    """
    try:
        from services.catalog.album_classification_service import (
            detect_live_album_type,
            is_live_or_alternate_album,
        )

        name = str(album_name or "").strip()
        return (
            bool(is_live_or_alternate_album(name)),
            detect_live_album_type(name) == "acoustic",
        )
    except Exception:
        return (False, False)


def _length_tolerance_seconds() -> float:
    try:
        from helpers.config_helpers import get_length_tolerance_seconds

        return float(get_length_tolerance_seconds())
    except Exception:
        return 5.0


def _quality_ok(file_path: str) -> tuple[bool, str]:
    """Does *file_path* satisfy the same quality gate as a download?"""
    try:
        from helpers.config_helpers import get_search_quality_config

        allowed = {
            str(value).strip().lower().lstrip(".")
            for value in (get_search_quality_config().get("allowed_formats") or set())
            if str(value).strip()
        }
    except Exception:
        allowed = set()
    extension = os.path.splitext(file_path)[1].lower().lstrip(".")
    if allowed and extension not in allowed:
        return False, f"format '{extension or '?'}' is not an allowed download format"

    try:
        from services.downloads.download_scan_service import _matches_quality_filter

        ok, reason = _matches_quality_filter(file_path)
        if not ok:
            return False, reason or "quality filter rejected the file"
    except Exception:
        pass
    return True, ""


def _file_duration_seconds(file_path: str, db_duration: Any) -> float | None:
    try:
        from helpers.metadata_reader import read_mp3_metadata

        meta = read_mp3_metadata(file_path) or {}
        if meta.get("duration_ms"):
            seconds = queue_duration_seconds(meta.get("duration_ms"))
            if seconds:
                return float(seconds)
    except Exception:
        pass
    return track_duration_seconds(db_duration)


def _candidate_rows(
    item: dict[str, Any], *, resolve_aliases: bool = True
) -> list[dict[str, Any]]:
    """Library rows whose TRACK ARTIST + TITLE identify this queue item."""
    raw_artist = str(item.get("artist") or "")
    artist = normalize_artist(raw_artist)
    title = normalize_title_for_lookup(str(item.get("title") or ""))
    if not artist or not title:
        return []

    artist_names = [raw_artist]
    if resolve_aliases:
        try:
            from services.metadata.artist_alias_service import get_artist_match_names

            artist_names = get_artist_match_names(
                raw_artist,
                include_musicbrainz=True,
                allow_network=True,
                require_known_mbid=True,
            ) or [raw_artist]
        except Exception:
            artist_names = [raw_artist]
    artist_norms = [
        name
        for name in dict.fromkeys(
            normalize_artist(str(candidate or "")) for candidate in artist_names
        )
        if name
    ] or [artist]

    try:
        with db_session() as session:
            params: dict[str, Any] = {}
            clauses: list[str] = []
            for idx, candidate in enumerate(artist_norms):
                key = f"artist{idx}"
                params[key] = candidate
                clauses.append(
                    f"(LOWER(COALESCE(NULLIF(artist, ''), album_artist)) = :{key} "
                    f"OR LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = :{key})"
                )
            where_artist = " OR ".join(clauses)
            rows = session.execute(
                text(f"""
                    SELECT id, title, artist, album_artist, album, file_path, duration
                    FROM tracks
                    WHERE ({where_artist})
                      AND file_path IS NOT NULL
                      AND TRIM(file_path) <> ''
                      AND file_path NOT LIKE '__queued_for_download__%%'
                    ORDER BY id
                """),
                params,
            ).mappings().all() or []
    except Exception as exc:
        logger.debug("Library-copy candidate lookup failed", error=str(exc))
        return []

    candidates: list[dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        if normalize_title_for_lookup(str(row.get("title") or "")) != title:
            continue
        path = str(row.get("file_path") or "").strip()
        if not path or not os.path.isfile(path):
            continue
        candidates.append(row)
    return candidates


def _remember_rejected(queue_id: Any, file_path: str, reason: str) -> None:
    """Persist a permanently-unusable library candidate for THIS queue row.

    Library rows are files on disk: their length and their identity do not
    change between queue cycles, so a candidate that fails here fails for ever.
    Recording it keeps the next cycle from re-reading the same audio (the log
    showed one Korn mismatch re-tested for over an hour).
    """
    if not queue_id or not file_path:
        return
    try:
        from db.repositories.queue import record_rejected_candidate

        record_rejected_candidate(int(queue_id), "", file_path, reason)
    except Exception as exc:
        logger.debug(
            "Could not remember a rejected library candidate",
            queue_id=queue_id, path=file_path, error=str(exc),
        )


def _settle_if_in_target_album(
    item: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Mark *item* delivered when the track is already on its TARGET album.

    A track owned on ANOTHER album is not this album's copy (the target-album
    copy has separate tags/folder), so only a normalized album match settles.
    The row a redownload replaces is excluded: that copy exists but is wrong.
    """
    queue_id = item.get("id")
    if not queue_id:
        return None
    target_album_norm = normalize_album(str(item.get("album") or ""))
    if not target_album_norm:
        return None
    _replace_id = str(item.get("replace_track_id") or "").strip()
    for candidate in candidates:
        if _replace_id and str(candidate.get("id") or "").strip() == _replace_id:
            continue
        candidate_album = normalize_album(str(candidate.get("album") or ""))
        if candidate_album != target_album_norm:
            continue
        try:
            from db.repositories.queue import update_queue_item

            updated = update_queue_item(
                int(queue_id),
                status="in_collection",
                failure_reason="Already in library",
                next_retry_at=None,
            )
        except Exception as exc:
            logger.warning(
                "Could not settle a queue item already in the library",
                queue_id=queue_id,
                error=str(exc),
            )
            return None
        if not updated:
            return None
        artist = str(item.get("artist") or "").strip()
        title = str(item.get("title") or "").strip()
        message = (
            f"[QUEUE] {artist} - {title} → already in the library on "
            f"'{candidate.get('album') or item.get('album') or 'the target album'}'"
        )
        logger.info(
            "Queue item already in the target album",
            queue_id=queue_id,
            album=candidate.get("album"),
            file_path=candidate.get("file_path"),
        )
        try:
            from helpers.logging_config import log_unified

            log_unified(message)
        except Exception:
            pass
        return {
            "success": True,
            "queue_id": queue_id,
            "source": "already_in_library",
            "status": "in_collection",
            "file_path": candidate.get("file_path"),
            "message": message,
        }
    return None


_RECONCILE_INTERVAL_SECONDS = float(
    os.environ.get("QUEUE_LIBRARY_RECONCILE_INTERVAL_SECONDS", "300")
)
_RECONCILE_BATCH_LIMIT = int(
    os.environ.get("QUEUE_LIBRARY_RECONCILE_BATCH_LIMIT", "500")
)
#: Wall-clock ceiling for ONE reconcile pass. Each row runs ``_candidate_rows``
#: (a DB lookup plus an ``os.path.isfile`` per candidate on the library volume),
#: so 500 rows on a slow volume outlived the 120 s maintenance hook
#: ("Maintenance hook timed out ... still_running=True"). Stopping at the
#: budget leaves the rest of the backlog for the next cycle (the batch limit is
#: already re-read from the top each pass; settled rows drop out naturally).
_RECONCILE_BUDGET_SECONDS = float(
    os.environ.get("QUEUE_LIBRARY_RECONCILE_BUDGET_SECONDS", "45")
)
_last_reconcile_at = 0.0


def reconcile_queue_items_in_target_album(*, force: bool = False) -> dict[str, Any]:
    """Settle active/parked queue rows whose track is already on their album.

    A queue row left behind after its album was imported (or matched by a
    Navidrome scan) would otherwise stay 'queued'/'backed_off' until it was
    eventually claimed and searched. This pass clears that backlog without
    waiting for the retry window. It is throttled because the maintenance hook
    runs every queue cycle.
    """
    global _last_reconcile_at

    now = time.monotonic()
    if not force and now - _last_reconcile_at < _RECONCILE_INTERVAL_SECONDS:
        return {"success": True, "skipped": True, "checked": 0, "settled": 0}
    _last_reconcile_at = now

    try:
        from db.repositories.queue import get_queue_items_for_library_reconcile

        rows = get_queue_items_for_library_reconcile(limit=_RECONCILE_BATCH_LIMIT)
    except Exception as exc:
        logger.debug("Queue library reconcile read failed", error=str(exc))
        return {"success": False, "checked": 0, "settled": 0, "error": str(exc)}

    started = time.monotonic()
    settled = 0
    checked = 0
    stopped_early = False
    for row in rows:
        if (
            _RECONCILE_BUDGET_SECONDS > 0
            and checked > 0
            and (time.monotonic() - started) >= _RECONCILE_BUDGET_SECONDS
        ):
            stopped_early = True
            break
        checked += 1
        item = dict(row)
        try:
            candidates = _candidate_rows(item, resolve_aliases=False)
            if _settle_if_in_target_album(item, candidates):
                settled += 1
        except Exception as exc:
            logger.debug(
                "Queue library reconcile item failed",
                queue_id=item.get("id"),
                error=str(exc),
            )
    if settled or stopped_early:
        logger.info(
            "Settled queue items already present on their target album",
            checked=checked,
            settled=settled,
            stopped_early=stopped_early,
            budget_seconds=_RECONCILE_BUDGET_SECONDS,
        )
    return {
        "success": True,
        "checked": checked,
        "settled": settled,
        "stopped_early": stopped_early,
    }


def try_library_copy(item: dict[str, Any]) -> dict[str, Any] | None:
    """Copy an owned copy of *item* into the downloads folder, or return None.

    A returned dict means the item was handled — either copied as
    ``downloading`` with ``found_filename``/``file_path``, or settled as
    ``in_collection`` because the track is already on the target album. ``None``
    means nothing qualified, so the caller falls through to Soulseek.
    """
    queue_id = item.get("id")
    title = str(item.get("title") or "").strip()
    artist = str(item.get("artist") or "").strip()
    if not queue_id or not title or not artist:
        return None

    source = str(item.get("source") or "").strip().lower()
    if source in _SKIP_SOURCES:
        return None
    if str(item.get("status") or "").strip().lower() in _TERMINAL_STATUSES:
        return None
    # A row that already has a real landed file needs no copy.
    if str(item.get("music_file_path") or "").strip():
        return None

    target_album_norm = normalize_album(str(item.get("album") or ""))
    _replace_id = str(item.get("replace_track_id") or "").strip()
    candidates = _candidate_rows(item)

    settled = _settle_if_in_target_album(item, candidates)
    if settled:
        return settled

    # The length is part of the identity. With no expected length there is
    # nothing to verify, so the copy is not taken and Soulseek decides.
    expected_duration = queue_duration_seconds(item.get("duration"))
    if not expected_duration:
        return None
    tolerance = _length_tolerance_seconds()
    target_form = _album_form(item.get("album"))

    try:
        from services.downloads.download_completion_service import (
            _file_matches_queue_item,
        )
    except Exception:
        _file_matches_queue_item = None

    selected: dict[str, Any] | None = None
    # Candidates already ruled out FOR THIS ROW are remembered on the row, so a
    # permanently-wrong length is not re-tested on every queue cycle. The log
    # showed the same Korn/Bush mismatches re-checked for over an hour.
    _already_rejected: set[str] = set()
    try:
        from db.repositories.queue import get_rejected_candidate_keys

        _already_rejected = get_rejected_candidate_keys(item)
    except Exception:
        _already_rejected = set()

    for candidate in candidates:
        if _replace_id and str(candidate.get("id") or "").strip() == _replace_id:
            # The file being replaced cannot be its own replacement.
            continue
        candidate_album = normalize_album(str(candidate.get("album") or ""))
        # The track is already on the target album — there is nothing to import.
        if target_album_norm and candidate_album == target_album_norm:
            continue
        # Studio vs live/acoustic: the same performer and title are not the
        # same recording.
        if _album_form(candidate.get("album")) != target_form:
            continue

        file_path = str(candidate.get("file_path") or "")
        if _already_rejected:
            try:
                from db.repositories.queue import _candidate_key

                if _candidate_key("", file_path) in _already_rejected:
                    continue
            except Exception:
                pass
        quality_ok, quality_reason = _quality_ok(file_path)
        if not quality_ok:
            logger.info(
                "Library copy skipped — quality gate",
                queue_id=queue_id,
                path=file_path,
                reason=quality_reason,
            )
            _remember_rejected(queue_id, file_path, f"quality:{quality_reason}")
            continue

        actual_duration = _file_duration_seconds(
            file_path, candidate.get("duration"),
        )
        if actual_duration is None:
            logger.info(
                "Library copy skipped — no duration to verify",
                queue_id=queue_id,
                path=file_path,
            )
            continue
        if abs(float(expected_duration) - float(actual_duration)) > tolerance:
            logger.info(
                "Library copy skipped — length mismatch",
                queue_id=queue_id,
                path=file_path,
                expected=round(float(expected_duration), 1),
                found=round(float(actual_duration), 1),
                tolerance=tolerance,
            )
            # A file's length never changes, so this candidate can never
            # qualify: remember it rather than re-reading the same audio on
            # every queue cycle.
            _remember_rejected(
                queue_id, file_path,
                f"length {round(float(actual_duration), 1)}s vs "
                f"{round(float(expected_duration), 1)}s",
            )
            continue

        if _file_matches_queue_item is not None:
            try:
                matched, _match_source = _file_matches_queue_item(file_path, item)
            except Exception as exc:
                logger.debug("Library copy metadata check failed", error=str(exc))
                matched = False
            if not matched:
                logger.info(
                    "Library copy skipped — metadata matcher rejected it",
                    queue_id=queue_id,
                    path=file_path,
                )
                _remember_rejected(queue_id, file_path, "metadata mismatch")
                continue

        selected = candidate
        break

    if selected is None:
        return None

    try:
        from services.infrastructure.filesystem_service import resolve_downloads_dir
        from db.repositories.queue import update_queue_item

        downloads_dir = resolve_downloads_dir()
        if not downloads_dir:
            return None
        os.makedirs(downloads_dir, exist_ok=True)

        source_path = str(selected.get("file_path") or "")
        extension = os.path.splitext(source_path)[1].lower() or ".mp3"
        track_number = _safe_component(item.get("track_number"), default="")
        base_name = f"{_safe_component(artist)} - {_safe_component(title)}"
        if track_number:
            base_name = f"{track_number}. {base_name}"
        destination = os.path.join(downloads_dir, f"{base_name}{extension}")
        suffix = 2
        while os.path.exists(destination):
            destination = os.path.join(
                downloads_dir, f"{base_name} ({suffix}){extension}"
            )
            suffix += 1

        shutil.copy2(source_path, destination)
        relative = os.path.relpath(destination, downloads_dir)
        update_queue_item(
            int(queue_id),
            status="downloading",
            file_path=destination,
            found_filename=relative,
        )
    except Exception as exc:
        logger.warning(
            "Library copy failed — falling back to Soulseek",
            queue_id=queue_id,
            error=str(exc),
        )
        return None

    message = (
        f"[QUEUE] {artist} - {title} → reusing the library copy from "
        f"'{selected.get('album') or 'another album'}' (no Soulseek search)"
    )
    logger.info(
        "Queue item satisfied from the library",
        queue_id=queue_id,
        source_path=source_path,
        destination=destination,
        source_album=selected.get("album"),
    )
    try:
        from helpers.logging_config import log_unified

        log_unified(message)
    except Exception:
        pass

    return {
        "success": True,
        "queue_id": queue_id,
        "source": "library_copy",
        "file_path": destination,
        "copied_from": source_path,
        "message": message,
    }

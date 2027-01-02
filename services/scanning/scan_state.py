"""Progress and checkpoint helpers for scanning.

Single source of truth for scan progress tracking across processes.
Provides database-backed checkpointing for resume capability, progress
fetching for WebUI display, and graceful stop/cancel state tracking.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from typing import Any

import structlog

from db.engine import db_session
from db.models import ScanSession, ScanState
from services.scanning.scan_session_service import (
    ACTIVE_STATUSES,
    clear_stop_for_session,
    current_scan_session_id,
    heartbeat_scan_session,
    reconcile_expired_scan_sessions,
    release_scan_session,
    request_stop_session,
    session_is_live,
    stop_requested_for_session,
)

logger = structlog.get_logger(__name__)

#: Throttle for the "scan stop state unreadable" warning (see
#: ``is_stop_requested``). Keyed by scan type, compared on ``time.monotonic``.
_STOP_CHECK_LOG_INTERVAL = 60.0
_stop_check_logged_at: dict[str, float] = {}
_stop_check_log_lock = threading.Lock()

# -------------------------------------------------------------------------
# Internal helpers
# -------------------------------------------------------------------------

def _now() -> str:
    return datetime.now().isoformat()

def _extract_scan_type(path_or_type: str | None, default: str = "library") -> str:
    """
    Parses legacy file paths (e.g., '/database/popularity_progress.json') 
    into clean database primary keys (e.g., 'popularity'). Ensures 100% 
    backward compatibility with old callers passing paths.
    """
    if not path_or_type:
        return default
        
    # Standardize slashes and grab filename
    basename = path_or_type.replace("\\", "/").split("/")[-1]
    
    if basename.endswith("_progress.json"):
        basename = basename.replace("_progress.json", "")
    elif basename.endswith("_checkpoint.json"):
        basename = basename.replace("_checkpoint.json", "")

    try:
        from services.scanning.scan_types import canonical_scan_type

        return canonical_scan_type(basename, default)
    except Exception:
        return basename

# -------------------------------------------------------------------------
# Progress state helpers
# -------------------------------------------------------------------------

def read_progress_file(path: str) -> dict[str, Any]:
    db_scan_type = _extract_scan_type(path)
    
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            return {}
            
        result: dict[str, Any] = dict(state.extra_data or {})
        result.update({
            "scan_type": state.scan_type,
            "is_running": state.is_running,
            "status": state.status,
            "stop_requested": state.stop_requested,
            "current_artist": state.current_artist,
            "session_id": state.session_id,
            "last_updated": state.updated_at.isoformat() if state.updated_at else None,
        })
        return result

def read_progress_file_job_status(path: str) -> dict[str, Any]:
    """``read_progress_file`` with the JOB-REPORTED status restored.

    ⚠️ ``read_progress_file`` puts the ``ScanState.status`` COLUMN into
    ``status``. Only a scan SESSION writes that column (``scan_session_service``
    projects running/idle/stopped on claim/release). Bare background jobs — the
    genre/playlist resync PREVIEW and APPLY, the album-first dry run — are not
    scan sessions: they report their own ``running``/``complete``/``failed`` in
    ``extra_data["status"]`` (``write_progress_with_current_artist``) and the
    column stays at its default ``idle``.

    Reported: the Genre -> Playlist Resync preview finished, but Apply never
    became selectable. The status route injects the preview snapshot only when
    ``status == "complete"`` — which the column made permanently false — so the
    response carried no result and the card cleared.
    """
    state = read_progress_file(path) or {}
    if not state:
        return {}
    job_status = ""
    try:
        from sqlalchemy import text as _text

        db_scan_type = _extract_scan_type(path)
        with db_session() as session:
            row = session.execute(
                _text(
                    "SELECT extra_data FROM scan_states "
                    "WHERE scan_type = :scan_type"
                ),
                {"scan_type": db_scan_type},
            ).first()
        extra = row[0] if row is not None else None
        if isinstance(extra, str):
            import json as _json

            extra = _json.loads(extra or "{}")
        if isinstance(extra, dict):
            job_status = str(extra.get("status") or "").strip()
    except Exception:
        job_status = ""
    if job_status:
        state["status"] = job_status
    return state

def read_progress_states(scan_types: list[str]) -> dict[str, dict[str, Any]]:
    """Read many scan-state rows in ONE query (progress service / SSE)."""
    wanted = list(dict.fromkeys(str(t) for t in scan_types if str(t)))
    if not wanted:
        return {}
    try:
        with db_session() as session:
            rows = session.query(ScanState).filter(
                ScanState.scan_type.in_(wanted)
            ).all()
            result: dict[str, dict[str, Any]] = {}
            for state in rows:
                entry: dict[str, Any] = dict(state.extra_data or {})
                entry.update({
                    "scan_type": state.scan_type,
                    "is_running": state.is_running,
                    "status": state.status,
                    "stop_requested": state.stop_requested,
                    "current_artist": state.current_artist,
                    "session_id": state.session_id,
                    "last_updated": state.updated_at.isoformat() if state.updated_at else None,
                })
                result[state.scan_type] = entry
            return result
    except Exception as exc:
        logger.debug("Bulk scan-progress read failed", error=str(exc))
        return {}


def write_progress_file(
    path: str,
    scan_type: str,
    is_running: bool,
    extra: dict[str, Any] | None = None,
) -> None:
    write_progress_with_current_artist(path, scan_type, is_running, extra=extra)

def write_progress_with_current_artist(
    path: str,
    scan_type: str,
    is_running: bool,
    current_artist: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    db_scan_type = _extract_scan_type(path, scan_type)
    extra = extra or {}
    sid = current_scan_session_id()

    status = extra.get("status", "running" if is_running else "idle")
    stop_requested = extra.get("stop_requested", False)

    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        # An older session's write must never clobber a newer live session for
        # the same scan type (e.g. a winding-down worker after a restart).
        if (
            sid
            and state is not None
            and state.session_id
            and state.session_id != sid
        ):
            owner = session.get(ScanSession, state.session_id)
            if owner is not None and (owner.status or "") in ACTIVE_STATUSES:
                return
        was_running = bool(state and state.is_running)
        if not state:
            state = ScanState(scan_type=db_scan_type)
            session.add(state)

        state.is_running = is_running
        if is_running and state.stop_requested and status in {"running", "starting"}:
            status = "stopping"
        if sid:
            state.session_id = sid
            if state.stop_requested is False:
                # Prefer the session row's own stop flag; the projection may be
                # stale after a stop request or a new claim.
                state.stop_requested = bool(stop_requested)
        
        # Determine the artist priority — the value MUST be a plain string:
        # ``current_artist`` is a VARCHAR column and psycopg2 cannot adapt a
        # dict/list.  Several callers used to pass a dict
        # (``{"current_artist": ..., "processed_artists": ..., ...}``) via
        # ``extra``, which crashed the whole write with "can't adapt type
        # 'dict'" — the scan then started without a progress row, the
        # dashboard showed nothing, and the first checkpoint write later
        # re-created the row.  Defensively coerce any non-string value to a
        # display string (dicts become JSON-ish text) so no caller can ever
        # re-introduce the crash.
        final_artist = current_artist or extra.get("current_artist") or extra.get("resume_from")
        if final_artist is not None:
            if isinstance(final_artist, str):
                state.current_artist = final_artist
            else:
                try:
                    import json as _json
                    state.current_artist = _json.dumps(final_artist, default=str)[:255]
                except Exception:
                    state.current_artist = str(final_artist)[:255]
            
        if "stop_requested" in extra:
            state.stop_requested = stop_requested
            
        # Safely preserve and update JSON extra_data without overwriting top-level columns
        current_extra = dict(state.extra_data or {})
        top_level_keys = {"scan_type", "is_running", "status", "stop_requested", "current_artist", "last_updated", "resume_from"}
        if is_running and (not was_running or not current_extra.get("started_at")):
            current_extra["started_at"] = _now()
        current_extra.setdefault("stop_requested", bool(state.stop_requested))
        if "status" in extra or status != current_extra.get("status"):
            current_extra["status"] = status
        
        for k, v in extra.items():
            if k not in top_level_keys:
                current_extra[k] = v
                
        state.extra_data = current_extra
        if sid:
            sess_row = session.get(ScanSession, sid)
            if sess_row is not None:
                if state.current_artist:
                    sess_row.current_artist = state.current_artist
                if bool(sess_row.stop_requested) and is_running:
                    state.stop_requested = True
                    state.status = "stopping"
                    status = "stopping"
                    current_extra["status"] = status
                    current_extra["stop_requested"] = True
                    state.extra_data = current_extra
                sess_progress = dict(sess_row.progress or {})
                sess_progress.update(current_extra)
                sess_progress["status"] = status
                sess_progress["scan_type"] = db_scan_type
                if state.current_artist:
                    sess_progress["current_artist"] = state.current_artist
                sess_row.progress = sess_progress
                if is_running and (sess_row.status or "") in {"", "starting"}:
                    sess_row.status = "running"
        session.commit()
    if sid:
        heartbeat_scan_session(sid)

def clear_progress_file(path: str) -> None:
    """Clear only the progress fields, keeping resume checkpoints intact."""
    db_scan_type = _extract_scan_type(path)
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            return
        state.is_running = False
        state.stop_requested = False
        state.status = "idle"
        state.current_artist = None
        extra = dict(state.extra_data or {})
        for key in (
            "status",
            "message",
            "error",
            "current_stage",
            "current_album",
            "current_item",
            "processed_artists",
            "total_artists",
            "processed_items",
            "total_items",
            "percent_complete",
            "exit_code",
            "started_at",
            "elapsed_seconds",
            "abandoned_artists",
        ):
            extra.pop(key, None)
        state.extra_data = extra or None
        session.commit()


def clear_running_claim(path: str, *, status: str = "stale") -> None:
    """Release a stale running claim without discarding resume checkpoints."""
    db_scan_type = _extract_scan_type(path)
    session_id: str | None = None
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            return
        session_id = state.session_id
        state.is_running = False
        state.stop_requested = False
        state.status = status
        session.commit()
    if session_id:
        release_scan_session(session_id, status=status)


def scan_state_is_live(
    state: dict[str, Any] | None,
    *,
    stale_after_seconds: float = 6 * 60 * 60,
) -> bool:
    """True when a scan-state snapshot is running and has a fresh heartbeat.

    Missing timestamps are treated as stale for cross-process liveness: the
    old in-process ``runtime_state`` check cannot see a scan running in another
    Hypercorn worker, so a row without evidence of life must not block forever.
    """
    if not isinstance(state, dict):
        return False
    if not state.get("is_running"):
        return False
    session_id = state.get("session_id")
    if session_id:
        return session_is_live(str(session_id))
    return _state_is_fresh(state, stale_after_seconds=stale_after_seconds)


def _state_is_fresh(
    state: dict[str, Any],
    *,
    stale_after_seconds: float = 6 * 60 * 60,
) -> bool:
    raw = str(state.get("last_updated") or state.get("updated_at") or "").strip()
    if not raw:
        return False
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds() <= stale_after_seconds
    except Exception:
        return False


def reset_stale_scan_states() -> int:
    """Reset scan-state rows left ``running`` by a crash or reboot.

    Thin wrapper over the session registry reconciliation. The return value
    keeps the historical contract: the number of ``scan_states`` rows that were
    flagged ``is_running`` when the reset ran.
    """
    interrupted = 0
    try:
        with db_session() as session:
            interrupted = int(
                session.query(ScanState).filter(ScanState.is_running.is_(True)).count()
            )
    except Exception as exc:
        logger.warning("Failed to reset stale scan states", error=str(exc))
        return 0

    try:
        reconcile_expired_scan_sessions(
            fail_all_orphaned_history=True,
            force_active=True,
        )
    except Exception as exc:
        logger.debug(
            "Expired scan session reconciliation failed",
            error=str(exc),
        )
    return interrupted

# -------------------------------------------------------------------------
# Stop / cancel helpers
# -------------------------------------------------------------------------

def request_scan_stop(path: str, scan_type: str = "library") -> None:
    db_scan_type = _extract_scan_type(path, scan_type)
    # Stop the owning session first: the flag is session-scoped, so a stop
    # click can never leak into the next run of the same scan type.
    if request_stop_session(
        db_scan_type, session_id=current_scan_session_id()
    ):
        return

    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            state = ScanState(scan_type=db_scan_type)
            session.add(state)

        # Keep is_running true while a running worker is still winding down.
        # Flipping it off immediately made progress/preflight/safe-shutdown
        # believe the scan was already gone while it kept writing.
        state.stop_requested = True
        if bool(state.is_running):
            state.status = "stopping"
        else:
            state.is_running = False
            state.status = "stop_requested"
        extra = dict(state.extra_data or {})
        extra["stop_requested"] = True
        extra["status"] = state.status
        state.extra_data = extra
        session.commit()

def is_stop_requested(path: str) -> bool:
    db_scan_type = _extract_scan_type(path)
    session_id = current_scan_session_id()
    if session_id:
        scoped = stop_requested_for_session(session_id)
        if scoped is not None:
            return scoped
    try:
        with db_session() as session:
            state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
            if not state:
                return False
            return bool(state.stop_requested) or state.status in {
                "stop_requested",
                "stopping",
            }
    except Exception as exc:
        # FAIL OPEN. This is a control check called between every artist
        # (and every batch); a transient DB blip (Postgres restart, dropped
        # connection) used to raise out of the scan loop and abort the WHOLE
        # import with "Navidrome import scan failed". Not being able to read
        # the stop flag is not a reason to fail the scan — the next DB write
        # will surface a genuine outage, where it can be retried/deferred
        # properly.
        #
        # ⚠️ THE WARNING IS THROTTLED. This check runs many times per second
        # while a scan is going, so during a DB outage (e.g. the Postgres
        # container restarting) it produced a continuous wall of identical
        # "Could not read scan stop state" lines — the reported log flood that
        # buried everything else. Log at most once per interval per scan type;
        # the behaviour (fail open) is unchanged.
        _now = time.monotonic()
        _should_log = False
        with _stop_check_log_lock:
            if _now - _stop_check_logged_at.get(db_scan_type, 0.0) >= _STOP_CHECK_LOG_INTERVAL:
                _stop_check_logged_at[db_scan_type] = _now
                _should_log = True
        if _should_log:
            logger.warning(
                "Could not read scan stop state — assuming not stopped "
                "(further identical warnings suppressed for a while)",
                scan_type=db_scan_type,
                error=str(exc),
            )
        else:
            logger.debug(
                "Scan stop state unreadable — assuming not stopped",
                scan_type=db_scan_type,
            )
        return False

def clear_stop_request(path: str) -> None:
    db_scan_type = _extract_scan_type(path)
    session_id = current_scan_session_id()
    if session_id:
        clear_stop_for_session(session_id)
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if (
            state
            and state.session_id
            and session_id
            and state.session_id != session_id
            and session_is_live(state.session_id)
        ):
            return
        if state:
            state.stop_requested = False
            if state.status in {"stop_requested", "stopping"}:
                state.status = "running" if state.is_running else "idle"
            extra = dict(state.extra_data or {})
            extra["stop_requested"] = False
            extra["status"] = state.status
            state.extra_data = extra
            session.commit()

# -------------------------------------------------------------------------
# Checkpoint helpers
# -------------------------------------------------------------------------

def load_scan_checkpoint(path: str | None = None) -> dict[str, Any]:
    db_scan_type = _extract_scan_type(path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state or not state.last_scanned_artist:
            return {}

        checkpoint = {
            "last_scanned_artist": state.last_scanned_artist,
            "updated_at": state.updated_at.isoformat() if state.updated_at else _now()
        }

        # Merge arbitrary JSON payload (scan markers, delta timestamps, etc.)
        # so callers can read scan_marker / last_scan_ts back from the checkpoint.
        if state.extra_data:
            checkpoint.update(state.extra_data)

        return checkpoint

def save_artist_scan_checkpoint(
    artist_name: str,
    checkpoint_path: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    db_scan_type = _extract_scan_type(checkpoint_path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            state = ScanState(scan_type=db_scan_type)
            session.add(state)
            
        state.last_scanned_artist = artist_name
        
        if extra:
            current_extra = dict(state.extra_data or {})
            current_extra.update(extra)
            state.extra_data = current_extra
            
        session.commit()

def _album_checkpoint_artist_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def save_album_scan_checkpoint(
    artist_name: str,
    album_name: str,
    checkpoint_path: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record the last FULLY scanned album for an artist (album-level resume).

    Stored in ``extra_data`` beside the artist checkpoint rather than in
    ``last_scanned_artist``: the column is the scan's artist resume point, and a
    targeted artist scan must not move it. ``extra_data`` is merged, so progress
    writes and artist-checkpoint writes keep these keys until the artist
    completes or the checkpoint is cleared.
    """
    artist = str(artist_name or "").strip()
    album = str(album_name or "").strip()
    if not artist or not album:
        return
    db_scan_type = _extract_scan_type(checkpoint_path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state:
            state = ScanState(scan_type=db_scan_type)
            session.add(state)
        current_extra = dict(state.extra_data or {})
        current_extra.update({
            "last_scanned_album": album,
            "last_scanned_album_artist": artist,
            "last_scanned_album_at": _now(),
        })
        if extra:
            current_extra.update(extra)
        state.extra_data = current_extra
        session.commit()


def get_album_scan_checkpoint(checkpoint_path: str | None = None) -> dict[str, str]:
    """The saved ``{artist, album}`` album-resume point, or ``{}``."""
    db_scan_type = _extract_scan_type(checkpoint_path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        extra = dict(state.extra_data or {}) if state else {}
    album = str(extra.get("last_scanned_album") or "").strip()
    artist = str(extra.get("last_scanned_album_artist") or "").strip()
    if not album or not artist:
        return {}
    return {"artist": artist, "album": album}


def clear_album_scan_checkpoint(
    checkpoint_path: str | None = None,
    *,
    keep_artist: str | None = None,
) -> None:
    """Clear the album-resume point.

    ``keep_artist`` preserves the point when it belongs to that same artist —
    used when a scan (re-)enters the resumed artist, so its saved album is not
    wiped before the next album completes. When the point belongs to a
    different artist it is cleared: that artist has already finished.
    """
    db_scan_type = _extract_scan_type(checkpoint_path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if not state or not isinstance(state.extra_data, dict):
            return
        extra = dict(state.extra_data)
        stored_artist = str(extra.get("last_scanned_album_artist") or "").strip()
        if (
            keep_artist
            and stored_artist
            and _album_checkpoint_artist_key(stored_artist)
            == _album_checkpoint_artist_key(keep_artist)
        ):
            return
        changed = False
        for key in (
            "last_scanned_album",
            "last_scanned_album_artist",
            "last_scanned_album_at",
        ):
            if key in extra:
                extra.pop(key, None)
                changed = True
        if changed:
            state.extra_data = extra
            session.commit()


def get_last_scanned_artist(path: str | None = None) -> str | None:
    checkpoint = load_scan_checkpoint(path)
    value = checkpoint.get("last_scanned_artist")
    return str(value) if value else None

def clear_scan_checkpoint(checkpoint_path: str | None = None) -> None:
    db_scan_type = _extract_scan_type(checkpoint_path, "library")
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type=db_scan_type).first()
        if state:
            state.last_scanned_artist = None
            extra = dict(state.extra_data or {})
            for key in (
                "last_scanned_album",
                "last_scanned_album_artist",
                "last_scanned_album_at",
            ):
                extra.pop(key, None)
            state.extra_data = extra or None
            session.commit()

# -------------------------------------------------------------------------
# Compatibility aliases
# -------------------------------------------------------------------------

def get_resume_artist(path: str | None = None) -> str | None:
    return get_last_scanned_artist(path)

def save_progress(artist_name: str, checkpoint_path: str | None = None) -> None:
    save_artist_scan_checkpoint(artist_name, checkpoint_path)

# -------------------------------------------------------------------------
# Legacy Path Resolvers (Kept for external caller compatibility)
# -------------------------------------------------------------------------

def progress_path(filename: str) -> str:
    return filename

def get_navidrome_progress_path() -> str:
    return "navidrome"

def get_library_progress_path() -> str:
    return "library"

def get_scan_progress_path(scan_type: str = "library") -> str:
    return scan_type

def get_navidrome_checkpoint_path() -> str:
    return "navidrome"

def get_library_checkpoint_path() -> str:
    return "library"

def get_scan_checkpoint_path(scan_type: str = "library") -> str:
    return scan_type

def mark_navidrome_first_full_import_complete(scan_source: str = "unknown") -> None:
    with db_session() as session:
        state = session.query(ScanState).filter_by(scan_type="navidrome_first_import").first()
        if not state:
            state = ScanState(scan_type="navidrome_first_import")
            session.add(state)
        state.extra_data = {"complete": True, "scan_source": scan_source, "timestamp": _now()}
        session.commit()

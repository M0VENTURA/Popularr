"""Background preview/apply jobs for Rating Engine V2."""

from __future__ import annotations

from datetime import datetime
import os
import threading
import time
from typing import Any

import structlog

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.service import run_rating_v2

logger = structlog.get_logger(__name__)

SCAN_TYPE_PREVIEW = "rating_v2_preview"
SCAN_TYPE_APPLY = "rating_v2_apply"
PROGRESS_PREVIEW = f"{SCAN_TYPE_PREVIEW}_progress.json"
PROGRESS_APPLY = f"{SCAN_TYPE_APPLY}_progress.json"

_APPLY_LOCK = threading.Lock()
_RUNNING_KEY = "rating_v2"
_RUNNING: set[str] = set()


def _claim(scan_type: str) -> bool:
    # Preview and apply share the one engine lock: an apply must never run while
    # the preview is still reading the same catalogue.
    with _APPLY_LOCK:
        if _RUNNING_KEY in _RUNNING:
            return False
        _RUNNING.add(_RUNNING_KEY)
        return True


def _release(scan_type: str) -> None:
    with _APPLY_LOCK:
        _RUNNING.discard(_RUNNING_KEY)


def _write_progress(
    scan_type: str,
    progress_file: str,
    *,
    running: bool,
    percent: float,
    detail: str,
    status: str | None = None,
    result: dict[str, Any] | None = None,
    error: str = "",
    alias_scan_type: str | None = None,
    alias_progress_file: str | None = None,
    extra_fields: dict[str, Any] | None = None,
) -> None:
    try:
        from services.scanning.scan_state import write_progress_with_current_artist

        extra: dict[str, Any] = {
            "mode": scan_type,
            "status": status or ("running" if running else "complete"),
            "percent_complete": max(0.0, min(100.0, float(percent))),
            "current_stage": "Rating V2",
            "current_item": detail,
        }
        # ⭐ ITEM COUNTS FOR THE DASHBOARD. Its progress header renders
        # ``processed_items``/``total_items``; without them a long V2 job showed
        # "0/?" for its whole duration.
        if extra_fields:
            extra.update(extra_fields)
        if result is not None:
            extra["resync_result"] = result
        if error:
            extra["error"] = error
        write_progress_with_current_artist(
            progress_file, scan_type, running, extra=extra
        )
        # The Config page's existing Star Rating Resync card polls the
        # ``star_resync`` row. When V2 was selected from that card, mirror the
        # frame so its poller (and the dashboard) still see the job.
        if alias_scan_type and alias_progress_file:
            write_progress_with_current_artist(
                alias_progress_file, alias_scan_type, running, extra=extra
            )
    except Exception as exc:
        logger.debug("Rating V2 progress write failed", error=str(exc))


def _progress_is_stale(state: dict[str, Any], stale_after: float = 15 * 60) -> bool:
    if not state.get("is_running"):
        return False
    raw = str(state.get("last_updated") or "").strip()
    if not raw:
        return False
    try:
        updated = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    now = datetime.now(updated.tzinfo) if updated.tzinfo else datetime.now()
    return (now - updated).total_seconds() > stale_after


def is_rating_v2_running(preview: bool | None = None) -> bool:
    from services.scanning.scan_state import read_progress_file

    keys = (
        [(SCAN_TYPE_PREVIEW, PROGRESS_PREVIEW)]
        if preview is True
        else [(SCAN_TYPE_APPLY, PROGRESS_APPLY)]
        if preview is False
        else [(SCAN_TYPE_PREVIEW, PROGRESS_PREVIEW), (SCAN_TYPE_APPLY, PROGRESS_APPLY)]
    )
    if _RUNNING_KEY in _RUNNING:
        return True
    for scan_type, path in keys:
        try:
            state = read_progress_file(path) or {}
        except Exception:
            state = {}
        if state.get("is_running") and not _progress_is_stale(state):
            return True
    return False


def get_rating_v2_status(preview: bool) -> dict[str, Any]:
    from services.scanning.scan_state import read_progress_file

    scan_type = SCAN_TYPE_PREVIEW if preview else SCAN_TYPE_APPLY
    path = PROGRESS_PREVIEW if preview else PROGRESS_APPLY
    try:
        state = read_progress_file(path) or {}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    if not state:
        return {"ok": True, "is_running": False, "status": "idle"}
    return {"ok": True, **state}


def _db_outage_max_wait() -> float:
    try:
        return float(os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600") or 600)
    except (TypeError, ValueError):
        return 600.0


def _is_db_retryable(exc: BaseException) -> bool:
    if type(exc).__name__ == "DatabaseUnavailable":
        return True
    try:
        from services.popularity.rating_v2.service import _is_retryable_write_error

        if _is_retryable_write_error(exc):
            return True
    except Exception:
        pass
    text = str(exc or "").lower()
    return any(
        marker in text
        for marker in (
            "database unavailable",
            "recovery mode",
            "recovering from a restart",
            "server closed the connection",
            "connection to server",
            "connection refused",
            "the database system is",
        )
    )


def _wait_for_db_recovery(attempt: int, started_at: float) -> bool:
    """Wait for the DB breaker/gap; False when the outage cap is reached."""
    from db.engine import is_db_outage_active, wait_for_db_available

    max_wait = _db_outage_max_wait()
    elapsed = time.monotonic() - started_at
    remaining = max_wait - elapsed
    if max_wait <= 0 or remaining <= 0:
        return False
    if is_db_outage_active():
        return bool(wait_for_db_available(timeout_seconds=remaining))
    # The breaker has not opened but the operation still failed transiently:
    # back off rather than spinning against the same recovering server.
    time.sleep(min(30.0, 2.0 ** min(attempt, 4)))
    return time.monotonic() - started_at < max_wait


def start_rating_v2(
    *,
    preview: bool = True,
    artist: str | None = None,
    album: str | None = None,
    alias_scan_type: str | None = None,
    alias_progress_file: str | None = None,
) -> dict[str, Any]:
    cfg = get_rating_v2_config()
    if not cfg.get("enabled") and preview is False:
        return {"ok": False, "error": "Rating Engine V2 is disabled (V1 rollback is active)."}

    # A Navidrome import can change track IDs and metadata while Rating V2 is
    # reading the catalogue; running both at once also saturates the DB pool.
    # Refuse rather than persist diagnostics against a catalogue that is moving.
    try:
        from services.navidrome.import_gate import is_import_running

        if is_import_running():
            return {
                "ok": False,
                "error": (
                    "A Navidrome import is running — wait for it to finish before "
                    "running Rating V2."
                ),
            }
    except Exception:
        pass
    # The same applies to an active popularity/artist scan: its finalise pass
    # runs its own whole-library Rating V2 pass, and starting a manual preview
    # or apply at the same time made multiple 70k-track raters compete for the
    # DB and the catalogue lock.
    try:
        from services.scanning.pipelines.popularity_pipeline import (
            is_popularity_scan_active,
        )

        if is_popularity_scan_active():
            return {
                "ok": False,
                "error": (
                    "A scan is running — wait for it to finish before running "
                    "Rating V2."
                ),
            }
    except Exception:
        pass

    scan_type = SCAN_TYPE_PREVIEW if preview else SCAN_TYPE_APPLY
    progress_file = PROGRESS_PREVIEW if preview else PROGRESS_APPLY
    if not _claim(scan_type):
        return {"ok": True, "started": False, "already_running": True}

    from services.popularity.rating_v2.engine_lock import (
        release_rating_v2_engine,
        try_acquire_rating_v2_engine,
    )

    if not try_acquire_rating_v2_engine():
        _release(scan_type)
        return {"ok": True, "started": False, "already_running": True}

    _write_progress(
        scan_type,
        progress_file,
        running=True,
        percent=1.0,
        detail="Loading scored tracks…",
        status="running",
        alias_scan_type=alias_scan_type,
        alias_progress_file=alias_progress_file,
    )

    def _progress(percent: float, detail: str, extra_fields: dict | None = None) -> None:
        _write_progress(
            scan_type,
            progress_file,
            running=True,
            percent=percent,
            detail=detail,
            status="running",
            alias_scan_type=alias_scan_type,
            alias_progress_file=alias_progress_file,
            extra_fields=extra_fields,
        )

    try:
        from helpers.logging_config import log_unified

        log_unified(
            "[RATING_V2] Preview started — snapshot only"
            if preview else
            "[RATING_V2] Apply started — ratings, files and Navidrome"
        )
    except Exception:
        pass

    def _run() -> None:
        def _execute_once() -> dict[str, Any]:
            if preview:
                return run_rating_v2(
                    artist=artist,
                    album=album,
                    apply=False,
                    config=cfg,
                    progress=_progress,
                    persist_diagnostics=False,
                    _engine_lock_held=True,
                )

            from helpers.config_helpers import get_star_resync_config

            sr = get_star_resync_config()
            _apply_cfg = cfg.get("apply") or {}
            from services.scanning.navidrome_rescan_service import defer_rescan

            with defer_rescan("rating v2 apply"):
                result = run_rating_v2(
                    artist=artist,
                    album=album,
                    apply=True,
                    write_file_tags=bool(
                        _apply_cfg.get("write_file_tags", sr.get("write_file_tags"))
                    ),
                    sync_navidrome=bool(
                        _apply_cfg.get("sync_navidrome", sr.get("sync_navidrome"))
                    ),
                    config=cfg,
                    progress=_progress,
                    persist_diagnostics=bool(
                        _apply_cfg.get("persist_diagnostics", True)
                    ),
                    _engine_lock_held=True,
                )
            # Ratings are committed by run_rating_v2. Rebuild the generated
            # playlists from the new DB state before reporting complete:
            # additive refreshes left tracks that had dropped below 4★ in
            # Top Tracks / Essential Collections.
            try:
                from helpers.logging_config import log_unified
                from services.popularity.star_resync_service import (
                    _refresh_generated_playlists,
                )

                log_unified("[RATING_V2] Rebuilding generated playlists from committed ratings…")
                result["playlists"] = _refresh_generated_playlists(artist=artist)
                log_unified(
                    "[RATING_V2] Playlist rebuild complete "
                    f"essential={result['playlists'].get('essential', 0)} "
                    f"global={result['playlists'].get('global', False)}"
                )
            except Exception as _pl_exc:
                logger.warning(
                    "Rating V2 applied but playlist rebuild failed",
                    error=str(_pl_exc),
                )
                try:
                    from helpers.logging_config import log_unified

                    log_unified(f"[RATING_V2] Playlist rebuild failed: {_pl_exc}")
                except Exception:
                    pass
            return result

        try:
            _outage_started: float | None = None
            _retry_attempt = 0
            while True:
                try:
                    result = _execute_once()
                    break
                except Exception as exc:
                    if not _is_db_retryable(exc):
                        raise
                    if _outage_started is None:
                        _outage_started = time.monotonic()
                    _write_progress(
                        scan_type,
                        progress_file,
                        running=True,
                        percent=5.0,
                        detail="Database unavailable — waiting to resume Rating V2…",
                        status="running",
                        alias_scan_type=alias_scan_type,
                        alias_progress_file=alias_progress_file,
                    )
                    if not _wait_for_db_recovery(_retry_attempt, _outage_started):
                        raise
                    _retry_attempt += 1
                    logger.warning(
                        "Rating V2 interrupted by database outage; resuming",
                        attempt=_retry_attempt,
                        error=str(exc),
                    )
                    continue

            _held_note = ""
            _held = int(result.get("confidence_held", 0) or 0)
            if _held:
                _held_note = f" ({_held:,} held by confidence gate)"
            try:
                from helpers.logging_config import log_unified

                log_unified(
                    f"[RATING_V2] {'Preview' if preview else 'Apply'} complete — "
                    f"changed={result.get('changed', 0)}, "
                    f"tracks={result.get('tracks', 0)}{_held_note}"
                )
            except Exception:
                pass
            _write_progress(
                scan_type,
                progress_file,
                running=False,
                percent=100.0,
                detail=(
                    f"{result.get('changed', 0)} rating(s) "
                    + ("would change" if preview else "changed")
                    + f" across {result.get('tracks', 0)} track(s)"
                    + _held_note
                ),
                status="complete",
                result={**result, "dry_run": bool(preview)},
                alias_scan_type=alias_scan_type,
                alias_progress_file=alias_progress_file,
                # Counts must be FINAL (done == total), not whatever the last
                # throttled batch reported, or the dashboard header keeps the
                # pre-completion figure next to a 100% bar.
                extra_fields={
                    "processed_items": int(result.get("tracks", 0) or 0),
                    "total_items": int(result.get("tracks", 0) or 0),
                },
            )
        except Exception as exc:
            logger.error("Rating V2 job failed", error=str(exc), exc_info=True)
            _write_progress(
                scan_type,
                progress_file,
                running=False,
                percent=0.0,
                detail="Rating V2 failed",
                status="failed",
                error=str(exc),
                alias_scan_type=alias_scan_type,
                alias_progress_file=alias_progress_file,
            )
        finally:
            release_rating_v2_engine()
            _release(scan_type)

    try:
        threading.Thread(
            target=_run,
            name="rating-v2-preview" if preview else "rating-v2-apply",
            daemon=True,
        ).start()
    except Exception:
        release_rating_v2_engine()
        _release(scan_type)
        raise
    return {
        "ok": True,
        "started": True,
        "preview": preview,
        "engine": "v2",
        "message": (
            "Rating V2 preview started — progress appears on the dashboard."
            if preview
            else "Rating V2 apply started — progress appears on the dashboard."
        ),
    }

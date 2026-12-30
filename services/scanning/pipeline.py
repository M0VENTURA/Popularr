"""Scan Pipeline Orchestration

High-level orchestration for library and Navidrome scanning operations.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from typing import Any, Callable
import structlog

from helpers.logging_config import log_unified
from services.scanning.scan_history_service import record_scan
from services.scanning.scan_state import (
    get_navidrome_progress_path,
    get_library_progress_path,
    get_navidrome_checkpoint_path,
    get_scan_progress_path,
    write_progress_with_current_artist,
    is_stop_requested,
    save_artist_scan_checkpoint,
    load_scan_checkpoint,
    clear_scan_checkpoint,
    mark_navidrome_first_full_import_complete,
    get_library_checkpoint_path,
    clear_stop_request,
)
from services.scanning.navidrome_scan_service import build_artist_index
from services.scanning.navidrome_import import (
    pre_import_sync_album_artists,
    scan_artist_to_db,
)
from services.popularity.pipeline import run_popularity_scan

logger = structlog.get_logger(__name__)

#: Crash-recovery wait for the legacy full-library loop; tests set this to 1s.
_DB_OUTAGE_MAX_WAIT_SECONDS = float(
    os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600") or 600
)

# Display names for the album loop's stage bands. The status bar shows these,
# and until now the SCAN LOG said nothing at all about a band change — so an
# operator watching "Singles Detection" in the bar saw a silent Scanner tab and
# had to open the raw info log to prove the stage was doing anything.
_STAGE_LABELS = {
    "metadata": "Metadata",
    "popularity": "Popularity",
    "singles": "Singles Detection",
}

_ARTIST_INDEX_CACHE_LOCK = threading.Lock()
_ARTIST_INDEX_CACHE: dict[str, Any] = {"ts": 0.0, "index": None}
_ARTIST_INDEX_CACHE_TTL_SECONDS = 300.0


def _get_cached_artist_index() -> dict[str, Any]:
    """Return the Navidrome artist index with a short TTL cache to avoid repeated full fetches."""
    now = time.monotonic()
    with _ARTIST_INDEX_CACHE_LOCK:
        cached = _ARTIST_INDEX_CACHE.get("index")
        ts = float(_ARTIST_INDEX_CACHE.get("ts") or 0.0)
        if isinstance(cached, dict) and cached and (now - ts) < _ARTIST_INDEX_CACHE_TTL_SECONDS:
            return cached
    index = build_artist_index() or {}
    if index:
        with _ARTIST_INDEX_CACHE_LOCK:
            _ARTIST_INDEX_CACHE["index"] = index
            _ARTIST_INDEX_CACHE["ts"] = time.monotonic()
    return index


def stage_for_album_index(album_index: int, total_albums: int) -> str:
    """Map an album's position in the loop to its stage band.

    The artist pipeline runs one combined pass, so the bands stand in for the
    four dashboard stages: the first quarter of albums reads "Metadata", the
    middle half "Popularity" and the last quarter "Singles Detection".
    """
    band = max(1, (total_albums + 3) // 4)
    if album_index < band:
        return "metadata"
    if album_index >= (total_albums or 1) - band:
        return "singles"
    return "popularity"


def announce_stage_change(
    stage: str,
    state: dict[str, Any],
    artist_name: str,
    item: str | None = None,
) -> None:
    """Log a stage-band transition exactly once per artist.

    ``state`` carries ``last_stage``; the caller fires per track as well as per
    album, so without this the log would repeat the same line hundreds of times.
    """
    if stage == state.get("last_stage"):
        return
    state["last_stage"] = stage
    log_unified(
        f"[SCAN_PIPELINE] Stage: {_STAGE_LABELS.get(stage, stage)}"
        f" — {artist_name} / {item or ''}"
    )

# Runtime state & concurrency guard
scan_process_navidrome: dict[str, Any] | None = None
_artist_scan_lock = threading.Lock()
_running_artists: set[str] = set()


def _try_claim_artist(artist_name: str) -> bool:
    key = str(artist_name or "").strip().lower()
    if not key:
        return False
    with _artist_scan_lock:
        if key in _running_artists:
            return False
        _running_artists.add(key)
        return True


def _release_artist(artist_name: str) -> None:
    key = str(artist_name or "").strip().lower()
    with _artist_scan_lock:
        _running_artists.discard(key)


def run_artist_scan_pipeline(
    artist_name: str,
    force: bool = False,
    progress_callback: Callable[[str, int, int, str | None, float | None], None] | None = None,
    freshness_verified: bool | None = None,
    scan_options: dict[str, Any] | None = None,
) -> Any:
    if not _try_claim_artist(artist_name):
        log_unified(f"⏭️ Artist scan already running for: {artist_name} — skipping duplicate trigger")
        return None
    # ⭐ ONE RESCAN PER ARTIST, NOT PER ALBUM/PLAYLIST. Metadata writes and
    # playlist syncs during this artist's pass mark a rescan as required; the
    # batch holds them until the artist finishes, then sends at most one. A full
    # library scan calls this per artist, so it flushes after each artist; a
    # single-artist scan flushes once at the end.
    try:
        from services.scanning.navidrome_rescan_service import defer_rescan

        _rescan_batch = defer_rescan(f"artist scan: {artist_name}")
    except Exception:
        _rescan_batch = None
    try:
        if _rescan_batch is not None:
            _rescan_batch.__enter__()
        return _run_artist_scan_pipeline_inner(
            artist_name,
            force,
            progress_callback=progress_callback,
            freshness_verified=freshness_verified,
            scan_options=scan_options,
        )
    finally:
        try:
            if _rescan_batch is not None:
                _rescan_batch.__exit__(None, None, None)
        finally:
            _release_artist(artist_name)


def _run_artist_scan_pipeline_inner(
    artist_name: str,
    force: bool = False,
    progress_callback: Callable[[str, int, int, str | None, float | None], None] | None = None,
    freshness_verified: bool | None = None,
    scan_options: dict[str, Any] | None = None,
) -> Any:
    def _cb(stage: str, idx: int, total: int, item: str | None = None, track_fraction: float | None = None) -> None:
        if callable(progress_callback):
            try:
                progress_callback(stage, idx, total, item or artist_name, track_fraction)
            except Exception:
                pass

    if callable(progress_callback):
        _cb("metadata", 0, 1, artist_name)

    if callable(progress_callback):
        import_progress_file: str | None = None
        popularity_progress_file: str | None = None
        stop_progress_file = get_scan_progress_path("full_scan")
    else:
        import_progress_file = "navidrome_scan"
        popularity_progress_file = "popularity_scan"
        stop_progress_file = None

    log_unified(f"[SCAN_PIPELINE] Starting artist pipeline: {artist_name} (force={force})")
    try:
        from db.engine import (
            DatabaseUnavailable,
            db_outage_retry_after,
            is_db_outage_active,
        )
    except Exception:  # pragma: no cover - engine import must exist
        DatabaseUnavailable = RuntimeError  # type: ignore[assignment,misc]
        is_db_outage_active = lambda: False  # type: ignore[assignment]
        db_outage_retry_after = lambda: 0.0  # type: ignore[assignment]

    try:
        record_scan("artist", "started", message=f"Artist scan: {artist_name}", artist=artist_name)
    except DatabaseUnavailable:
        raise
    except Exception as e:
        logger.debug("Failed to record scan start (DB may be offline)", error=str(e))
    
    try:
        from db.repositories.scan_repository import lookup_artist_id
        artist_id = lookup_artist_id(artist_name)
        
        if not artist_id:
            try:
                from helpers.text_utils import normalize_artist_key as _norm_key
                index = _get_cached_artist_index()
                target_key = _norm_key(artist_name)
                for _name, _info in index.items():
                    if _info.get("id") and _norm_key(_name) == target_key:
                        artist_id = str(_info.get("id"))
                        log_unified(f"[SCAN_PIPELINE] Resolved Navidrome artist id for '{artist_name}' from index")
                        break
            except Exception as _idx_exc:
                logger.debug("[SCAN_PIPELINE] Navidrome index fallback failed", artist=artist_name, error=str(_idx_exc))

        if artist_id:
            scan_artist_to_db(
                artist_name,
                artist_id,
                verbose=True,
                force=force,
                diff_mode=True,  # Enable differential mode for performance
                progress_file=import_progress_file or stop_progress_file,
                # A full scan verifies Navidrome once and vouches for every
                # artist; a targeted scan leaves this None so it verifies here.
                freshness_verified=freshness_verified,
            )
            if is_db_outage_active():
                raise DatabaseUnavailable(db_outage_retry_after())
        else:
            log_unified(f"Navidrome import skipped for '{artist_name}' (no Navidrome artist ID found)")

        # Remembers the band already announced for THIS artist run so the log
        # gets one line per stage instead of one per track.
        _stage_state: dict[str, Any] = {}

        def _stage_band_cb(album_index: int, total_albums: int, current_item: str | None = None, track_fraction: float | None = None) -> None:
            stage = stage_for_album_index(album_index, total_albums)
            announce_stage_change(stage, _stage_state, artist_name, current_item)
            _cb(stage, album_index, total_albums, current_item, track_fraction)

        _pop_result = run_popularity_scan(
            verbose=True,
            force=force,
            artist_filter=artist_name,
            progress_file=popularity_progress_file,
            stop_progress_file=stop_progress_file,
            progress_callback=_stage_band_cb,
            clear_stop=False,
            **(scan_options or {}),
        )
        # The popularity pass catches per-album errors internally; if the
        # shared breaker opened, do NOT report this artist as complete.
        if is_db_outage_active():
            raise DatabaseUnavailable(db_outage_retry_after())
        # A user stop/cancel is NOT "Artist scan complete": skip the
        # remaining stages and do not checkpoint the artist as finished.
        if _pop_result is False:
            log_unified(f"Artist scan stopped: {artist_name}")
            try:
                record_scan(
                    "artist",
                    "stopped",
                    message=f"Artist scan stopped: {artist_name}",
                    artist=artist_name,
                )
            except Exception:
                pass
            return False

        # ⭐ ``features.run_essentia`` is the operator's switch. This pass used
        # to run regardless, so a full scan paid the Essentia setup (and any
        # missing-track analysis) even when the feature was off. The standalone
        # Essentia button still runs it explicitly.
        try:
            from helpers.config_helpers import get_feature

            _essentia_enabled = bool(get_feature("run_essentia", False))
        except Exception:
            _essentia_enabled = False

        if _essentia_enabled and not bool((scan_options or {}).get("skip_essentia")):
            _stage_selection = bool((scan_options or {}).get("stage_selection"))
            _force_essentia = bool(force) and (
                not _stage_selection
                or bool((scan_options or {}).get("force_essentia"))
            )
            if callable(progress_callback):
                _cb("essentia", 0, 1, artist_name)
            try:
                from services.scanning.pipelines.essentia_scanner import run_essentia_mood_scan
                run_essentia_mood_scan(artist_filter=artist_name, force=_force_essentia)
            except Exception as exc:
                logger.debug("[SCAN_PIPELINE] Essentia scan skipped", artist=artist_name, error=str(exc))

            if callable(progress_callback):
                _cb("essentia", 1, 1, artist_name)
        else:
            logger.debug(
                "[SCAN_PIPELINE] Essentia skipped — features.run_essentia is off",
                artist=artist_name,
            )

        save_artist_scan_checkpoint(artist_name)
        log_unified(f"Artist scan complete: {artist_name}")
        try:
            record_scan("artist", "completed", message=f"Artist scan complete: {artist_name}", artist=artist_name)
        except Exception:
            pass

    except DatabaseUnavailable:
        # Infrastructure, not this artist: let the caller pause/retry.
        raise
    except Exception as exc:
        log_unified(f"Artist scan failed: {exc}")
        try:
            record_scan("artist", "failed", message=f"Artist scan failed: {exc}", artist=artist_name)
        except Exception as db_exc:
            logger.error("Could not record failure to DB (DB likely down)", error=str(db_exc))
            # If the database is offline, re-raise the exception so the caller (full library scan)
            # knows it was a fatal infrastructure error, not just a bad track/API timeout.
            if "OperationalError" in str(exc) or "connection" in str(exc).lower():
                raise


def start_library_scan(
    artist_filter: str | None = None,
    resume: bool = True,
    force: bool = False,
    restart: bool = False,
) -> dict[str, Any]:
    if restart or not resume:
        clear_scan_checkpoint()

    if artist_filter:
        try:
            run_artist_scan_pipeline(artist_filter, force=force)
        except Exception as exc:
            logger.error("Artist scan failed", artist=artist_filter, error=str(exc))
            return {"success": False, "message": f"Artist scan failed: {exc}"}
        return {"success": True, "message": f"Scan started for artist: {artist_filter}"}

    try:
        run_full_library_scan(force=force, restart=restart)
    except Exception as exc:
        logger.error("Full library scan failed", error=str(exc))
        return {"success": False, "message": f"Full scan failed: {exc}"}

    return {"success": True, "message": "Full library scan started"}


def _validated_resume_artist(
    artists: list[tuple[str, Any]],
    checkpoint_path: str | None,
    force: bool,
    restart: bool = False,
) -> str | None:
    if restart:
        return None

    checkpoint = load_scan_checkpoint(checkpoint_path)
    resume_from = checkpoint.get("last_scanned_artist")
    if not resume_from:
        return None

    index_names = {str(name) for name, _ in artists}
    if resume_from not in index_names:
        log_unified(f"Full library scan - resume artist '{resume_from}' not found; starting from beginning")
        try:
            clear_scan_checkpoint(checkpoint_path)
        except Exception as exc:
            logger.debug("[SCAN_PIPELINE] Could not clear stale checkpoint", error=str(exc))
        return None
    return str(resume_from)


def run_full_library_scan(force: bool = False, restart: bool = False):
    progress = get_library_progress_path()
    checkpoint_path = get_library_checkpoint_path()

    try:
        from services.scanning.scan_state import clear_stop_request

        for _top_level_st in (
            "library",
            "full_scan",
            "navidrome_scan",
            "popularity_scan",
            "singles_scan",
        ):
            clear_stop_request(_top_level_st)
    except Exception as exc:
        logger.debug("[SCAN_PIPELINE] Stop-flag clear failed", error=str(exc))

    try:
        record_scan("full", "started", message="Full library scan")
    except Exception:
        pass

    # ⭐ This legacy path ran the artist pipeline per artist WITHOUT deferring
    # the global playlist rebuild, so every artist's popularity pass would
    # reconcile the curated playlists (two full-library queries + a playlist
    # listing per playlist, per artist). Defer it to the end, exactly like the
    # dashboard "All" scan.
    try:
        from services.popularity.scan_scope import defer_global_playlists, defer_rating_v2

        defer_global_playlists()
        defer_rating_v2()
    except Exception as exc:
        logger.debug("[SCAN_PIPELINE] Could not defer global playlists/V2", error=str(exc))

    _completed = False
    _stopped = False
    _aborted = False
    _failure_message: str | None = None

    # Same one-shot freshness proof as the dashboard "All" scan: without it
    # every artist import in this loop verified Navidrome again (and, while any
    # row was dirty, triggered and WAITED for a remote scan per artist).
    _freshness_verified: bool | None = None
    try:
        from services.scanning.pipelines.navidrome_pipeline import (
            ensure_navidrome_import_freshness,
        )
        from services.scanning.scan_state import get_scan_checkpoint_path

        if ensure_navidrome_import_freshness(
            get_scan_checkpoint_path("navidrome_scan")
        ):
            _freshness_verified = True
    except Exception as exc:
        logger.debug(
            "[SCAN_PIPELINE] One-shot Navidrome freshness check failed",
            error=str(exc),
        )

    try:
        write_progress_with_current_artist(progress, "library_scan", True)
        
        # Pull raw artists and sort them strictly and case-insensitively alphabetically A-Z
        raw_artists = list((build_artist_index() or {}).items())
        artists = sorted(raw_artists, key=lambda x: str(x[0]).lower())

        resume_from = _validated_resume_artist(artists, checkpoint_path, force, restart)
        resume_mode = bool(resume_from)

        for name, _data in artists:
            if resume_mode:
                if name == resume_from:
                    resume_mode = False
                continue

            if is_stop_requested(progress):
                log_unified("Scan stopped by user")
                _stopped = True
                break

            try:
                from db.engine import (
                    DatabaseUnavailable,
                    db_outage_retry_after,
                    is_db_outage_active,
                    wait_for_db_available,
                )
            except Exception:  # pragma: no cover
                DatabaseUnavailable = RuntimeError  # type: ignore[assignment,misc]
                is_db_outage_active = lambda: False  # type: ignore[assignment]
                db_outage_retry_after = lambda: 0.0  # type: ignore[assignment]
                wait_for_db_available = lambda **_: True  # type: ignore[assignment]

            write_progress_with_current_artist(progress, "library_scan", True, current_artist=name)

            while True:
                if is_db_outage_active():
                    log_unified(
                        f"[SCAN_PIPELINE] Database unavailable before '{name}' — "
                        f"pausing (retry in {db_outage_retry_after():.0f}s)"
                    )
                    if not wait_for_db_available(timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS):
                        log_unified("🛑 Database did not recover — aborting full library scan")
                        _stopped = True
                        _aborted = True
                        _failure_message = "Database unavailable"
                        break
                try:
                    _artist_result = run_artist_scan_pipeline(
                        name,
                        force=force,
                        freshness_verified=_freshness_verified,
                    )
                    if _artist_result is False:
                        _stopped = True
                        break
                    if is_db_outage_active():
                        # The artist pipeline swallowed the DB failure; pause and
                        # retry THIS artist rather than checkpointing past it.
                        if not wait_for_db_available(timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS):
                            log_unified("🛑 Database did not recover — aborting full library scan")
                            _stopped = True
                            _aborted = True
                            _failure_message = "Database unavailable"
                            break
                        continue
                    break
                except DatabaseUnavailable:
                    log_unified(
                        f"[SCAN_PIPELINE] Database unavailable during '{name}' — "
                        "pausing, then retrying the same artist"
                    )
                    if not wait_for_db_available(timeout_seconds=_DB_OUTAGE_MAX_WAIT_SECONDS):
                        log_unified("🛑 Database did not recover — aborting full library scan")
                        _stopped = True
                        _aborted = True
                        _failure_message = "Database unavailable"
                        break
                    continue
                except Exception as exc:
                    # 🚨 CRITICAL: Catch fatal database disconnections and abort immediately
                    # to prevent ruining the scan progress checkpoint file.
                    if (
                        "OperationalError" in str(exc)
                        or "connection" in str(exc).lower()
                        or is_db_outage_active()
                    ):
                        log_unified("🛑 CRITICAL: Database connection lost. Aborting full library scan to protect checkpoint data.")
                        logger.exception("Database offline. Aborting full scan.")
                        _stopped = True
                        _aborted = True
                        _failure_message = "Database connection lost"
                        break

                    logger.exception("[SCAN_PIPELINE] Artist scan crashed (continuing)", artist=name, error=str(exc))
                    log_unified(f"Artist scan failed for '{name}': {exc} — continuing")
                    break

            if _stopped:
                break

            save_artist_scan_checkpoint(name, checkpoint_path)
            
            # Brief inter-artist pacing guard to clear socket connection pools and avoid rate locks
            time.sleep(0.25)

        if _aborted:
            _final_status = "error"
            _final_message = f"Full library scan aborted: {_failure_message or 'database unavailable'}"
        elif _stopped:
            _final_status = "stopped"
            _final_message = "Full library scan stopped by user"
        else:
            _final_status = "complete"
            _final_message = "Full library scan complete"

        # ⚠️ ONLY a completed scan clears its checkpoint. A stop, a database
        # outage or a failure keeps it for the next resume.
        if _final_status == "complete":
            clear_scan_checkpoint(checkpoint_path)
        else:
            log_unified(
                "Full library scan did not complete — keeping the artist checkpoint "
                "for the next resume"
            )
        _completed = _final_status == "complete"
        write_progress_with_current_artist(
            progress,
            "library",
            False,
            extra={
                "status": _final_status,
                "message": _final_message,
                "exit_code": 0 if _completed else 1,
                "percent_complete": 100 if _completed else 0,
            },
        )
        log_unified(_final_message)
        try:
            record_scan(
                "full",
                "completed" if _completed else "failed",
                message=_final_message,
            )
        except Exception:
            pass

    except Exception as exc:
        _failure_message = f"Full scan failed: {exc}"
        log_unified(_failure_message)
        write_progress_with_current_artist(
            progress,
            "library",
            False,
            extra={
                "status": "error",
                "message": _failure_message,
                "error": str(exc),
                "exit_code": 1,
            },
        )
        try:
            record_scan("full", "failed", message=_failure_message)
        except Exception:
            pass

    finally:
        # Clear the deferral UNCONDITIONALLY (a stale flag would suppress the
        # playlist rebuild of every later targeted scan). Rebuild once for a
        # completed scan; a stopped/failed scan's playlists are caught up next
        # run, matching the dashboard "All" scan.
        try:
            from services.popularity.scan_scope import (
                resume_global_playlists,
                resume_rating_v2,
            )

            try:
                _v2_had_pending = resume_rating_v2()
            except Exception:
                _v2_had_pending = False
            if _completed and _v2_had_pending:
                try:
                    import time as _v2_time

                    from helpers.config_helpers import (
                        get_rating_v2_config,
                        get_star_resync_config,
                    )
                    from services.popularity.rating_v2.service import run_rating_v2

                    _v2_cfg = get_rating_v2_config()
                    if _v2_cfg.get("enabled"):
                        _apply_cfg = _v2_cfg.get("apply") or {}
                        _sr_cfg = get_star_resync_config()
                        _v2_kwargs = {
                            "apply": True,
                            "write_file_tags": bool(
                                _apply_cfg.get(
                                    "write_file_tags",
                                    _sr_cfg.get("write_file_tags"),
                                )
                            ),
                            "sync_navidrome": bool(
                                _apply_cfg.get(
                                    "sync_navidrome",
                                    _sr_cfg.get("sync_navidrome"),
                                )
                            ),
                            "config": _v2_cfg,
                            "persist_diagnostics": bool(
                                _apply_cfg.get("persist_diagnostics", True)
                            ),
                        }
                        _v2_result: dict[str, Any] = {}
                        for _attempt in range(3):
                            _v2_result = run_rating_v2(**_v2_kwargs)
                            _err = str(
                                (_v2_result or {}).get("error")
                                if isinstance(_v2_result, dict)
                                else ""
                            )
                            if not (
                                isinstance(_v2_result, dict)
                                and _v2_result.get("ok") is False
                                and any(
                                    marker in _err.lower()
                                    for marker in (
                                        "another rating writer",
                                        "catalogue mutation",
                                        "lock",
                                    )
                                )
                            ):
                                break
                            if _attempt < 2:
                                _v2_time.sleep(1.0 * (_attempt + 1))
                        logger.info(
                            "[SCAN_PIPELINE] Deferred Rating V2 whole-library pass finished",
                            ok=bool((_v2_result or {}).get("ok", True)),
                            changed=(_v2_result or {}).get("changed", 0),
                        )
                except Exception as _v2_exc:
                    logger.warning(
                        "[SCAN_PIPELINE] Deferred Rating V2 pass failed",
                        error=str(_v2_exc),
                    )

            if _completed:
                # ⚠️ THE ISRC SYNC WAS MISSING ON THIS PATH ENTIRELY.
                #
                # Every artist's ``finalise_scan`` skips ``_sync_isrc_popularity``
                # while playlists are deferred (see the guard in
                # ``finalise_scan``), and the dashboard "All" scan calls it here
                # from ``popularity_pipeline``. This older full-library entry
                # point deferred the same way but never called the sync, so ISRC
                # popularities were simply never propagated on a scan started
                # from here. Run it BEFORE clearing the deferral, for the same
                # straggler reason as the other path.
                from services.popularity.stages.finalise_stage import (
                    _run_global_playlist_rebuild,
                    _sync_isrc_popularity,
                    invalidate_genre_playlist_rows,
                )

                try:
                    _isrc_updated, _isrc_affected = _sync_isrc_popularity()
                    if _isrc_updated:
                        invalidate_genre_playlist_rows()
                        logger.info(
                            "[SCAN_PIPELINE] ISRC sync: %s track(s) updated", _isrc_updated
                        )
                except Exception as _isrc_exc:
                    logger.debug("[SCAN_PIPELINE] End-of-scan ISRC sync failed: %s", _isrc_exc)

            resume_global_playlists()
            if _completed:
                _run_global_playlist_rebuild({}, force=True)
        except Exception as exc:
            logger.debug(
                "[SCAN_PIPELINE] End-of-scan playlist rebuild failed", error=str(exc)
            )


def start_boot_navidrome_import():
    global scan_process_navidrome

    def run():
        global scan_process_navidrome
        progress = get_navidrome_progress_path()
        checkpoint_path = get_navidrome_checkpoint_path()

        try:
            from services.scanning.navidrome_scan_service import get_nav_client
            from services.scanning.pipelines.navidrome_pipeline import (
                sync_remote_navidrome_before_import,
            )

            try:
                nav_client = get_nav_client()
            except Exception as exc:
                logger.warning("Boot Navidrome import: client unavailable", error=str(exc))
                write_progress_with_current_artist(
                    progress,
                    "navidrome_scan",
                    False,
                    extra={"status": "error", "error": str(exc), "exit_code": 1},
                )
                return
            if not sync_remote_navidrome_before_import(
                nav_client,
                checkpoint_file=checkpoint_path,
                use_dirty_state=True,
            ):
                write_progress_with_current_artist(
                    progress,
                    "navidrome_scan",
                    False,
                    extra={
                        "status": "deferred",
                        "message": "Remote Navidrome scan could not be verified",
                        "exit_code": 0,
                    },
                )
                return

            write_progress_with_current_artist(progress, "navidrome_scan", True)
            pre_import_sync_album_artists()
            
            # Also sort alphabetical for the boot import pass
            raw_artists = list((build_artist_index() or {}).items())
            artists = sorted(raw_artists, key=lambda x: str(x[0]).lower())
            _boot_success = True

            for name, data in artists:
                if is_stop_requested(progress):
                    log_unified("Boot scan stopped by user")
                    _boot_success = False
                    break

                write_progress_with_current_artist(progress, "navidrome_scan", True, current_artist=name)

                artist_id = data.get("id")
                if not artist_id:
                    continue

                try:
                    # Enabled diff_mode here to make startup imports significantly faster
                    _result = scan_artist_to_db(
                        name,
                        artist_id,
                        diff_mode=True,
                        client=nav_client,
                        freshness_verified=True,
                    )
                    if isinstance(_result, dict) and (
                        _result.get("success") is False
                        or int(_result.get("metadata_conflicts") or 0) > 0
                    ):
                        _boot_success = False
                except Exception as exc:
                    _boot_success = False
                    if "OperationalError" in str(exc) or "connection" in str(exc).lower():
                        log_unified("🛑 CRITICAL: Database connection lost during boot import. Aborting.")
                        break
                    logger.debug("Boot artist import failed", artist=name, error=str(exc))

                save_artist_scan_checkpoint(name, checkpoint_path)

            if not _boot_success:
                write_progress_with_current_artist(
                    progress,
                    "navidrome_scan",
                    False,
                    extra={"status": "partial", "exit_code": 1},
                )
                log_unified(
                    "Boot Navidrome import PARTIAL — checkpoint not advanced"
                )
                return

            clear_scan_checkpoint(checkpoint_path)
            if nav_client is not None:
                try:
                    _status = nav_client.get_scan_status()
                    _extra = {"last_successful_import_at": datetime.now().isoformat()}
                    if _status.get("success"):
                        if _status.get("count") is not None:
                            _extra["last_successful_import_marker"] = _status.get("count")
                        if _status.get("lastScan") is not None:
                            _extra["last_successful_import_ts"] = str(_status.get("lastScan"))
                    save_artist_scan_checkpoint(
                        "__marker__",
                        checkpoint_path=checkpoint_path,
                        extra=_extra,
                    )
                except Exception:
                    pass
            write_progress_with_current_artist(progress, "navidrome_scan", False)
            mark_navidrome_first_full_import_complete("boot")
            log_unified("Boot Navidrome import complete")

        finally:
            scan_process_navidrome = None

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    scan_process_navidrome = {"thread": thread}

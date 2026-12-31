"""
Popularity pipeline entrypoints.

Stable WebUI/scheduler entrypoint for popularity scans.
"""

from __future__ import annotations

import importlib
import os
import time
from typing import Any, Callable

import structlog

try:  # pragma: no cover - engine always exists in the app
    from db.engine import (
        DatabaseUnavailable as _DatabaseUnavailable,
        db_outage_retry_after as _db_outage_retry_after,
    )
except Exception:  # pragma: no cover - defensive for stripped test harnesses
    class _DatabaseUnavailable(RuntimeError):  # type: ignore[no-redef]
        pass

    def _db_outage_retry_after() -> float:  # type: ignore[no-redef]
        return 0.0

from services.popularity import scan_cancellation as _scan_cancellation
from services.popularity.progress_tracker import update
from services.scanning.scan_state import (
    write_progress_with_current_artist,
    clear_stop_request,
)

logger = structlog.get_logger(__name__)

DEFAULT_SCANNER_MODULE = "services.popularity.scan_stage_runner"


# =============================================================================
# Errors
# =============================================================================

class PopularityPipelineError(RuntimeError):
    pass


# =============================================================================
# Scanner resolution
# =============================================================================

def _load_scanner_module():
    module_name = os.environ.get(
        "POPULARITY_STAGE_RUNNER_MODULE",
        DEFAULT_SCANNER_MODULE,
    )

    try:
        return importlib.import_module(module_name)
    except Exception as exc:
        import traceback
        try:
            from helpers.logging_config import log_unified
            err_str = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            for line in err_str.splitlines():
                if line.strip():
                    log_unified(f"[POPULARITY] FATAL IMPORT ERROR: {line}")
        except Exception:
            pass
            
        raise PopularityPipelineError(
            f"Could not import scanner module '{module_name}'"
        ) from exc


def _resolve_scanner_callable(scanner_module) -> Callable[..., Any]:
    """Return the scan entry point from a loaded scanner module."""
    staged = getattr(scanner_module, "run_scan", None)
    if staged:
        return staged

    scan_fn = getattr(scanner_module, "popularity_scan", None)
    if scan_fn:
        return scan_fn

    raise PopularityPipelineError(
        f"{scanner_module.__name__} has no valid scan entry point."
    )


# =============================================================================
# Core entrypoint
# =============================================================================

def _reload_config_before_scan() -> None:
    """Drop the process-level config cache so this scan re-reads config.yaml.

    Hand-edited ``config.yaml`` (or UI changes saved outside this process)
    now take effect on the NEXT scan instead of requiring a container
    restart.  Cheap and idempotent — the next ``get_config()`` re-reads.
    """
    try:
        from helpers.config_helpers import clear_config_cache
        clear_config_cache()
    except Exception as exc:
        logger.debug("Config reload skipped", error=str(exc))


def _log_scan_config() -> None:
    """Emit every applied scan setting to the debug scan log at scan start."""
    try:
        from helpers.logging_config import log_scan_detail
        from helpers.config_helpers import get_config, get_genre_weights

        cfg = get_config() or {}
        sd = cfg.get("single_detection") or {}
        if not isinstance(sd, dict):
            sd = {}

        def _src(section, key=None) -> str:
            if not isinstance(section, dict):
                return "defaults"
            if key is None:
                return "config" if section else "defaults"
            return "config" if key in section else "defaults"

        # ── single_detection (V2: evidence sources, not V1 z-tiers) ─────
        from services.popularity.popularity_config import (
            resolve_weights,
            get_zscore_thresholds,
            get_single_boost,
            get_metadata_score_floor,
            get_live_weight_penalty,
            get_instrumental_weight_penalty,
            get_single_organic_floor,
        )
        z = get_zscore_thresholds(cfg)
        org_score, org_listeners = get_single_organic_floor(cfg)
        lf, lb, age = resolve_weights(cfg)
        log_scan_detail(
            f"📋 SCAN CONFIG — single_detection ({_src(sd)}): "
            f"z_hi={z['high']:g} z_med={z['medium']:g} gap={z['standout_gap_z']:g} | "
            f"artist_top={float(sd.get('artist_top_percentile') or 0.10):g} "
            f"large={float(sd.get('artist_top_percentile_large') or 0.25):g}(>{int(sd.get('artist_catalog_large_threshold') or 30)}) "
            f"med_bump={float(sd.get('artist_medium_bump_percentile') or 0.20):g} | "
            f"organic={org_score:g}/{org_listeners:g} | "
            f"listener_z={float(sd.get('listener_5star_z_threshold') or 1.0):g} | "
            f"eps={float(sd.get('star_epsilon_score_points') or 0.5):g} "
            f"boost={get_single_boost(cfg):g} floor={get_metadata_score_floor(cfg):g} "
            f"live_pen={get_live_weight_penalty(cfg):g} "
            f"inst_pen={get_instrumental_weight_penalty(cfg):g}"
        )

        # ── Rating V2 (the only rating engine) ──────────────────────────
        try:
            from services.popularity.rating_v2.config import get_rating_v2_config

            _v2 = get_rating_v2_config()
            _curve = _v2.get("base_curve") or {}
            _caps = _v2.get("upper_tier_limits") or {}
            _live = _v2.get("live") or {}
            _apply = _v2.get("apply") or {}
            log_scan_detail(
                "📋 SCAN CONFIG — rating V2: "
                f"5★>={float(_curve.get('star_5_candidate') or 0):g} "
                f"4★>={float(_curve.get('star_4_candidate') or 0):g} "
                f"3★>={float(_curve.get('star_3') or 0):g} "
                f"2★>={float(_curve.get('star_2') or 0):g} | "
                f"large_album={int(_caps.get('large_album_min_tracks') or 0)}"
                f"/{float(_caps.get('large_album_ratio') or 0):g}"
                f" max{int(_caps.get('large_album_maximum') or 0)} | "
                f"live_max={int(_live.get('max_stars') or 0)} "
                f"penalty={int(_live.get('penalty') or 0)} | "
                f"workers={int(_apply.get('workers') or 0)} "
                f"batch={int(_apply.get('write_batch_size') or 0)}"
            )
        except Exception as _v2_exc:
            logger.debug("Rating V2 config dump skipped", error=str(_v2_exc))

        # ── star tiers + album-scaling era rules ────────────────────────
        from services.popularity.stages.finalise_stage import (
            _live_star_thresholds,
            _live_album_scaling,
        )
        th = _live_star_thresholds()
        era_rules, _, _ = _live_album_scaling()
        _era_fmt = " ".join(
            f"{era}(top={int(float(r['catalog_top_pct']) * 100)}%, n={r['album_top_n']}, "
            f"max{r['max_5star_slots']})"
            for era, r in era_rules.items()
        )
        log_scan_detail(
            f"📋 SCAN CONFIG — star tiers: 5★(album_z={th['star5_album_z']:g}, "
            f"artist_z={th['star5_artist_z']:g}) 4★(album_z={th['star4_album_z']:g}) "
            f"3★(album_z={th['star3_album_z']:g}) 2★(album_z={th['star2_album_z']:g}) | "
            f"era: {_era_fmt}"
        )

        # ── popularity + genre weights ──────────────────────────────────
        _pop_w = cfg.get("popularity") or {}
        _pop_weights = _pop_w.get("weights") if isinstance(_pop_w, dict) else None
        _pop_src = "config" if isinstance(_pop_weights, dict) and _pop_weights else "defaults"
        _g_w = get_genre_weights() or {}
        _genres_cfg = (cfg.get("genres") or {}).get("weights") if isinstance(cfg.get("genres"), dict) else None
        _g_src = "config" if isinstance(_genres_cfg, dict) and _genres_cfg else "defaults"
        _g_fmt = " ".join(f"{k}={float(v):g}" for k, v in _g_w.items())
        log_scan_detail(
            f"📋 SCAN CONFIG — weights ({_pop_src}): LF={lf:g} LB={lb:g} Age={age:g} | "
            f"genres ({_g_src}): {_g_fmt}"
        )

        # ── single-detection source confidence + playlists ──────────────
        try:
            from services.enrichment.single_detection_service import _source_confidence_levels
            _levels = _source_confidence_levels()
            _lv_fmt = " ".join(f"{k}={v}" for k, v in _levels.items())
        except Exception:
            _lv_fmt = "unavailable"
        _pl = cfg.get("playlists") or {}
        _pl_cfg = _pl if isinstance(_pl, dict) else {}
        log_scan_detail(
            f"📋 SCAN CONFIG — sources: {_lv_fmt} | playlists ({_src(_pl_cfg)}): "
            f"essential={'on' if _pl_cfg.get('essential_playlists_enabled', True) else 'off'} "
            f"featured={'on' if _pl_cfg.get('essential_include_featured', True) else 'off'} "
            f"genre={'create' if _pl_cfg.get('genre_playlists_enabled', True) else 'off'}"
            f"/{'delete' if _pl_cfg.get('genre_playlists_delete_enabled', True) else 'off'} "
            f"(min={int(_pl_cfg.get('genre_playlists_min_stars', 4))}★, "
            f"per={int(_pl_cfg.get('genre_playlists_max_genres', 3))}, "
            f"create>{int(_pl_cfg.get('genre_playlists_create_threshold', 100))}, "
            f"delete<{int(_pl_cfg.get('genre_playlists_delete_threshold', 80))})"
        )
    except Exception as exc:
        logger.debug("Scan config dump skipped", error=str(exc))


def _is_db_outage_error(exc: BaseException) -> bool:
    """True for connection/outage failures, including raw provider errors.

    ``db_session`` normally raises ``DatabaseUnavailable``, but an inner
    pipeline can still surface the original psycopg2/SQLAlchemy error. Treat
    those the same when a connection-level failure is evident.
    """
    if isinstance(exc, _DatabaseUnavailable):
        return True
    try:
        from db.engine import _is_connection_level_db_error, is_db_outage_active

        return is_db_outage_active() or _is_connection_level_db_error(exc)
    except Exception:
        return False


def _db_outage_max_wait_seconds() -> float:
    try:
        return float(os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600") or 600)
    except (TypeError, ValueError):
        return 600.0


def _pause_for_db_outage(where: str, started_at: float | None) -> float | None:
    """Wait for the DB breaker, returning the outage start timestamp.

    Returns ``None`` when the maximum wait elapsed (the caller must raise);
    otherwise returns the timestamp of the first interruption.
    """
    from db.engine import is_db_outage_active, wait_for_db_available

    now = time.monotonic()
    if started_at is None:
        started_at = now
    max_wait = _db_outage_max_wait_seconds()
    remaining = max_wait - (now - started_at)
    if max_wait <= 0 or remaining <= 0:
        return None
    if is_db_outage_active():
        from helpers.logging_config import log_unified

        log_unified(
            f"[POPULARITY] Database unavailable {where} — pausing "
            f"{remaining:.0f}s max, then resuming from the checkpoint"
        )
        if not wait_for_db_available(timeout_seconds=remaining):
            return None
    else:
        # The breaker has already closed but the scanner still raised
        # DatabaseUnavailable (a transient session failure). Give the next
        # attempt a moment instead of spinning on the same failure.
        time.sleep(0.25)
    return started_at


def _resume_artist_from_checkpoint(progress_file: str | None) -> str | None:
    if not progress_file:
        return None
    try:
        from services.scanning.scan_state import load_scan_checkpoint

        checkpoint = load_scan_checkpoint(progress_file) or {}
        value = str(checkpoint.get("last_scanned_artist") or "").strip()
        return value or None
    except Exception:
        return None


def run_popularity_scan(
    *,
    verbose: bool = False,
    resume_from: str | None = None,
    artist_filter: str | None = None,
    album_filter: str | None = None,
    artists: list[str] | None = None,
    track_id_filter: str | None = None,
    force: bool = False,
    singles_only: bool = False,
    singles_with_missing_popularity: bool = False,
    popularity_only: bool = False,
    metadata_only: bool = False,
    progress_file: str | None = None,
    caller_scan_type: str | None = None,
    clear_stop: bool = True,
    **extra_kwargs: Any,
):
    """Run the popularity scan pipeline. Entry point for CLI, WebUI, and scheduler."""
    from helpers.logging_config import log_scan_detail, log_unified
    from services.popularity.scan_scope import global_playlists_deferred

    if not global_playlists_deferred():
        _reload_config_before_scan()
    if artist_filter and album_filter:
        _scope = f"{artist_filter} — {album_filter}"
    elif artist_filter:
        _scope = str(artist_filter).strip()
    elif album_filter:
        _scope = f"album '{str(album_filter).strip()}'"
    else:
        _scope = "entire library"
    log_unified(
        f"[POPULARITY_PIPELINE] Starting popularity scan — {_scope}"
        + (" (forced)" if force else "")
    )
    log_scan_detail(
        f"[POPULARITY_PIPELINE] Options: artist={artist_filter or 'ALL'} "
        f"album={album_filter or 'ALL'} verbose={verbose} force={force}"
    )
    if not global_playlists_deferred():
        _log_scan_config()

    # ONLY a top-level launch clears stale stop flags. Inner artist/album
    # passes run with clear_stop=False so a Stop clicked during an earlier
    # pipeline stage is not erased by the next popularity pass.
    if progress_file and clear_stop:
        try:
            clear_stop_request(progress_file)
        except Exception as e:
            logger.warning("Failed to clear stop request flag", error=str(e))

    _scan_type_label = _derive_progress_scan_type(
        metadata_only=metadata_only,
        singles_only=singles_only,
        singles_with_missing_popularity=singles_with_missing_popularity,
        popularity_only=popularity_only,
    )
    
    if progress_file:
        try:
            write_progress_with_current_artist(
                progress_file,
                _scan_type_label,
                True,
                current_artist=artist_filter,
                extra={
                    "status": "running",
                    "mode": _scan_type_label,
                    "force": force,
                },
            )
        except Exception as e:
            logger.debug("Failed to mark scan running in DB state", error=str(e))

    update(stage="initialising", progress=1, message="Starting popularity scan...")

    scanner_module = _load_scanner_module()
    scanner = _resolve_scanner_callable(scanner_module)

    kwargs = {
        "verbose": verbose,
        "resume_from": resume_from,
        "artist_filter": artist_filter,
        "album_filter": album_filter,
        "artists": artists,
        "track_id_filter": track_id_filter,
        "force": force,
        "singles_only": singles_only,
        "singles_with_missing_popularity": singles_with_missing_popularity,
        "popularity_only": popularity_only,
        "metadata_only": metadata_only,
        "progress_file": progress_file,
        "caller_scan_type": caller_scan_type,
    }

    kwargs.update(extra_kwargs)

    log_scan_detail(f"Running popularity scan via {scanner_module.__name__}")

    try:
        # Cap concurrent scan workers process-wide (default 2). Every
        # popularity scan — targeted, scheduled, or one artist of the full
        # scan — funnels through here, so this is the one place the cap has to
        # hold. Abandoned-but-running workers keep their slot on purpose: they
        # are the resource (DB pool + provider budget) the cap protects.
        from services.scanning.scan_concurrency import scan_slot

        _db_outage_started: float | None = None
        _healthy_run_seconds = 60.0
        with scan_slot(f"popularity:{artist_filter or 'ALL'}"):
            while True:
                _attempt_started = time.monotonic()
                try:
                    result = scanner(**kwargs)
                    break
                except Exception as _db_exc:
                    if not _is_db_outage_error(_db_exc):
                        raise
                    # ⚠️ PAUSE AND RETRY — DO NOT DEFER IMMEDIATELY. The full
                    # scan loop already did this, but the popularity/singles
                    # modes fell straight through to "deferred" and nothing
                    # ever resumed them after PostgreSQL came back.
                    _now = time.monotonic()
                    if (
                        _db_outage_started is not None
                        and _now - _attempt_started >= _healthy_run_seconds
                    ):
                        _db_outage_started = None
                    _db_outage_started = _pause_for_db_outage(
                        f"during scanner ({artist_filter or 'ALL'})",
                        _db_outage_started,
                    )
                    if _db_outage_started is None:
                        if isinstance(_db_exc, _DatabaseUnavailable):
                            raise
                        raise _DatabaseUnavailable(_db_outage_retry_after()) from _db_exc
                    if not any(
                        (artist_filter, album_filter, artists, track_id_filter)
                    ):
                        _resume_artist = _resume_artist_from_checkpoint(
                            progress_file
                        )
                        if _resume_artist and kwargs.get("resume_from") != _resume_artist:
                            # Always advance to the LIVE checkpoint. The initial
                            # resume_from can be stale (the artist the run
                            # started at), and keeping it restarted the whole
                            # library from that old position after an outage.
                            previous_resume = kwargs.get("resume_from")
                            kwargs["resume_from"] = _resume_artist
                            from helpers.logging_config import log_unified

                            log_unified(
                                f"[POPULARITY] Resuming from checkpoint artist "
                                f"'{_resume_artist}'"
                                + (
                                    f" (was '{previous_resume}')"
                                    if previous_resume
                                    else ""
                                )
                            )
                    logger.warning(
                        "Popularity scan interrupted by database outage; retrying",
                        artist=artist_filter,
                        error=str(_db_exc),
                    )
                    continue

        # A False return means the scan did not run to completion. There are
        # now TWO reasons for that, and they must not be conflated:
        #   * the user pressed Stop            -> "stopped by user request"
        #   * WE abandoned this artist for
        #     exceeding its budget and asked
        #     it to unwind (full-scan cascade
        #     fix)                             -> "cancelled (budget)"
        # Reporting our own cancellation as a user stop would put "Scan stopped
        # by user request" in the log and mark the popularity_scan row
        # "stopped" during an ordinary full scan, which is exactly the kind of
        # misleading state that sends someone hunting for a Stop click that
        # never happened.
        _cancelled_internally = result is False and _scan_cancellation.is_cancelled(artist_filter)
        _scan_stopped = result is False or (
            isinstance(result, dict) and result.get("status") == "stopped"
        )

        # ── Curated playlists after a TARGETED scan ─────────────────────────
        # The global rebuild covers a COMPLETE full scan (and defers this to its
        # own end-of-scan pass). Artist / album / metadata scans reach HERE, and
        # those are exactly the runs that change cover verdicts and ratings — the
        # curated playlists (covers, decades, hit singles …) must be reconciled
        # or they keep tracks the scan no longer considers members.
        # A scan that processed NO tracks cannot have changed playlist
        # membership; skip the curated pass entirely (it is the common outcome
        # for a targeted scan whose albums are all inside their skip windows).
        _processed_tracks = 0
        _processed_known = False
        if isinstance(result, dict) and "tracks_processed" in result:
            _processed_known = True
            try:
                _processed_tracks = int(result.get("tracks_processed") or 0)
            except (TypeError, ValueError):
                _processed_tracks = 0

        if (
            not _scan_stopped
            and not global_playlists_deferred()
            and not (_processed_known and _processed_tracks <= 0)
        ):
            try:
                from services.popularity.scan_scope import (
                    curated_dirty_families,
                    curated_families_for_scan_result,
                    reset_curated_dirty,
                )
                from services.popularity.stages.finalise_stage import (
                    refresh_curated_playlists,
                )

                families = set(curated_dirty_families())
                families |= curated_families_for_scan_result(result)
                if families:
                    refresh_curated_playlists(
                        reason="targeted scan", families=families
                    )
                else:
                    logger.debug(
                        "[POPULARITY] No curated playlist family is dirty — "
                        "skipping targeted refresh"
                    )
                reset_curated_dirty()
            except Exception as _playlist_exc:
                logger.debug(
                    "[POPULARITY] Curated playlist refresh failed",
                    error=str(_playlist_exc),
                )

        if _cancelled_internally:
            update(stage="cancelled", message="Artist cancelled by scan (budget exceeded)")
            log_unified(
                f"[POPULARITY] Artist '{artist_filter}' cancelled — abandoned after "
                "exceeding its time budget"
            )
            from services.popularity.progress_tracker import finish as _tracker_finish
            _tracker_finish(success=False)
        elif result is False or (isinstance(result, dict) and result.get("status") == "stopped"):
            update(stage="stopped", message="Scan stopped by user")
            log_unified("[POPULARITY] Scan stopped by user request")
            from services.popularity.progress_tracker import finish as _tracker_finish
            _tracker_finish(success=False)
        else:
            update(stage="complete", progress=100, message="Scan complete")
            log_unified("[POPULARITY] Scan complete")

        if progress_file:
            try:
                if _cancelled_internally:
                    _final_status = "cancelled"
                elif result is False:
                    _final_status = "stopped"
                else:
                    _final_status = "complete"
                write_progress_with_current_artist(
                    progress_file,
                    _scan_type_label,
                    False,
                    current_artist=artist_filter,
                    extra={
                        "status": _final_status,
                        "mode": _scan_type_label,
                        "exit_code": 0,
                    },
                )
            except Exception as e:
                logger.debug("Failed to mark scan complete in DB state", error=str(e))

        return result
    except _DatabaseUnavailable as exc:
        # ⚠️ INFRASTRUCTURE, NOT A SCAN FAILURE. The targeted wrapper pauses and
        # retries; this row must say "deferred" so the dashboard does not flash
        # a red Failed badge for a PostgreSQL restart.
        update(stage="deferred", message="Database unavailable — scan will retry")
        log_unified(
            f"[POPULARITY] Scan deferred — database unavailable; will retry ({exc})"
        )
        from services.popularity.progress_tracker import finish as _tracker_finish
        _tracker_finish(success=False)
        update(stage="deferred", message="Database unavailable — scan will retry")

        if progress_file:
            try:
                write_progress_with_current_artist(
                    progress_file,
                    _scan_type_label,
                    False,
                    current_artist=artist_filter,
                    extra={
                        "status": "deferred",
                        "mode": _scan_type_label,
                        "message": "Database unavailable — scan will retry",
                        "exit_code": 0,
                    },
                )
            except Exception as e:
                logger.debug(
                    "Failed to mark scan deferred in DB state", error=str(e)
                )

        raise
    except Exception:
        update(stage="failed", message="Scan failed")
        log_unified("[POPULARITY] Scan failed")
        from services.popularity.progress_tracker import finish as _tracker_finish
        _tracker_finish(success=False)

        if progress_file:
            try:
                write_progress_with_current_artist(
                    progress_file,
                    _scan_type_label,
                    False,
                    current_artist=artist_filter,
                    extra={
                        "status": "error",
                        "mode": _scan_type_label,
                        "error": "Scan failed",
                        "exit_code": 1,
                    },
                )
            except Exception as e:
                logger.debug("Failed to mark scan failed in DB state", error=str(e))

        raise


def _derive_progress_scan_type(
    *,
    metadata_only: bool = False,
    singles_only: bool = False,
    singles_with_missing_popularity: bool = False,
    popularity_only: bool = False,
) -> str:
    """Map runner options to the progress-file scan-type label."""
    if metadata_only:
        return "metadata_lookup_scan"
    if singles_only or singles_with_missing_popularity:
        return "singles_scan"
    return "popularity_scan"


# =============================================================================
# Artist entrypoint
# =============================================================================

def run_popularity_from_artist(
    *,
    artist: str,
    artists: list[str] | None = None,
    force_rescan: bool = False,
    progress_file: str | None = None,
    verbose: bool = False,
    caller_scan_type: str | None = None,
):
    """Run a popularity scan starting at ``artist``.

    ``caller_scan_type`` names the progress-file scan type the CALLING scan owns.
    It is accepted here because the route passes it (see
    ``routes/scan_routes/popularity.py::api_scan_from_artist``) and because
    ``run_popularity_scan``/``run_scan`` accept the same keyword — this entry
    point used to omit it, so the thread died with

        TypeError: run_popularity_from_artist() got an unexpected keyword
        argument 'caller_scan_type'

    on every artist- or letter-initiated scan. Defaults to ``"popularity"`` so a
    caller that omits it keeps the historical behaviour.
    """
    _reload_config_before_scan()
    logger.info("Starting popularity scan from artist", artist=artist)
    _effective_scan_type = caller_scan_type or "popularity"
    
    from helpers.logging_config import log_unified
    log_unified(f"Starting popularity scan from artist '{artist}'")
    _log_scan_config()

    if progress_file:
        write_progress_with_current_artist(
            progress_file,
            "popularity_scan",
            True,
            current_artist=artist,
            extra={
                "status": "running",
                "stop_requested": False,  # ✅ Overwrite any lingering stop state
                "resume_from": artist,
                "processed_artists": 0,
                "total_artists": 0,
                "percent_complete": 0,
            },
        )

    try:
        completed = run_popularity_scan(
            verbose=verbose,
            force=force_rescan,
            # An explicit artist scope IS the complete set to process. Applying
            # resume semantics on top of it could skip letter members whose DB
            # sort order differs from their FILING order (e.g. "The Unicorns"
            # sorts under T but files under U).
            resume_from=None if artists else artist,
            artists=artists,
            progress_file=progress_file,
            caller_scan_type=_effective_scan_type,
        )

        if progress_file:
            payload = {
                "resume_from": artist,
            }

            if completed is False or (isinstance(completed, dict) and completed.get("status") == "stopped"):
                payload["status"] = "stopped"
                payload["exit_code"] = 1
                log_unified(f"Scan stopped for '{artist}'")
            else:
                payload["status"] = "complete"
                payload["exit_code"] = 0
                payload["percent_complete"] = 100
                log_unified(f"Scan complete for '{artist}'")

            write_progress_with_current_artist(
                progress_file,
                "popularity_scan",
                False,
                current_artist=artist,
                extra=payload,
            )

        return completed

    except Exception as exc:
        logger.error("Scan failed for artist", artist=artist, error=str(exc), exc_info=True)

        if progress_file:
            write_progress_with_current_artist(
                progress_file,
                "popularity_scan",
                False,
                current_artist=artist,
                extra={
                    "status": "error",
                    "resume_from": artist,
                    "error": str(exc),
                    "exit_code": 1,
                },
            )

        raise


# =============================================================================
# Convenience wrappers
# =============================================================================

def run_metadata_only_scan(**kwargs: Any):
    kwargs["metadata_only"] = True
    return run_popularity_scan(**kwargs)


def run_popularity_only_scan(**kwargs: Any):
    kwargs["popularity_only"] = True
    return run_popularity_scan(**kwargs)

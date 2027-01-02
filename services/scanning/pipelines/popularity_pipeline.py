"""
Popularity/metadata/singles scan pipeline helpers.

Uses scan_state as the single source of truth for:
- progress tracking
- stop requests

Routes should call this module rather than building scan kwargs inline.
"""

from __future__ import annotations

import os
import time
from typing import Any

import structlog

from services.popularity import scan_cancellation as _scan_cancellation
from services.popularity.pipeline import run_popularity_scan
from helpers.logging_config import log_unified
from db.repositories.library import get_all_artists
from services.scanning.pipeline import run_artist_scan_pipeline
from services.scanning.scan_history_service import record_scan

from services.scanning.scan_state import (
    clear_scan_checkpoint,
    get_scan_progress_path,
    save_artist_scan_checkpoint,
    write_progress_with_current_artist,
    is_stop_requested,
)

logger = structlog.get_logger(__name__)

#: The bounded-drain machinery moved to ``services.scanning.abandoned_workers``
#: so the album-level drain in ``services.popularity.scan_stage_runner`` can use
#: it without this module importing that one (or vice versa — this file already
#: imports ``_bounded_call_report`` from it lazily).  The underscore aliases are
#: deliberate: tests monkeypatch ``popularity_pipeline._drain_abandoned_workers``
#: and read the constants off this module, so both spellings must keep working.
from services.scanning.abandoned_workers import (
    ABANDONED_GRACE_SECONDS as _ABANDONED_GRACE_SECONDS,
)
from services.scanning.abandoned_workers import (
    ABANDONED_MAX_WAIT_SECONDS as _ABANDONED_MAX_WAIT_SECONDS,
)
from services.scanning.abandoned_workers import (
    DEFAULT_MAX_LIVE_ABANDONED as _DEFAULT_MAX_LIVE_ABANDONED,
)
from services.scanning.abandoned_workers import (
    drain_abandoned_workers as _drain_abandoned_workers,
)
from services.scanning.abandoned_workers import (
    effective_grace_seconds as _effective_grace_seconds,
)
from services.scanning.abandoned_workers import (
    live_abandoned_workers as _live_abandoned_workers,
)
from services.scanning.abandoned_workers import (
    resolve_max_live_abandoned as _resolve_max_live_abandoned,
)

#: Fixed-overhead portion of a full-scan artist budget (seconds).
#:
#: Covers the work that has no per-track granularity — the Navidrome library
#: import and the Essentia pass, plus a generous margin for pipeline start-up.
#: The per-artist budget is ``this + track_timeout_seconds * <artist track
#: count>`` (see the artist-budget block in ``_run_full_scan_as_artist_pipeline``),
#: so a legitimate large artist ("Various Artists" holds every compilation) is
#: sized by its real work and never abandoned for being large, while an
#: actually HUNG artist is still bounded.
_ARTIST_FIXED_OVERHEAD_SECONDS = 1800.0

#: How long the full-scan loop will wait for abandoned artists to unwind before
#: it STOPS starting new work. Bounded on purpose: waiting for a worker stuck in
#: a blocked syscall for ever would reintroduce the frozen scan the per-artist
#: budget exists to prevent. 20s is long enough for a cooperative worker to hit
#: its next track/album boundary and short enough that a genuinely stuck one is
#: detected before more work is launched.
_ABANDONED_CAP_WAIT_SECONDS = 20.0


def is_popularity_scan_active() -> bool:
    """Return True when a popularity-family scan is already running.

    Checks BOTH the in-process runtime registry and the shared DB scan state.
    The runtime registry is per-worker, so in a multi-worker (hypercorn)
    deployment a manual scan started in worker A is invisible to worker B —
    the shared ``ScanState`` row is the cross-process source of truth.  This
    prevents a scheduled popularity scan from overlapping a manual one (and
    vice versa): both write to the SAME ``popularity_scan`` progress row, so
    whichever finishes first marks the shared state complete while the other
    is still running, which makes a full scan look like it halted mid-letter.
    """
    from services.scanning.runtime_state import get_runtime, is_runtime_running

    if is_runtime_running("popularity"):
        _runtime = get_runtime("popularity")
        _kind = (
            str(_runtime.get("type") or "").strip().casefold()
            if isinstance(_runtime, dict)
            else ""
        )
        if _kind not in {
            "star_resync",
            "genre_resync",
            "genre_playlist_resync",
            "genre_playlist_resync_preview",
        }:
            return True

    try:
        from services.scanning.scan_state import read_progress_file

        # The dashboard "All" scan runs under the "full_scan" progress row;
        # targeted popularity scans use "popularity_scan".  Check both so a
        # scan running in another hypercorn worker is never double-started.
        for _scan_type in ("popularity_scan", "full_scan"):
            state = read_progress_file(get_scan_progress_path(_scan_type))
            if not state.get("is_running"):
                continue
            # Defensive: a resync that publishes to a shared scan row marks
            # itself in ``mode``. It does not consume the popularity scan's
            # provider budget or its progress row, so it must never block a
            # real scan as "popularity already running".
            if str(state.get("mode") or "").strip().casefold() in {
                "star_resync",
                "rating_v2_preview",
                "rating_v2_apply",
                "genre_resync",
                "genre_playlist_resync",
                "genre_playlist_resync_preview",
            }:
                continue
            return True
    except Exception:
        return False
    return False


# =============================================================================
# MAIN ENTRY POINT
# =============================================================================

def run_popularity_mode(
    *,
    mode: str,
    progress_file: str | None = None,
    force_rescan: bool = False,
    resume_from: str | None = None,
    stage_options: dict[str, Any] | None = None,
    artist_filter: str | None = None,
    album_filter: str | None = None,
    missing_lb_only: bool = False,
) -> None:
    """
    Run a popularity-related scan mode.

    Supported modes:
        metadata
        popularity
        singles
        singles_detection
        all

    ``missing_lb_only`` restricts the scan to artists that have at least one
    track never checked against ListenBrainz (``listenbrainz_last_updated``
    IS NULL) — the "only artists missing LB data" option in the scan sheet.
    """

    # ⭐ Scoped artist list for the "missing LB data" option. Resolved ONCE so
    # the full-scan branch and the popularity-family branch share the same
    # definition. ``None`` means "no scope" (the normal whole-library scan).
    _missing_lb_artists: list[str] | None = None
    if missing_lb_only:
        try:
            from db.repositories.library import get_artists_missing_listenbrainz

            _missing_lb_artists = get_artists_missing_listenbrainz()
        except Exception as exc:
            logger.warning(
                "Missing ListenBrainz artist query failed", error=str(exc)
            )
            _missing_lb_artists = []
        log_unified(
            f"[POPULARITY] Missing ListenBrainz data only — "
            f"{len(_missing_lb_artists)} artist(s) queued"
        )

    if mode == "all":
        # Honour an explicit scope instead of silently scanning the whole
        # library (the API request accepts artist/album).
        if artist_filter and album_filter:
            from services.scanning.pipelines.album_pipeline import run_album_pipeline

            run_album_pipeline(artist_filter, album_filter, force=force_rescan)
            return
        if artist_filter:
            from services.scanning.pipelines.artist_pipeline import run_artist_pipeline

            run_artist_pipeline(artist_filter, force=force_rescan)
            return
        if album_filter:
            run_popularity_scan(
                force=force_rescan,
                album_filter=album_filter,
                progress_file=get_scan_progress_path("popularity_scan"),
            )
            return
        # Dashboard "All" = full scan aligned with the artist page: iterate
        # over every artist, running the full artist pipeline (Navidrome
        # import → metadata → combined → essentia) for each, and report
        # progress as % of total artists completed.
        _full_scan_kwargs: dict[str, Any] = {
            "force": force_rescan,
            "resume_from": resume_from if _missing_lb_artists is None else None,
        }
        _full_scan_options = dict(stage_options or {})
        if _missing_lb_artists is not None:
            # ⭐ THE SCOPE IS NOT JUST THE ARTIST LIST.
            # Reported: a "missing ListenBrainz data only" scan walked ALL 24
            # albums (286 tracks) of an artist because ONE track was missing
            # LB data. The flag now rides the scan options so the runner skips
            # albums with nothing missing and gives a track job only to the
            # tracks without a ListenBrainz answer.
            _full_scan_options["missing_lb_only"] = True
            _full_scan_kwargs["artists"] = _missing_lb_artists
        if _full_scan_options:
            _full_scan_kwargs["scan_options"] = _full_scan_options
        _run_full_scan_as_artist_pipeline(**_full_scan_kwargs)
        return

    try:
        scan_type = "popularity_scan"

        kwargs: dict[str, Any] = {
            "verbose": False,
            "force": force_rescan,
        }

        if resume_from and _missing_lb_artists is None:
            kwargs["resume_from"] = resume_from
        if artist_filter:
            kwargs["artist_filter"] = artist_filter
        if album_filter:
            kwargs["album_filter"] = album_filter
        if _missing_lb_artists is not None:
            # An explicit artist scope is the complete set to process: the
            # list is recomputed from the DB each run, so an earlier
            # checkpoint (possibly from an unrelated scan) must not skip
            # missing-LB artists. Already-filled artists simply drop out of the
            # list on the next run.
            kwargs["artists"] = _missing_lb_artists
            # And the scan itself only touches albums/tracks missing LB data.
            kwargs["missing_lb_only"] = True

        # Advanced full-scan switches are intentionally carried by every mode:
        # a targeted artist/album run may use the same sheet. Unknown switches
        # are ignored by ``run_scan`` (it has **extra_kwargs).
        if stage_options:
            for _key, _value in stage_options.items():
                if _value:
                    kwargs[_key] = True

        # ---------------------------------------------------------------------
        # Mode mapping
        # ---------------------------------------------------------------------
        if mode == "metadata":
            scan_type = "metadata_lookup_scan"
            kwargs["metadata_only"] = True

        elif mode == "genres":
            scan_type = "genre_scan"
            kwargs["genres_only"] = True
            kwargs["metadata_only"] = True

        elif mode == "singles":
            scan_type = "singles_scan"
            kwargs["singles_only"] = True

        elif mode == "singles_detection":
            scan_type = "singles_scan"
            kwargs["singles_with_missing_popularity"] = True

        elif mode == "popularity":
            # True popularity-only scan: scores popularity and rates tracks on
            # popularity alone (5★ reserved for standout popularity tracks).
            # No singles detection, metadata or cover work.
            scan_type = "popularity_scan"
            kwargs["popularity_only"] = True

        elif mode == "finalise":
            # Dashboard "Finalise": run the finalise pass (file-tag sync,
            # star ratings, playlists) for EVERY album straight from the data
            # already in the database. The singles machinery reuses stored
            # scores (track_stage's ``_has_stored_popularity``) and freshness
            # gates, so popularity is recomputed only where it is MISSING and
            # singles detection only where it is missing/stale — and the
            # runner forces ``_pop_due`` off so a window never refreshes a
            # score that already exists. Progress checkpoints under the same
            # ``popularity_scan`` family as every other non-full mode.
            scan_type = "finalise_scan"
            kwargs["singles_only"] = True
            kwargs["finalise_only"] = True

        else:
            logger.warning(
                "Unknown popularity scan mode — defaulting to full scan",
                mode=mode,
            )
            scan_type = "full_scan"

        if not progress_file:
            progress_file = get_scan_progress_path(
                {
                    "metadata_lookup_scan": "metadata_lookup_scan",
                    "genre_scan": "genre_scan",
                    "singles_scan": "singles_scan",
                    "finalise_scan": "finalise_scan",
                    "popularity_scan": "popularity_scan",
                    "full_scan": "full_scan",
                }.get(scan_type, "popularity_scan")
            )

        # ---------------------------------------------------------------------
        # Mark scan start
        # ---------------------------------------------------------------------
        write_progress_with_current_artist(
            progress_file,
            scan_type,
            True,
            extra={
                "status": "starting",
                "mode": mode,
                "force": force_rescan,
            },
        )

        # ---------------------------------------------------------------------
        # Execute pipeline (correct entry point ✅)
        # ---------------------------------------------------------------------
        completed = run_popularity_scan(
            progress_file=progress_file,
            **kwargs,
        )

        # ---------------------------------------------------------------------
        # Determine final status
        # ---------------------------------------------------------------------
        stopped = is_stop_requested(progress_file)

        if stopped:
            status = "stopped"
        elif completed is False:
            status = "failed"
        else:
            status = "complete"

        # ---------------------------------------------------------------------
        # Mark scan completion
        # ---------------------------------------------------------------------
        write_progress_with_current_artist(
            progress_file,
            scan_type,
            False,
            extra={
                "status": status,
                "mode": mode,
                "exit_code": 0,
            },
        )

        log_unified(f"{scan_type} finished with status={status}")
        record_scan(mode, status, message=f"{mode} scan {status}", artist="_SCAN_SESSION_", album=mode)

    except Exception as exc:
        logger.exception("Popularity pipeline failed", mode=mode, error=str(exc))
        record_scan(mode, "failed", message=f"{mode} scan failed: {exc}", artist="_SCAN_SESSION_", album=mode)

        write_progress_with_current_artist(
            progress_file or get_scan_progress_path("popularity_scan"),
            "popularity_scan",
            False,
            extra={
                "status": "error",
                "error": str(exc),
                "exit_code": 1,
            },
        )

        raise


# =============================================================================
# FULL SCAN (dashboard "All") — aligned with the artist page pipeline
# =============================================================================

_DB_OUTAGE_HEALTHY_RUN_SECONDS = 60.0


def _update_outage_budget(
    outage_started_at: float | None,
    attempt_started_at: float,
    now: float,
) -> tuple[float, float]:
    """Return ``(outage_started_at, elapsed)`` for this failed retry.

    A retry that ran healthily for a long period (e.g. an entire artist with
    hundreds of albums) proves the PREVIOUS outage ended. Without clearing the
    old timestamp, the NEXT unrelated outage inherits an already-expired
    budget and aborts the scan after seconds.
    """
    if (
        outage_started_at is not None
        and now - attempt_started_at >= _DB_OUTAGE_HEALTHY_RUN_SECONDS
    ):
        outage_started_at = None
    if outage_started_at is None:
        outage_started_at = now
    return outage_started_at, now - outage_started_at


def _run_full_scan_as_artist_pipeline(
    *,
    force: bool = False,
    resume_from: str | None = None,
    scan_options: dict[str, Any] | None = None,
    artists: list[str] | None = None,
) -> None:
    """Dashboard 'All' scan: iterate over every artist, running the full
    artist pipeline (Navidrome import → metadata → combined → essentia) for
    each, and report progress as % of total artists completed.

    This aligns the dashboard's combined scan with the artist page's full
    scan — the same per-artist pipeline runs for every artist in the library,
    and the footer shows the percentage of total artists completed.
    """
    from services.popularity.stages.load_stage import _artist_key
    from db.engine import (
        DatabaseUnavailable,
        db_outage_retry_after,
        is_db_outage_active,
        wait_for_db_available,
    )

    def _pause_for_db_outage(where: str) -> bool:
        """Block WITHOUT connecting until the DB breaker closes.

        Returns False when the maximum wait elapsed. The wait is configurable
        so tests never block for the production ten minutes.
        """
        if not is_db_outage_active():
            return True
        try:
            _db_outage_max_wait = float(
                os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600")
            )
        except (TypeError, ValueError):
            _db_outage_max_wait = 600.0
        if _db_outage_max_wait <= 0:
            return False
        retry_after = db_outage_retry_after()
        log_unified(
            f"[FULL_SCAN] Database unavailable {where} — pausing database "
            f"access; retry in {retry_after:.0f}s"
        )
        if wait_for_db_available(timeout_seconds=_db_outage_max_wait):
            log_unified("[FULL_SCAN] Database available again — resuming")
            return True
        log_unified(
            "[FULL_SCAN] Database did not recover within 10 minutes — "
            "aborting scan (progress is checkpointed)"
        )
        return False

    progress_file = get_scan_progress_path("full_scan")

    # ── Clear STALE stop flags before starting ───────────────────────────
    # A previous "Stop" click leaves ``scan_states.stop_requested=True`` on
    # this scan type.  Nothing cleared it when a NEW "All" scan started, so
    # the loop's first ``is_stop_requested(full_scan)`` check immediately
    # halted — after doing exactly ONE artist (the resume point): the
    # reported "resume only does the current artist and stops", and "any
    # scan after Stop is immediately stopped again".
    try:
        from services.scanning.scan_state import clear_stop_request
        clear_stop_request(progress_file)
    except Exception as exc:
        logger.debug("[FULL_SCAN] Stop-flag clear failed", error=str(exc))

    if artists is not None:
        # Explicit artist scope (the "missing LB data" option): the whole
        # run is limited to these artists — never the whole library.
        artists = [str(a) for a in artists if str(a or "").strip()]
    else:
        try:
            artists = get_all_artists()
        except Exception as exc:
            log_unified(f"[FULL_SCAN] Failed to load artist list: {exc}")
            logger.exception("[FULL_SCAN] get_all_artists failed", error=str(exc))
            record_scan("all", "failed", message=f"full scan failed: {exc}", artist="_SCAN_SESSION_", album="all")
            # The full_scan progress row was NEVER marked running here (the
            # failure is before ``write_progress(... True)``), but a PREVIOUS
            # crashed scan may have left it running — or the row may carry a
            # stale running flag from an interrupted attempt.  Clear it so the
            # dashboard doesn't show "still running" and the next scan isn't
            # blocked by is_popularity_scan_active().
            try:
                from services.scanning import scan_state as _scan_state
                _scan_state.write_progress_with_current_artist(
                    progress_file,
                    "full_scan",
                    False,
                    extra={"status": "failed", "mode": "all", "exit_code": 1, "error": str(exc)},
                )
            except Exception as _clear_exc:
                logger.debug("[FULL_SCAN] Failed to clear full_scan progress row", error=str(_clear_exc))
            return
    total = len(artists)

    log_unified(
        f"[FULL_SCAN] Starting full scan — {total} artist(s) queued"
        f"{' (forced)' if force else ''}"
    )
    if not artists:
        log_unified(
            "[FULL_SCAN] No artists found in the library — nothing to scan. "
            "Check the library has been imported (Navidrome sync)."
        )

    # Honour resume_from (legacy parity): skip artists before the resume
    # point, tolerating case/punctuation variants.
    if resume_from:
        _resume_key = _artist_key(resume_from)
        _started = False
        _filtered: list[str] = []
        for _a in artists:
            if not _started:
                if (
                    _a.lower() == resume_from.lower()
                    or _artist_key(_a) == _resume_key
                    or (_resume_key and len(_resume_key) >= 3 and _resume_key in _artist_key(_a))
                ):
                    _started = True
            if _started:
                _filtered.append(_a)
        artists = _filtered
        total = len(artists)

    write_progress_with_current_artist(
        progress_file,
        "full_scan",
        True,
        extra={
            "status": "starting",
            "mode": "all",
            "force": force,
            "total_artists": total,
            "processed_artists": 0,
            "percent_complete": 0,
            # Mirror the artist counters onto the *_items keys the dashboard
            # actually renders, so the counter shows "0/80" from the very first
            # frame instead of "0/?".
            "total_items": total,
            "processed_items": 0,
            "current_stage": "Metadata",
            "current_item": "Preparing scan",
            # ⭐ CLEAR the PREVIOUS run's abandonment list.
            #
            # ``write_progress_with_current_artist`` MERGES ``extra`` into the
            # stored JSON, so a key it is not given keeps its old value. Nothing
            # ever cleared ``abandoned_artists``: the completion write (below)
            # and this starting write both omitted it, so the list from an
            # earlier run survived into every later one.
            #
            # The result was the reported banner showing artists that had since
            # been rescanned successfully — "the artists have been rescanned
            # since" — and its × did not help, because the content was identical
            # on every render. ``get_scan_progress`` only returns RUNNING scans,
            # so the banner could ONLY ever be a stale list.
            "abandoned_artists": {},
        },
    )

    status = "complete"
    # Per-artist failure / abandonment records, keyed by artist name, carried
    # on the full_scan progress row so the dashboard can show an investigation
    # banner (the reported need: when an artist is abandoned after the budget,
    # surface the reason instead of silently continuing).
    _abandoned_artists: dict[str, list[dict[str, Any]]] = {}
    # Live worker threads from abandoned artists, oldest first.  Bounded via
    # ``_drain_abandoned_workers`` so they cannot accumulate into the cascade
    # that made later artists time out.
    _abandoned_workers: list[Any] = []
    _max_live_abandoned = _resolve_max_live_abandoned()
    # New cancellation generation: a cancellation raised in a PREVIOUS run must
    # not be able to cancel a same-named artist in this one.
    _scan_epoch = _scan_cancellation.begin_scan()
    _active_attempt: dict[str, Any] = {"id": None}

    # ── The GLOBAL playlist rebuild belongs to the SCAN, not to an artist ──
    #
    # Genre top-tracks, New Music and the playlist index all aggregate across the
    # WHOLE library, so they are rebuilt ONCE here, after the artist loop — not
    # after each artist. Deferring is what makes that true: every artist's run
    # builds its OWN ``options`` dict in ``run_scan``, so the
    # ``_global_playlists_done`` marker on it was re-created each time and could
    # never suppress anything. A full scan therefore paid a complete genre sync
    # plus a full ``sync_playlist_index`` (every server playlist, ~75–82k
    # entries) after EVERY artist — minutes per artist.
    try:
        from services.popularity.scan_scope import defer_global_playlists, defer_rating_v2

        defer_global_playlists()
        defer_rating_v2()
    except Exception as exc:
        logger.debug("[FULL_SCAN] Could not defer global playlists/V2", error=str(exc))

    try:
        from services.popularity.pipeline import _log_scan_config, _reload_config_before_scan

        _reload_config_before_scan()
        _log_scan_config()
    except Exception as exc:
        logger.debug("[FULL_SCAN] Initial config reload/log skipped", error=str(exc))

    _track_budget = 0
    try:
        from helpers.config_helpers import get_track_timeout_seconds

        _track_budget = int(get_track_timeout_seconds())
    except Exception:
        _track_budget = 0

    # ── Navidrome freshness: verified ONCE for the whole scan ──────────────
    #
    # ``scan_artist_to_db`` verifies freshness itself when the caller does not
    # vouch for it, and the dirty test is GLOBAL: one row with
    # ``metadata_dirty_for_navidrome`` made every artist's import trigger a
    # remote Navidrome scan and WAIT for it. Proving it once here and passing
    # ``freshness_verified=True`` keeps the safety guarantee without paying it
    # per artist. If the one-shot check fails, fall back to None so each import
    # keeps its own (safe) verification/deferral.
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
            log_unified(
                "[FULL_SCAN] Navidrome freshness verified once for the whole scan"
            )
        else:
            log_unified(
                "[FULL_SCAN] Navidrome freshness could not be verified — each "
                "artist import will verify or defer"
            )
    except Exception as exc:
        logger.debug(
            "[FULL_SCAN] One-shot Navidrome freshness check failed", error=str(exc)
        )

    _all_counts: dict[str, int] = {}
    if _track_budget > 0 and artists:
        try:
            from db.repositories.library import get_track_counts_by_artist

            _all_counts = get_track_counts_by_artist() or {}
        except Exception as _count_exc:
            logger.debug(
                "[FULL_SCAN] Track-count preload failed; using the fixed-overhead artist budget",
                error=str(_count_exc),
            )
            _all_counts = {}
    # Stage bands for the overall percentage.  Each artist contributes an
    # equal share; within an artist the four stages (Metadata, Popularity,
    # Singles Detection, Essentia) each take a quarter of that share.  The
    # artist pipeline now runs ONE combined pass (the standalone metadata
    # pass was removed — it re-scraped every API the combined pass scrapes);
    # the pass's album loop is split so the dashboard shows "Metadata" for
    # the first quarter of albums, "Popularity" for the middle half and
    # "Singles Detection" for the last quarter (each album genuinely runs
    # metadata resolution → popularity → singles in that order).  With a
    # 4-album artist this gives 1 album into metadata = ~6%, metadata done
    # = 25%, popularity done = 75%, etc.
    _STAGE_IDX = {"metadata": 0, "popularity": 1, "singles": 2, "essentia": 3}
    _STAGE_LABEL = {
        "metadata": "Metadata",
        "popularity": "Popularity",
        "singles": "Singles Detection",
        "essentia": "Essentia",
    }
    try:
        for i, artist in enumerate(artists):
            # A DB outage is INFRASTRUCTURE, not this artist's failure. Wait for
            # the breaker to close instead of moving on to the next artist and
            # opening another connection into a recovering server.
            if not _pause_for_db_outage(f"before artist {i + 1}/{total}"):
                status = "error"
                break

            try:
                _stop = is_stop_requested(progress_file)
            except DatabaseUnavailable:
                if not _pause_for_db_outage(f"before artist {i + 1}/{total}"):
                    status = "error"
                    break
                _stop = False
            except Exception as _stop_exc:
                if is_db_outage_active() or "recovery mode" in str(_stop_exc).lower():
                    if not _pause_for_db_outage(f"before artist {i + 1}/{total}"):
                        status = "error"
                        break
                    _stop = False
                else:
                    raise
            if _stop:
                status = "stopped"
                log_unified("[FULL_SCAN] Stop requested — halting artist loop")
                break

            # Pause between artists while a WebUI MusicBrainz lookup is active
            # (the browser request's foreground lease). Bounded + cancellable.
            try:
                from services.musicbrainz_priority import (
                    wait_while_foreground_active,
                )

                wait_while_foreground_active()
            except Exception:
                pass

            attempt_id = object()
            _active_attempt["id"] = attempt_id
            artist_base = (i / total) * 100.0 if total else 100.0
            artist_share = (100.0 / total) if total else 100.0
            stage_width = artist_share / 4.0

            def _cb(stage, idx, t, item, track_fraction=None, _i=i, _base=artist_base, _sw=stage_width, _artist=artist, _attempt=attempt_id):
                if _active_attempt.get("id") is not _attempt:
                    return
                if _scan_cancellation.current_epoch() != _scan_epoch:
                    return
                try:
                    si = _STAGE_IDX.get(stage, 0)
                    # Album-boundary callback: fraction is (idx+1)/total.  A
                    # per-track callback carries ``track_fraction`` (0..1) so
                    # the percentage advances WITHIN the album band instead of
                    # freezing until the next album starts.
                    if track_fraction is not None:
                        frac = min(1.0, max(0.0, float(track_fraction)))
                    else:
                        frac = min(1.0, (int(idx) + 1) / float(t)) if t else 1.0
                    # ── Overall percentage ─────────────────────────────────
                    # Kept as a FLOAT and only rounded for display. The old
                    # ``int(...)`` truncation is what made a large library's
                    # status bar sit on "0%" for whole artists: one artist's
                    # share is ``100/total``, so with a few thousand artists the
                    # first several artists never reach 1% and ``int`` threw
                    # away every bit of progress that had actually happened.
                    # The API rounds to 3 dp and the UI renders the (0, 1) band
                    # as "<1%" instead of pretending nothing has moved.
                    overall = _base + si * _sw + frac * _sw
                    # The final callback for the last artist's last stage must
                    # land exactly on 100% — the summed bands would otherwise
                    # leave the footer a rounding step short of completion.
                    if (
                        _i == total - 1
                        and si == len(_STAGE_IDX) - 1
                        and frac >= 1.0
                    ):
                        overall = 100.0
                    overall = round(max(0.0, min(100.0, overall)), 3)

                    # ── Write throttle ─────────────────────────────────────
                    # The runner fires this callback per track now (live
                    # ``current_item`` + ``track_fraction``), so writing the
                    # DB row on EVERY per-track call would spam one
                    # session+commit per track (10k+ commits on a large
                    # library).  Album-boundary / stage-transition callbacks
                    # (no ``track_fraction``) always persist — they are rare
                    # and carry the authoritative % step.  Per-track
                    # callbacks persist at most once every 2s, and the final
                    # 100% always persists so the footer lands exactly on
                    # completion.
                    _is_final = _i == total - 1 and overall >= 100
                    _is_boundary = track_fraction is None
                    if _is_final or _is_boundary or time.monotonic() - _cb.last_write >= 2.0:
                        write_progress_with_current_artist(
                            progress_file,
                            "full_scan",
                            True,
                            current_artist=_artist,
                            extra={
                                "status": "running",
                                "mode": "all",
                                "percent_complete": overall,
                                "current_stage": _STAGE_LABEL.get(stage, stage),
                                "current_item": item or _artist,
                                "processed_artists": _i,
                                "total_artists": total,
                                # The dashboard renders `processed_items/total_items`
                                # (dashboard.js: `${scan.processed_items ?? 0}/${scan.total_items ?? "?"}`),
                                # NOT the *_artists keys. Writing only the artist
                                # counters is why the panel read "0/?" for the whole
                                # scan. Both spellings are written so the counter
                                # works and `processed_artists` stays available for
                                # the artist-oriented summaries and the abandoned
                                # -artist banner.
                                "processed_items": _i,
                                "total_items": total,
                            },
                        )
                        _cb.last_write = time.monotonic()
                except Exception:
                    pass

            _cb.last_write = 0.0

            log_unified(f"[FULL_SCAN] Artist {i + 1}/{total}: {artist}")
            # Bound each artist's pipeline with a hard wall-clock budget so
            # a HUNG artist (a stuck API/DNS/DB call that the per-track
            # timeouts don't catch) cannot freeze the whole scan.  The
            # reported freeze: the dashboard kept showing the scan running
            # with a live-but-stuck worker thread — the runtime self-heal
            # correctly refuses to clear a live owner, so the scan never
            # recovered.  Abandon the artist after the budget and move on.
            # Configurable via popularity.track_timeout_seconds (Config page) —
            # THE single scan-timeout knob. Setting it to 0 DISABLES the
            # budget: no artist is ever abandoned, which is the right setting
            # for a library whose artists legitimately need longer than the
            # default — abandoning a merely-SLOW artist is what created the
            # cascade.
            #
            # ⚠️⚠️ THE BUDGET IS SCALED BY TRACK COUNT, ON PURPOSE.
            # An artist row is not a unit of work.  ``get_all_artists`` groups
            # by ``COALESCE(NULLIF(TRIM(album_artist),''), TRIM(artist))``, so
            # **"Various Artists" is ONE artist holding every compilation in
            # the library** — hundreds of albums.  With a FLAT budget that
            # artist was abandoned for legitimately being large:
            #
            #     Various Artists  abandoned  exceeded 1800.0s budget
            #
            # ...which discarded every album it had not reached yet.  So the
            # artist budget = fixed overhead (the Navidrome import and the
            # Essentia pass, which have no per-track granularity) + the
            # per-track allowance times the artist's TOTAL track count.  An
            # actually stuck ALBUM is caught by the per-album budget in the
            # runner (``track_timeout * track count``), which skips that one
            # album and keeps the rest.
            _artist_budget: float | None = _ARTIST_FIXED_OVERHEAD_SECONDS
            try:
                if _track_budget <= 0:
                    _artist_budget = None
                else:
                    _artist_track_count = int(
                        _all_counts.get(artist)
                        or _all_counts.get(str(artist).strip())
                        or 0
                    )
                    _artist_budget = float(
                        _ARTIST_FIXED_OVERHEAD_SECONDS
                        + _track_budget * _artist_track_count
                    )
            except Exception:
                _artist_budget = _ARTIST_FIXED_OVERHEAD_SECONDS

            def _run_one_artist() -> None:
                run_artist_scan_pipeline(
                    artist,
                    force=force,
                    progress_callback=_cb,
                    freshness_verified=_freshness_verified,
                    scan_options=scan_options,
                )

            from services.popularity.scan_stage_runner import _bounded_call_report

            # A DB outage is retried against the SAME artist. The inner
            # pipeline can swallow a connection error and return "normally",
            # so the breaker state — not just the report — is the authority.
            _outage_started_at: float | None = None
            try:
                _outage_max_wait = float(
                    os.environ.get("POPULARR_DB_OUTAGE_MAX_WAIT_SECONDS", "600")
                )
            except (TypeError, ValueError):
                _outage_max_wait = 600.0
            while True:
                _attempt_started_at = time.monotonic()
                _artist_report = _bounded_call_report(
                    _run_one_artist,
                    seconds=_artist_budget,
                    label=f"artist pipeline '{artist}'",
                )

                # ⚠️ `_bounded_call_report` has TWO return conventions:
                #   * `seconds is None` (budget DISABLED) returns the raw result;
                #   * a configured budget returns the wrapper dict.
                # Normalise first: "no report" means the artist ran and did not
                # raise.
                if not isinstance(_artist_report, dict):
                    _artist_report = {"ok": True, "abandoned": False, "reason": None}

                _reason_text = str(_artist_report.get("reason") or "")
                _reason_l = _reason_text.lower()
                _db_failure = (
                    is_db_outage_active()
                    or "databaseunavailable" in _reason_l
                    or "recovery mode" in _reason_l
                    or "psycopg2" in _reason_l
                    or "could not connect to server" in _reason_l
                    or "server closed the connection" in _reason_l
                )
                if not _db_failure:
                    _outage_started_at = None
                    break

                _outage_started_at, _outage_elapsed = _update_outage_budget(
                    _outage_started_at,
                    _attempt_started_at,
                    time.monotonic(),
                )
                if _outage_max_wait > 0 and _outage_elapsed >= _outage_max_wait:
                    status = "error"
                    log_unified(
                        f"[FULL_SCAN] Database still unavailable after "
                        f"{_outage_elapsed:.0f}s — aborting scan (progress is "
                        "checkpointed)"
                    )
                    break
                log_unified(
                    f"[FULL_SCAN] Database unavailable while scanning {artist} "
                    f"({_outage_elapsed:.0f}s) — pausing and retrying this artist"
                )
                if not _pause_for_db_outage(f"while scanning {artist}"):
                    status = "error"
                    break

            _active_attempt["id"] = None

            if status == "error":
                break

            if _artist_report.get("ok"):
                log_unified(f"[FULL_SCAN] Artist {i + 1}/{total} done: {artist}")
            else:
                # Record the failure/abandonment reason so the dashboard can
                # show an investigation banner instead of silently moving on.
                _abandoned = bool(_artist_report.get("abandoned"))
                _reason = str(_artist_report.get("reason") or "unknown")
                log_unified(
                    f"[FULL_SCAN] Artist {i + 1}/{total} "
                    f"{'ABANDONED' if _abandoned else 'FAILED'}: {artist} — {_reason}"
                )
                logger.warning(
                    "[FULL_SCAN] Artist %s",
                    "abandoned (budget exceeded)" if _abandoned else "failed",
                    artist=artist,
                    reason=_reason,
                )

                # ── Stop the abandoned straggler ───────────────────────
                # The budget exists for a genuinely HUNG call, but a merely
                # SLOW artist was being abandoned too — and its thread kept
                # running after the loop moved on, holding a DB connection and
                # shared rate-limiter slots (which makes the NEXT artist
                # likelier to time out: the cascade).  It also kept writing its
                # OWN artist index into the progress row, so percent_complete
                # went BACKWARDS behind the loop.
                #
                # Ask it to unwind at its next album boundary.  This is
                # advisory — a truly blocked syscall cannot be interrupted —
                # so _drain_abandoned_workers below bounds how many pile up.
                if _abandoned:
                    try:
                        _cancelled = _scan_cancellation.request_cancel(artist, epoch=_scan_epoch)
                        if _cancelled:
                            logger.info(
                                "[FULL_SCAN] Cancelled abandoned artist so its worker unwinds",
                                artist=artist,
                                budget_seconds=_artist_report.get("budget_seconds"),
                            )
                    except Exception as _cancel_exc:
                        logger.debug(
                            "[FULL_SCAN] Artist cancellation request failed",
                            artist=artist, error=str(_cancel_exc),
                        )

                    # Track the handle so the pile-up can be bounded.  A daemon
                    # thread that never unwinds is still referenceable here,
                    # and finished ones are dropped by the drain.
                    _worker = _artist_report.get("thread")
                    if _worker is not None:
                        _abandoned_workers.append(_worker)

                # Persist to the full_scan progress row so /api/scan-progress
                # carries it; the dashboard banner reads scan.abandoned_artists.
                try:
                    _abandoned_list: list[dict[str, Any]] = list(
                        _abandoned_artists.get(artist) or []
                    )
                    _abandoned_artists.setdefault(artist, [])
                    _abandoned_artists[artist].append({
                        "abandoned": _abandoned,
                        "reason": _reason,
                        "budget_seconds": _artist_report.get("budget_seconds") if _abandoned else None,
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    write_progress_with_current_artist(
                        progress_file,
                        "full_scan",
                        True,
                        current_artist=artist,
                        extra={
                            "status": "running",
                            "mode": "all",
                            "percent_complete": 5 + int((i / total) * 90),
                            "current_stage": "Metadata",
                            "current_item": f"{artist} (abandoned)",
                            "abandoned_artists": _abandoned_artists,
                        },
                    )
                except Exception as _rec_exc:
                    logger.debug("[FULL_SCAN] Abandoned-artist record failed", error=str(_rec_exc))

                # ── Bound how many abandoned workers can pile up ───────
                # Cancellation is cooperative, so an artist stuck in a blocked
                # syscall may never reach a checkpoint.  Waiting for EVERY
                # abandoned artist would reintroduce the frozen scan the budget
                # prevents, so wait a SHORT grace period and continue if
                # stragglers remain.  The wait is bounded in the helper by both
                # a deadline and an iteration ceiling.
                try:
                    _drain_stats = _drain_abandoned_workers(
                        _abandoned_workers,
                        i,
                        _max_live_abandoned,
                        grace_seconds=_ABANDONED_CAP_WAIT_SECONDS,
                    )
                    if _drain_stats.get("forced"):
                        log_unified(
                            f"[FULL_SCAN] {_drain_stats['forced']} abandoned artist(s) "
                            "still running — see the warning above"
                        )
                    # ⭐ DO NOT START ANOTHER ARTIST PAST THE CAP.
                    #
                    # The report measured "12/13 abandoned artists still
                    # running" against a cap of 1: the drain waited its grace
                    # period and then the loop started the next artist anyway,
                    # so every straggler became another concurrent scan holding
                    # a DB pool and rate-limiter slots — the cascade, and the
                    # connection pressure behind the PostgreSQL crashes.
                    #
                    # If cooperative cancellation has not brought the live
                    # count back under the cap, STOP here. A partially-finished
                    # scan is checkpointed and resumable; a crashed database is
                    # not. (cap == 0 explicitly means "never wait", which keeps
                    # the pre-fix behaviour.)
                    if (
                        _max_live_abandoned > 0
                        and _drain_stats.get("live", 0) > _max_live_abandoned
                    ):
                        status = "error"
                        log_unified(
                            "[FULL_SCAN] STOPPING: "
                            f"{_drain_stats.get('live', 0)} abandoned artist(s) are "
                            f"still running (cap {_max_live_abandoned}) — not "
                            "starting more work. Progress is checkpointed; the "
                            "scan can be resumed once they unwind."
                        )
                        logger.warning(
                            "[FULL_SCAN] Abandoned-worker cap still exceeded — "
                            "halting before launching another artist",
                            live=_drain_stats.get("live", 0),
                            cap=_max_live_abandoned,
                            position=i,
                        )
                        break
                except Exception as _drain_exc:
                    logger.debug(
                        "[FULL_SCAN] Abandoned-worker drain failed",
                        error=str(_drain_exc),
                    )

            # Persist the resume checkpoint so a stopped/failed "All" scan can
            # RESUME from this artist next time (unless restart was requested —
            # restart clears the checkpoint in the route before starting).
            try:
                save_artist_scan_checkpoint(artist, progress_file)
            except Exception:
                pass
    except Exception as exc:
        status = "error"
        logger.exception("[FULL_SCAN] Artist loop failed", error=str(exc))
        raise
    finally:
        _active_attempt["id"] = None
        # ── End-of-scan global playlist rebuild (ONCE, for the whole scan) ──
        #
        # ⚠️ CLEAR THE DEFERRAL UNCONDITIONALLY, even on stop/error. A left-set
        # flag would silently suppress the playlist rebuild of every later
        # TARGETED scan in this process — a failure mode far worse than a
        # missing rebuild, and invisible without this.
        #
        # The rebuild itself runs only on a COMPLETE scan: pressing Stop must
        # stop, not then spend minutes rebuilding genre playlists and the whole
        # playlist index. A stopped scan's playlists are caught up next run.
        try:
            from services.popularity.scan_scope import resume_global_playlists

            # Rating V2 is catalogue-global. Each artist's finalise pass was
            # skipped while the deferral was set; run ONE whole-library pass now
            # before ISRC/playlist reconciliation uses the stars.
            try:
                from services.popularity.scan_scope import resume_rating_v2

                _v2_had_pending = resume_rating_v2()
            except Exception:
                _v2_had_pending = False
            if status == "complete" and _v2_had_pending:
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
                        log_unified(
                            "[FULL_SCAN] Rating V2 whole-library pass: "
                            f"ok={bool((_v2_result or {}).get('ok', True))} "
                            f"changed={(_v2_result or {}).get('changed', 0)}"
                        )
                except Exception as _v2_exc:
                    logger.warning(
                        "[FULL_SCAN] Deferred Rating V2 pass failed",
                        error=str(_v2_exc),
                    )

            # ⚠️ THE ISRC SYNC RUNS BEFORE THE DEFERRAL IS CLEARED.
            #
            # It used to run AFTER ``resume_global_playlists()``, which meant the
            # deferral flag was already False while the sync was in flight. An
            # abandoned artist worker — the exact hazard ``scan_scope`` exists to
            # handle — could then reach its own ``finalise_scan``, find deferred
            # False, and run the same whole-library ISRC self-join a second time,
            # concurrently. Keeping the flag set until the sync has finished
            # makes the straggler skip it, which is what the deferral is for.
            if status == "complete":
                from services.popularity.stages.finalise_stage import (
                    _run_global_playlist_rebuild,
                    _sync_isrc_popularity,
                    invalidate_genre_playlist_rows,
                )

                try:
                    _isrc_updated, _isrc_affected = _sync_isrc_popularity()
                    if _isrc_updated:
                        invalidate_genre_playlist_rows()
                        log_unified(
                            f"[FULL_SCAN] ISRC sync: {_isrc_updated} track(s) updated across library"
                        )
                except Exception as _isrc_exc:
                    logger.debug("[FULL_SCAN] End-of-scan ISRC sync failed", error=str(_isrc_exc))

            # Cleared only now, immediately before the rebuild needs it: the
            # rebuild must NOT be deferred, and by this point the per-artist
            # finalise passes have all finished.
            resume_global_playlists()

            # ⭐⭐⭐ RECONCILE THE FULL ESSENTIAL SET — ONCE PER SCAN.
            #
            # ⚠️ REPORTED (report 26): 227 of 604 artists with >=10 eligible 4/5★
            # tracks held an Essential Collection, and the MEMBERSHIP churned
            # between reports while the total stayed flat (15 lost, 17 new).
            #
            # THERE IS NO LIMIT. ``_refresh_all_essential_collections`` selects
            # every qualifying artist with no LIMIT, and no roster cap exists in
            # config. The cause was that a scan built an Essential only inside
            # ``_close_artist_essential_section`` — for the artists the scan
            # actually REACHED. The freshness/skip window makes a different
            # subset reachable each run, so coverage silently rotated while the
            # total looked stable.
            #
            # RUNS HERE, NOT IN ``finalise_scan``: finalise is per artist, and
            # this must happen exactly once after all of them.
            #
            # ⚠️ ORDERED BEFORE THE GLOBAL REBUILD, because that rebuild ends
            # with ``sync_playlist_index`` — which is what populates
            # ``playlists_included_in``. Creating Essentials after the index sync
            # leaves them invisible to every report, which is the reported
            # "Ad Infinitum never appears in any report".
            #
            # ⚠️ GUARDED: this pass can DELETE collections for artists that fell
            # below the minimum. A gated or aborted scan did not read the whole
            # library, so its shortfall is not evidence and it must not reconcile.
            if status == "complete":
                try:
                    from helpers.config_helpers import get_config as _get_cfg

                    _pl_cfg = (_get_cfg() or {}).get("playlists") or {}
                    if bool(_pl_cfg.get("essential_playlists_enabled", True)):
                        from services.popularity.stages.finalise_stage import (
                            _refresh_all_essential_collections,
                        )

                        _reconciled = _refresh_all_essential_collections()
                        log_unified(
                            "[FULL_SCAN] Essential collections reconciled across "
                            f"the whole library: {_reconciled} playlist(s) written"
                        )
                except Exception as _ess_exc:
                    logger.debug(
                        "[FULL_SCAN] Essential reconciliation failed",
                        error=str(_ess_exc),
                    )

            if status == "complete":
                _run_global_playlist_rebuild({}, force=True)
        except Exception as exc:
            logger.debug(
                "[FULL_SCAN] End-of-scan playlist rebuild failed", error=str(exc)
            )

        # One rescan for the whole scan, even a stopped one: the scan may have
        # written rating tags to disk, and the coalescer collapses this into
        # the single running/pending scan.
        try:
            from services.scanning.navidrome_rescan_service import (
                flush_rescan_if_required,
            )

            flush_rescan_if_required("full scan complete")
        except Exception as exc:
            logger.debug("[FULL_SCAN] End-of-scan rescan flush failed", error=str(exc))

        # A completed full scan clears the checkpoint so the NEXT scan starts
        # from the top (no stale resume point).  A stopped/failed scan keeps it
        # so the next run resumes where it left off.
        try:
            if status == "complete":
                clear_scan_checkpoint(progress_file)
        except Exception:
            pass
        write_progress_with_current_artist(
            progress_file,
            "full_scan",
            False,
            extra={
                "status": status,
                "mode": "all",
                "exit_code": 0,
                "percent_complete": 100 if status == "complete" else 0,
                "processed_artists": total if status == "complete" else 0,
                "total_artists": total,
                # Keep the rendered *_items counters consistent with the final
                # outcome; otherwise the row is swapped out for the idle view
                # while still showing a stale mid-scan count.
                "processed_items": total if status == "complete" else 0,
                "total_items": total,
            },
        )
        log_unified(f"[FULL_SCAN] Finished with status={status}")
        record_scan("all", status, message=f"full scan {status}", artist="_SCAN_SESSION_", album="all")


# =============================================================================
# HELPERS
# =============================================================================

def _build_targeted_popularity_kwargs(
    *,
    artist: str | None = None,
    album: str | None = None,
    track_id: str | None = None,
    force: bool = False,
    scan_type: str = "popularity",
    **scan_options: Any,
) -> dict[str, Any]:
    """Build kwargs for targeted artist/album/track scans."""

    kwargs: dict[str, Any] = {
        "verbose": True,
        "force": force,
        # Targeted scans honour dashboard stop requests: the runner checks
        # is_stop_requested(progress_file) per album, and the dashboard
        # stop-all button flags "popularity_scan".
        "progress_file": "popularity_scan",
    }

    if artist:
        kwargs["artist_filter"] = artist

    if album:
        kwargs["album_filter"] = album

    if track_id:
        kwargs["track_id_filter"] = str(track_id).strip()

    for _key, _value in (scan_options or {}).items():
        if _value:
            kwargs[_key] = True

    if scan_type == "metadata":
        kwargs["metadata_only"] = True

    elif scan_type == "genres":
        # Provider genre refresh only: metadata_only suppresses popularity,
        # singles and finalise; genres_only marks the distinct scan family.
        kwargs["genres_only"] = True
        kwargs["metadata_only"] = True

    elif scan_type == "singles":
        kwargs["singles_only"] = True

    elif scan_type == "singles_detection":
        kwargs["singles_with_missing_popularity"] = True

    elif scan_type == "popularity":
        # Popularity-only: score + rate on popularity alone, no singles
        # detection / metadata / cover work (matches the dashboard's
        # "Popularity" scan mode).
        kwargs["popularity_only"] = True

    elif scan_type == "finalise":
        # Finalise: finalise every album for this artist/album straight from
        # the data already in the database — file-tag sync, star ratings and
        # playlists — recomputing popularity/singles ONLY where they are
        # MISSING. Mirrors the dashboard's "Finalise" mode exactly: it rides
        # the singles machinery for the stored-score reuse and adds the
        # finalise gates.
        kwargs["singles_only"] = True
        kwargs["finalise_only"] = True

    return kwargs


# =============================================================================
# TARGETED SCANS
# =============================================================================

def run_popularity_artist_scan(
    artist: str,
    *,
    force: bool = False,
    scan_type: str = "popularity",
    **scan_options: Any,
) -> Any:
    """Run a scan for a single artist."""

    kwargs = _build_targeted_popularity_kwargs(
        artist=artist,
        force=force,
        scan_type=scan_type,
        **scan_options,
    )

    return run_popularity_scan(**kwargs)


def run_popularity_album_scan(
    artist: str,
    album: str,
    *,
    force: bool = False,
    scan_type: str = "popularity",
    **scan_options: Any,
) -> Any:
    """Run a scan for a single album."""

    kwargs = _build_targeted_popularity_kwargs(
        artist=artist,
        album=album,
        force=force,
        scan_type=scan_type,
        **scan_options,
    )

    return run_popularity_scan(**kwargs)


def run_popularity_track_scan(
    artist: str,
    album: str,
    track_id: str,
    *,
    force: bool = False,
    scan_type: str = "popularity",
) -> Any:
    """Scan ONE track, using the album's stored rows as rating context.

    The album is still LOADED in full (prep, z-score references, live/
    compilation detection); only the requested track is processed and written.
    Sibling rows contribute their stored scores/stars so the track is rated
    against the same album distribution a full album scan would use.
    """

    kwargs = _build_targeted_popularity_kwargs(
        artist=artist,
        album=album,
        track_id=track_id,
        force=force,
        scan_type=scan_type,
    )

    return run_popularity_scan(**kwargs)
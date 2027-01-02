"""Staged popularity scan runner with completeness checks."""

from __future__ import annotations

import json
import math
import time
import re
import socket
import inspect
import threading
import concurrent.futures
from collections import Counter
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Callable, TypeVar

import structlog
from sqlalchemy import bindparam, text

# Enforce a global OS-level socket timeout for the entire worker process.
# This acts as an absolute kill-switch for any standard library socket calls
# preventing infinite hangs from underlying connection issues.
socket.setdefaulttimeout(30.0)

# Database
from db.engine import DatabaseUnavailable as _DatabaseUnavailable
from db.engine import db_session
from db.repositories.popularity_cache import upsert_track_popularity_bulk
from db.repositories.tracks import DeferredPersistSink, upsert_tracks_bulk

# Config & Helpers
from helpers.config_helpers import (
    get_config,
    get_feature,
    get_prefetch_budget_seconds,
    get_track_timeout_seconds,
)
from helpers.logging_config import log_scan_detail, log_unified
from helpers.normalization_service import (
    is_track_artist_placeholder,
    preserve_title_performance_markers,
    safe_album_rename,
    strip_featured_artist,
)

# API Clients & Services
from api_clients.discogs import DiscogsClient
from api_clients.listenbrainz import get_recording_tags_batch

# Popularity & Scan Services
from services.catalog.album_classification_service import (
    classify_compilation_category,
    detect_live_album_type,
    is_bonus_track_title,
    is_instrumental_track_title,
    normalize_primary_release_type,
    should_exclude_track_from_stats,
)
from services.metadata.album_missing_service import get_missing_tracks
from services.metadata.album_name_update_service import (
    apply_album_name_update,
    repair_album_annotations,
    resolve_album_name,
)
from services.metadata.album_tag_sync_service import sync_album_file_tags
from services.enrichment.album_release_snapshot import build_album_release_snapshot
from services.popularity.popularity_cache_policy import should_freeze_track
from services.popularity.popularity_cache_service import prefetch_artist_popularity
from services.popularity.popularity_matching import normalize_for_aggregation
from services.popularity.popularity_math import (
    ALBUM_RELATIVE_MIN_ALBUM_TRACKS,
    apply_album_relative_popularity,
    apply_track_artist_relative_popularity,
    reanchor_scores_to_album_relative,
)
from services.popularity.popularity_sources import (
    _position_title_corroborates,
    album_recording_batch_key,
    get_lastfm_artist_max_listeners,
    get_listenbrainz_album_tracklist_with_release,
    track_identity_key,
)
from services.popularity.progress_tracker import finish, start, update
from services.popularity import scan_cancellation as _scan_cancellation
from services.popularity.release_cache_service import (
    artist_release_cache_is_fresh,
    get_artist_promo_titles,
    get_artist_single_titles,
    populate_missing_release_tracklists,
    prefetch_artist_releases,
    refresh_missing_releases_for_artist,
)
from services.popularity.scan_hooks import (
    apply_context_fields_to_track,
    get_stat_eligible_tracks,
    prepare_tracks_for_album,
)
from services.popularity.stages.album_stage import enrich_album, enrich_album_extras, ensure_album_type
from services.popularity.stages.finalise_stage import (
    _sync_essential_playlist,
    _essential_playlists_enabled,
    _essential_strip_guest_credit,
    _fetch_essential_featured_rows,
    finalise_scan,
    post_album_star_ratings,
    refresh_genre_playlist_covers_for_artist,
    refresh_genre_playlists_for_albums,
    _genre_refresh_config,
    _playlist_genres_from_rows,
)
from services.popularity.stages.load_stage import load_candidates
from services.popularity.stages.track_stage import _stage_is_forced, process_track
from services.scanning.scan_history_service import record_scan, was_album_scanned
from services.scanning.scan_state import (
    clear_album_scan_checkpoint,
    get_album_scan_checkpoint,
    get_scan_progress_path,
    is_stop_requested,
    save_album_scan_checkpoint,
    save_artist_scan_checkpoint,
    write_progress_with_current_artist,
)
from services.enrichment.single_detection_context_service import get_artist_lastfm_context
from services.enrichment.cover_detection_service import detect_covers_for_album

logger = structlog.get_logger(__name__)

T = TypeVar("T")

# Must mirror the source columns consumed by
# services.metadata.genre_aggregation_service.get_track_recommendations().
# Checking only a subset would flag albums whose genres came from a
# non-listed source as permanently incomplete, forcing an endless rerun.
_GENRE_SOURCE_FIELDS: tuple[str, ...] = (
    "lastfm_tags",
    "musicbrainz_genres",
    "discogs_genres",
    "listenbrainz_genres",
    "spotify_genres",
    "essentia_genres",
    "manual_genres",
    "navidrome_genres",
)

#: How long a "checked against the album release" stamp stays terminal.
#:
#: A release-bound album must be forced through ONCE to apply the release-track
#: and artist IDs its release already carries. Re-checking forever would rerun
#: every album whose folder holds extras no release track can map. The stamp
#: ages out so a corrected release or a newly added edition is retried monthly.
_RELEASE_IDENTITY_RETRY_DAYS = 30
_CONFIRMED_MISS_RETRY_DAYS = 30
#: Total enrich attempts for one album before parking it in the durable retry
#: queue. One immediate retry absorbs a transient provider stall; repeated
#: 120s timeouts must not hold the whole scan on one album forever.
_ALBUM_ENRICH_MAX_ATTEMPTS = 2

_EMPTY_GENRE_MARKERS: tuple[Any, ...] = (None, "", [], {}, "null", "none", "[]", "{}")


def _track_has_assessed_score(track: dict[str, Any]) -> bool:
    """Has this track's popularity score been ASSESSED (not necessarily > 0)?

    ⚠️ The ``is not None`` guard is load-bearing, and so is NOT using
    ``or ""``: ``0.0 or ""`` evaluates to ``""``, so a falsy zero would read
    as "not scored". A stored 0.0 IS an assessment — the score ran and
    answered genuinely zero (LF 0, LB 0 — the "1996 #011 - Quad City Dj's"
    row in the reported re-scan log). Requiring ``> 0`` made a genuinely-
    unknown track block its album's skip forever: "no changes detected" never
    fired, so the whole album re-ran on every scan and produced the same 0.0.
    Only NULL / empty means the pass never scored the track.
    """
    value = track.get("final_score")
    return value is not None and str(value).strip() != ""


def _release_identity_checked_recently(track: dict[str, Any]) -> bool:
    """Was this row checked against its album's MusicBrainz release recently?

    A fresh ``release_identity_checked_at`` means the scan fetched the release
    and either wrote this track's release identity or could not map the row (an
    extra). Re-running produces the same answer, so the completeness gate must
    not force the album through for it.
    """
    raw = track.get("release_identity_checked_at")
    if not raw:
        return False
    if isinstance(raw, datetime):
        checked = raw
    else:
        try:
            checked = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - checked < timedelta(
        seconds=_RELEASE_IDENTITY_RETRY_DAYS * 86400
    )


def _metadata_lookup_checked_recently(
    track: dict[str, Any],
    field: str,
    *,
    days: int | None = None,
) -> bool:
    """True when a confirmed metadata lookup stamp is still within its window."""
    raw = track.get(field)
    if not raw:
        return False
    if isinstance(raw, datetime):
        checked = raw
    else:
        try:
            checked = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    window_days = _CONFIRMED_MISS_RETRY_DAYS if days is None else max(1, int(days))
    return datetime.now(timezone.utc) - checked < timedelta(days=window_days)


def _album_is_release_bound(tracks: list[dict[str, Any]]) -> bool:
    """True when the album carries a MusicBrainz release or release-group id."""
    for track in tracks or []:
        if str(track.get("musicbrainz_album_mbid") or "").strip():
            return True
        if str(track.get("musicbrainz_releasegroupid") or "").strip():
            return True
    return False


def _album_release_identity_incomplete(tracks: list[dict[str, Any]]) -> bool:
    """True when fetching the album release can still fill a track field."""
    return any(
        not str(
            _t.get("recording_mbid")
            or _t.get("mbid")
            or _t.get("musicbrainz_trackid")
            or ""
        ).strip()
        or not str(_t.get("musicbrainz_releasetrackid") or "").strip()
        or not str(_t.get("musicbrainz_workid") or "").strip()
        or not str(_t.get("genres") or "").strip()
        or not str(_t.get("writer") or "").strip()
        or (
            "musicbrainz_artistid" in _t
            and not str(_t.get("musicbrainz_artistid") or "").strip()
            and not (
                "artist_mbid_checked_at" in _t
                and _metadata_lookup_checked_recently(
                    _t, "artist_mbid_checked_at"
                )
                and (
                    "release_identity_checked_at" not in _t
                    or _release_identity_checked_recently(_t)
                )
            )
        )
        for _t in tracks or []
    )


def _provider_wait_max_seconds() -> float:
    """How long a scan may wait out a provider outage before it says so.

    ⚠️ This is an ALERT THRESHOLD, not a cap: the scan still waits (the user's
    rule is that a scan always tries to complete, even if it has to wait), but
    once the wait passes this many seconds it logs one warning line so a long
    outage is visible instead of silent. 0 disables the warning.
    """
    try:
        value = float(
            get_feature("provider_outage_max_wait_seconds", 6 * 3600) or 0
        )
    except Exception:
        value = 6 * 3600.0
    return max(0.0, value)


class _AlbumParkedForMusicBrainz(Exception):
    """Raised when an album is parked because the MusicBrainz breaker is open."""

    def __init__(self, artist: str, album: str, reason: str = "") -> None:
        self.artist = artist
        self.album = album
        self.reason = reason
        super().__init__(reason or f"MusicBrainz unavailable for {artist} — {album}")


def _park_album_for_musicbrainz_retry(
    artist: str,
    album: str,
    options: dict[str, Any] | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Persist one album for a later retry instead of sleeping the scan."""
    artist = str(artist or "").strip()
    album = str(album or "").strip()
    if not artist or not album:
        return {"queued": False, "error": "missing artist or album"}
    opts = options or {}
    payload: dict[str, Any] = {
        "artist": artist,
        "album": album,
        "force": bool(opts.get("force")),
        "metadata_only": bool(opts.get("metadata_only")),
        "popularity_only": bool(opts.get("popularity_only")),
        "singles_only": bool(opts.get("singles_only")),
        "genres_only": bool(opts.get("genres_only")),
        "finalise_only": bool(opts.get("finalise_only")),
    }
    track_id_filter = str(opts.get("track_id_filter") or "").strip()
    if track_id_filter:
        payload["track_id_filter"] = track_id_filter
    try:
        from services.enrichment.musicbrainz_retry_queue import (
            enqueue_musicbrainz_retry,
        )

        result = enqueue_musicbrainz_retry(
            "scan_album",
            payload,
            retry_key=f"scan_album|{artist.casefold()}|{album.casefold()}",
            priority=3,
            last_error=str(reason or "MusicBrainz circuit breaker open"),
        )
        if result.get("queued"):
            log_unified(
                f"[SCAN] MusicBrainz unavailable — parked '{artist} — {album}' "
                "for durable retry"
            )
        return result
    except Exception as exc:
        logger.debug(
            "Album MusicBrainz retry enqueue failed",
            artist=artist,
            album=album,
            error=str(exc),
        )
        return {"queued": False, "error": str(exc)}


def _wait_for_musicbrainz(
    *,
    artist: str,
    album: str,
    should_stop: Callable[[], bool] | None = None,
    options: dict[str, Any] | None = None,
) -> bool:
    """Wait until MusicBrainz is usable again. Returns False only on stop.

    ⚠️ THE SCAN WAITS THROUGH A PROVIDER OUTAGE — IT DOES NOT PARK THE ALBUM.
    The previous behaviour parked the album in ``musicbrainz_retry_queue`` and
    unwound to the next one ("MusicBrainz unavailable — parked ..."). That is
    wrong for the album scan the user asked to run: the scan ended with 0
    tracks processed. The requirement is that a scan always attempts to
    complete, even if it has to wait, so this polls until the circuit breaker
    closes (or the scan is stopped/cancelled).

    ``options["_scan_activity"]`` is the scan heartbeat's ``touch``; it is
    called while waiting so the stall watchdog (1800 s quiet) does not cancel
    a scan that is deliberately waiting on the provider. The heartbeat's
    activity label is switched to "waiting for MusicBrainz …" while waiting
    (and restored afterwards) so the dashboard shows WHY the scan is quiet.
    """
    if should_stop and should_stop():
        return False
    try:
        from api_clients.musicbrainz_http import circuit_remaining_seconds
    except Exception:
        return True

    def _touch() -> None:
        callback = (options or {}).get("_scan_activity")
        if callable(callback):
            try:
                callback()
            except Exception:
                pass

    _set_activity = (options or {}).get("_scan_set_activity")
    _get_activity = (options or {}).get("_scan_get_activity")
    _previous_activity = None
    if callable(_set_activity):
        try:
            if callable(_get_activity):
                _previous_activity = _get_activity()

            def _waiting_label() -> str:
                try:
                    _remaining = max(0.0, float(circuit_remaining_seconds() or 0.0))
                except Exception:
                    _remaining = 0.0
                return (
                    "waiting for MusicBrainz to recover "
                    f"({int(_remaining) + 1}s remaining)"
                )

            _set_activity(_waiting_label)
        except Exception:
            _set_activity = None

    started = time.monotonic()
    logged_at = -1e9
    _wait_cap_warned = False
    try:
        _max_wait = float(_provider_wait_max_seconds() or 0.0)
    except Exception:
        _max_wait = 0.0
    try:
        while True:
            if should_stop and should_stop():
                return False
            try:
                remaining = float(circuit_remaining_seconds() or 0.0)
            except Exception:
                remaining = 0.0
            if remaining <= 0.0:
                waited = time.monotonic() - started
                if waited >= 1.0:
                    log_unified(
                        f"[SCAN] MusicBrainz is available again after {int(waited)}s — "
                        f"continuing '{artist} — {album}'"
                    )
                return True
            _touch()
            now = time.monotonic()
            if not _wait_cap_warned and _max_wait > 0 and (now - started) >= _max_wait:
                _wait_cap_warned = True
                log_unified(
                    f"[SCAN] MusicBrainz has been unavailable for {int(now - started)}s "
                    f"— past provider_outage_max_wait_seconds ({int(_max_wait)}s); "
                    f"still waiting before '{artist} — {album}'"
                )
            if (now - logged_at) >= 30.0:
                logged_at = now
                log_unified(
                    f"[SCAN] Waiting for MusicBrainz to recover before '{artist} — {album}' "
                    f"(waited {int(now - started)}s, breaker {int(remaining) + 1}s remaining)"
                )
            time.sleep(min(1.0, max(0.05, remaining)))
    finally:
        if callable(_set_activity):
            try:
                _set_activity(_previous_activity)
            except Exception:
                pass


def _recording_mbid_checked_recently(track: dict[str, Any]) -> bool:
    """Was this track's recording-MBID search completed within the window?

    Mirrors the in-memory negative ``_mbid_cache`` TTL (``_MBID_NEGATIVE_TTL_
    SECONDS``) so the DB stamp and the process-local cache cannot disagree
    about how long a confirmed miss stays authoritative. A fresh stamp means
    the MusicBrainz recording search already returned nothing for this track —
    re-running it on the next scan would return the same nothing, so the
    album-skip gate must not force the whole album through again for it.
    """
    from datetime import datetime, timedelta, timezone

    raw = track.get("recording_mbid_checked_at")
    if not raw:
        return False
    if isinstance(raw, datetime):
        checked = raw
    else:
        try:
            checked = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    try:
        from services.enrichment.musicbrainz_service import _MBID_NEGATIVE_TTL_SECONDS

        window = timedelta(seconds=int(_MBID_NEGATIVE_TTL_SECONDS))
    except Exception:
        window = timedelta(days=7)
    return datetime.now(timezone.utc) - checked < window


def _bounded_call_report(
    func: Callable[..., T],
    *args: Any,
    section: str = "bounded_call",
    log_context: dict[str, Any] | None = None,
    seconds: float | None = None,
    label: str | None = None,
    **kwargs: Any,
) -> Any:
    try:
        sig = inspect.signature(func)
        parameters = sig.parameters
        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        if not has_kwargs:
            allowed_keys = set(parameters.keys())
            kwargs = {k: v for k, v in kwargs.items() if k in allowed_keys}
    except Exception:
        pass

    context = dict(log_context or {})
    if label:
        context.setdefault("label", label)

    start_ts = time.monotonic()
    logger.debug("[SCAN] section started", section=section, **context)

    if seconds is None:
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            logger.exception(
                "[SCAN] section failed",
                section=section,
                elapsed_s=round(time.monotonic() - start_ts, 3),
                error=f"{type(exc).__name__}: {exc}",
                **context,
            )
            return {}
        else:
            logger.debug(
                "[SCAN] section completed",
                section=section,
                elapsed_s=round(time.monotonic() - start_ts, 3),
                **context,
            )
            return result

    _outcome: dict[str, Any] = {}
    _errors: list[BaseException] = []
    from services.scan_work_cancel import (
        ScanWorkCancelled,
        bind_cancel_token,
        create_child_cancel_token,
    )

    cancel_token = create_child_cancel_token()

    def _target() -> None:
        with bind_cancel_token(cancel_token):
            try:
                _outcome["result"] = func(*args, **kwargs)
            except BaseException as exc:
                _errors.append(exc)

    thread = threading.Thread(target=_target, name=f"bounded-call-{section}", daemon=True)
    thread.start()
    thread.join(timeout=seconds)
    elapsed = round(time.monotonic() - start_ts, 3)

    if thread.is_alive():
        # Tell the abandoned worker to unwind at its next provider wait/retry
        # checkpoint instead of sleeping out breaker windows and reopening the
        # breaker for minutes after the scan has moved on.
        cancel_token.set()
        logger.warning(
            "[SCAN] section abandoned (timeout)",
            section=section,
            elapsed_s=elapsed,
            budget_seconds=seconds,
            **context,
        )
        return {
            "ok": False,
            "result": None,
            "abandoned": True,
            "reason": f"exceeded {seconds}s budget",
            "budget_seconds": seconds,
            "cancel_token": cancel_token,
            # ⚠️ The worker is STILL RUNNING. Callers that need to stop it (or
            # merely to know how many are outstanding) need the handle itself;
            # returning only a boolean is what let abandoned artists pile up
            # silently, each still holding a DB connection and rate-limiter
            # slots. ``thread`` is a daemon, so an unreachable straggler can
            # never block interpreter shutdown.
            "thread": thread,
        }

    if _errors:
        exc = _errors[0]
        if isinstance(exc, ScanWorkCancelled):
            logger.debug(
                "[SCAN] section cancelled",
                section=section,
                elapsed_s=elapsed,
                **context,
            )
            return {
                "ok": False,
                "result": None,
                "abandoned": True,
                "reason": "cancelled",
                "budget_seconds": seconds,
                "cancel_token": cancel_token,
            }
        logger.exception(
            "[SCAN] section failed",
            section=section,
            elapsed_s=elapsed,
            error=f"{type(exc).__name__}: {exc}",
            **context,
        )
        return {
            "ok": False,
            "result": None,
            "abandoned": False,
            "reason": f"{type(exc).__name__}: {exc}",
            "budget_seconds": seconds,
        }

    logger.debug(
        "[SCAN] section completed",
        section=section,
        elapsed_s=elapsed,
        **context,
    )
    return {
        "ok": True,
        "result": _outcome.get("result"),
        "abandoned": False,
        "reason": None,
        "budget_seconds": seconds,
    }


def _resolve_album_budget() -> float | None:
    """Read the per-track wall-clock allowance, or None when disabled.

    The per-album budget is DERIVED from the single knob
    ``popularity.track_timeout_seconds`` (see ``_scale_album_budget``): each
    track of the album gets that much wall-clock.  ``None`` means "no budget":
    ``_bounded_call_report(seconds=None)`` runs the call directly with no join
    at all, which is what ``0`` must mean.
    """
    try:
        resolved = int(get_track_timeout_seconds())
    except Exception:
        return 30.0
    return None if resolved <= 0 else float(resolved)


def _scale_album_budget(base: float | None, track_count: int) -> float | None:
    """Per-album budget for a phase processing *track_count* tracks.

    ``base`` is the per-track allowance (``track_timeout_seconds``; ``None``
    when the budget is disabled, which passes through untouched so ``0`` keeps
    meaning "never skip").  The album budget is exactly ``base * track_count``:
    each track gets the per-track allowance, so a big compilation that must
    look up every track online is sized by its real work — while a genuinely
    hung album is still bounded by the same product.  Small albums get
    proportionally small budgets: the per-track unit IS the knob the operator
    controls, so no separate flat floor exists.
    """
    if base is None or track_count <= 0:
        return base
    return float(base * int(track_count))


#: Album-phase workers that hit the per-album budget and are STILL RUNNING.
#: One module-level list on purpose: the three ``_bounded_album_phase`` call
#: sites live in different scopes, and the cap only means something if it is a
#: property of the RUN — otherwise every scope starts its own count at zero.
_abandoned_album_workers: list[Any] = []


def _track_abandoned_album_worker(report: dict[str, Any]) -> None:
    """Register a straggler from *report* and drain down to the configured cap.

    ``_bounded_call_report`` gives up at the budget but the daemon thread it
    spawned keeps running, holding a DB-pool connection and a rate-limiter slot.
    The artist-level path has always handed these to
    ``_drain_abandoned_workers``; the album path returned only the sentinel, so
    album stragglers piled up unchecked — which is the same cascade, one level
    down: the next album waited on a pool the previous one had not let go of.

    The wait is still bounded (deadline + iteration ceiling), so draining can
    never become a new way for one album to stall the scan.
    """
    worker = report.get("thread")
    if worker is not None:
        _abandoned_album_workers.append(worker)

    try:
        from services.scanning.abandoned_workers import (
            drain_abandoned_workers,
            resolve_max_live_abandoned,
        )

        drain_abandoned_workers(
            _abandoned_album_workers,
            0,
            resolve_max_live_abandoned(),
            label="[SCAN]",
        )
    except Exception as exc:
        # Never let the bookkeeping become a new failure mode for a phase that
        # has already been abandoned.
        logger.debug("Abandoned album worker drain failed", error=str(exc))


def _bounded_album_phase(
    func: Callable[..., T],
    *args: Any,
    seconds: float | None,
    section: str,
    log_context: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Run one PHASE of an album under the per-album budget.

    ⚠️⚠️ RETURNS THE FUNCTION'S OWN RESULT, never the budget report.

    WHY THE ALBUM IS THE RIGHT UNIT
    -------------------------------
    A stuck call looks like ONE album not finishing, so bounding the album
    isolates the damage to that album. Bounding the ARTIST instead made the
    budget a size limit: ``get_all_artists`` groups by
    ``COALESCE(NULLIF(TRIM(album_artist),''), TRIM(artist))``, so
    "Various Artists" is a single row holding every compilation in the
    library, and it was abandoned wholesale for legitimately being large::

        Various Artists  abandoned  exceeded 1800.0s budget

    On exceed this returns an ``abandoned`` sentinel and the caller SKIPS the
    rest of that album and moves to the next one — the artist keeps its
    remaining albums. Deliberately NOT wired to ``scan_cancellation``: that
    registry is keyed per ARTIST, so cancelling from here would unwind every
    remaining album of the artist and recreate the original problem one level
    down.

    ``seconds=None`` runs the phase unbounded (the budget is disabled).

    ⚠️⚠️ WHY IT UNWRAPS
    -------------------
    ``_bounded_call_report`` has TWO return conventions:

        ``seconds is None``    -> the function's RAW result
        ``seconds`` is a value -> a WRAPPER ``{"ok", "result", "abandoned", ...}``

    Passing ``seconds`` straight through meant every call site silently started
    receiving the wrapper as soon as a per-album budget was configured (it is by
    default). The damage was quiet and severe:

      * ``album_result = wrapper`` -> ``wrapper.get("detected_album_type")`` is
        ``None``, so the log read ``Album enriched: ... (type=None)`` even
        though the stage had resolved ``album+compilation``.
      * ``_track_results_ordered = wrapper`` -> not a list, so
        ``_track_phase_is_incomplete()`` reported **"did not complete" for a
        phase that finished perfectly**. The album was skipped, its tracks were
        never appended to ``results``, and the run ended with
        "All albums were skipped" / "0 tracks processed" — so SINGLE DETECTION
        never ran during a full scan, even though the per-track logs showed
        every verdict being computed. The same skip also starved the
        missing-track snapshot, which is written later in the same loop body.

    So the wrapper is unwrapped HERE and only the ABANDONMENT is propagated, as
    a sentinel the caller can recognise. Returning the raw value keeps these
    call sites exactly as they were before the budget existed.
    """
    report = _bounded_call_report(
        func,
        *args,
        seconds=seconds,
        section=section,
        log_context=log_context,
        **kwargs,
    )

    # ``seconds is None`` IS the discriminator, and naming it is what makes the
    # two conventions unambiguous: in that mode ``_bounded_call_report`` returns
    # the function's own result, whatever its shape. (Sniffing the payload alone
    # would misfire if a phase legitimately returned a dict carrying an
    # "abandoned" key.) The shape test stays as a guard so a non-report can
    # never be unwrapped to ``None``.
    if seconds is None or not isinstance(report, dict) or "abandoned" not in report:
        return report

    if report.get("abandoned"):
        # The worker is STILL RUNNING and the budget only stopped WAITING for
        # it — hand it to the drain before the next album starts, so a slow
        # provider cannot keep occupying the pool it just exhausted.
        _track_abandoned_album_worker(report)

        # Propagate ONLY the abandonment, in the shape the callers already
        # understand (they test ``result.get("abandoned")`` / non-list).
        return {
            "ok": False,
            "abandoned": True,
            "reason": report.get("reason"),
            "budget_seconds": report.get("budget_seconds"),
        }

    # ⚠️ A FAILURE (ok=False, not abandoned) unwraps to ``report["result"]``,
    # which is ``None``. That is deliberate and matches the pre-budget behaviour
    # of ``_bounded_call_report(seconds=None)`` — but it means the caller must not
    # assume a list. ``_track_phase_is_incomplete`` treats any non-list as
    # incomplete, so a failed track phase still skips its album instead of being
    # zipped against ``None``.
    return report.get("result")


def _album_phase_was_abandoned(result: Any) -> tuple[bool, str]:
    """Classify a bounded album-phase result as ``(abandoned, reason)``.

    Factored out of the loop so the DECISION can be tested behaviourally. A
    source-text assertion cannot catch a branch being neutered (``if False``
    leaves the text intact), and this decision is the whole point of the
    change: an abandoned album is skipped while the artist continues.
    """
    if isinstance(result, dict) and result.get("abandoned"):
        return True, str(result.get("reason") or "exceeded its time budget")
    if isinstance(result, dict) and result.get("album_scan_in_progress"):
        # The per-album guard refused this attempt because a previous
        # (abandoned) worker is still enriching the album — a fast empty
        # return that must never be mistaken for a completed phase.
        return True, "previous enrichment is still in progress"
    return False, ""


def _track_phase_is_incomplete(result: Any) -> bool:
    """True when the album's track phase did NOT return its results.

    ``_execute_track_jobs_safely`` ALWAYS returns a list (it pre-allocates
    ``[None] * len(track_jobs)``), so a non-list can only mean the phase produced
    no results at all:

      * the ``abandoned`` sentinel from the per-album budget,
      * ``{}`` / ``None`` — what ``_bounded_call_report`` yields when the call
        RAISED, and what the unwrap in ``_bounded_album_phase`` passes on.

    Classifying the failure shapes as incomplete is load-bearing, not defensive:
    the caller's next step is ``zip(_track_jobs, _track_results_ordered)``, which
    raises ``TypeError`` on ``None`` and silently yields ZERO pairs on ``{}`` —
    either way the album's tracks are lost without a skip.

    ⚠️ WHY THIS IS ONLY SOUND NOW: this test is the ``not isinstance(result,
    list)`` form, and while ``_bounded_album_phase`` forwarded the budget
    WRAPPER a phase that had finished PERFECTLY also arrived here as a dict. Every
    album was therefore reported "did not complete", skipped, and its Single
    verdicts discarded. The fix belongs in the UNWRAP, not here — do not "tighten"
    this into a shape check for an ``abandoned`` key, or the failure shapes above
    stop skipping their album.
    """
    return not isinstance(result, list)


def _track_failure_ratio(results: Any) -> float:
    """Fraction of an album's track jobs that returned ``None``.

    ⚠️ A CHEAP EARLY-OUT, NOT A REPLACEMENT FOR THE BUDGET.

    ``process_track`` returns ``None`` when a worker crashed. A provider outage
    already fails fast through the client circuit breaker/host cooldown, so the
    ratio is rarely high for that reason. A mass failure from a NON-provider
    cause (DB errors, a bad payload) is different: the bounded post-singles phase
    would still spend its whole budget reaching the same conclusion. This check
    costs one pass over the results and skips the expensive enrichment/cover work
    when most of the album could not be processed. The budget bound stays in
    place for the slow-but-healthy case.
    """
    if not isinstance(results, list) or not results:
        return 0.0
    failed = sum(1 for result in results if result is None)
    return failed / len(results)


def _zero_track_summary(
    abandoned_albums: int,
    skipped_albums: int,
    parked_albums: int = 0,
) -> str:
    """The honest summary for a scan that processed NO tracks.

    ⚠️ ``skipped_albums`` conflates TWO unrelated outcomes: albums skipped
    because they were already up to date, and albums ABANDONED for exceeding
    their per-album time budget (both the enrich phase and the track phase
    increment it). Reporting every case as "recently scanned or up to date" was
    a lie whenever the real cause was the budget — and the advice it gave
    ("Run in Forced mode to rescan") CANNOT help, because ``force`` only
    bypasses the up-to-date check, not the budget, so the same album is
    abandoned again on the next run.

    ⭐ Factored out as a pure function so the DECISION can be tested by CALLING
    it; a source-text assertion cannot catch a neutered branch.
    """
    if abandoned_albums:
        msg = (
            f"Popularity Scan - no tracks processed: {abandoned_albums} album(s) "
            "exceeded their time budget ("
            f"{skipped_albums} album(s) skipped in total). Raise the 'Per-Track Scan "
            "Timeout' in Config — the per-track allowance, of which an album's budget "
            "is that × its track count — or set it to 0 to disable the budget, then "
            "rescan. Forced mode does NOT bypass the budget."
        )
        if parked_albums:
            msg += (
                f" {parked_albums} album(s) were also parked for durable retry "
                "because MusicBrainz was unavailable."
            )
        return msg
    if parked_albums:
        return (
            f"Popularity Scan - no tracks processed: {parked_albums} album(s) "
            "were parked for durable retry because MusicBrainz was unavailable "
            "or the album exceeded its per-album time budget "
            f"({skipped_albums} album(s) skipped in total). They will be retried "
            "automatically from the retry queue; Forced mode does not bypass "
            "the MusicBrainz circuit breaker or the budget."
        )
    return (
        "Popularity Scan - All albums were skipped (recently scanned or up to "
        "date). Run in Forced mode to rescan."
    )


def is_album_incomplete(
    tracks: list[dict[str, Any]],
    *,
    require_all_genre_sources: bool = False,
    include_metadata_targets: bool = True,
    album_is_bound: bool | None = None,
) -> tuple[bool, str]:
    """Is any track of this album still missing something a re-run could fill?

    Every rule here has the same shape: *only require what a metadata re-run
    can actually produce*. Requiring an unfillable field is how an album ends up
    re-running on EVERY scan forever while the answer never changes.

    ``album_is_bound`` lets a caller judging ONE track pass the album's own
    answer instead of judging the single row (the album is release-bound when
    ANY of its tracks carries the release/release-group id).
    """
    if not tracks:
        return True, "no tracks found"

    _album_is_bound = (
        _album_is_release_bound(tracks) if album_is_bound is None else bool(album_is_bound)
    )

    # ⚠️ A stored 0.0 is a COMPLETED score, not a missing one. The scan writes
    # ``final_score`` even when the answer is genuinely zero (LF 0, LB 0 — the
    # "1996 #011 - Quad City Dj's" case in the reported log), and requiring
    # ``> 0`` made that album FORCE through the whole pipeline on every scan:
    # the zero track is "incomplete" forever even though re-running the score
    # computes the same zero. Only NULL / empty means the pass never assessed
    # the track.
    required_single_fields = ("final_score", "musicbrainz_albumtype")

    for track in tracks:
        title = track.get("title")
        genres = str(track.get("genres") or "").strip()
        has_any_source_genre = any(
            track.get(_field) not in _EMPTY_GENRE_MARKERS
            for _field in _GENRE_SOURCE_FIELDS
        )

        # ── Genres ─────────────────────────────────────────────────────────
        #
        # Was ``if not genres or not has_any_source_genre`` — an OR, which made
        # a track UNFINISHABLE whenever ``genres`` came from somewhere the
        # source columns cannot reproduce (an album blend, a manual edit, a
        # Navidrome tag): the source columns stayed empty, so every metadata
        # scan re-ran the album and the answer never changed. That is the
        # reported endless re-run.
        #
        # Now it needs BOTH halves missing. A track whose genres arrived from
        # outside the per-source aggregation is finished; so is one whose
        # sources were consulted and simply returned nothing usable — checking
        # them again produces the same nothing.
        sources_tried = has_any_source_genre or bool(
            track.get("lastfm_last_updated")
            or track.get("listenbrainz_last_updated")
            or track.get("musicbrainz_last_updated")
            or track.get("discogs_last_updated")
        )
        if not genres and not sources_tried:
            return True, f"track '{title}' is missing genres/tags"

        # ⭐ A dedicated GENRE refresh retries every configured online source
        # that is still empty. Ordinary scans keep the cheaper "some genre
        # exists" rule above; this pass exists to fill the individual gaps.
        if require_all_genre_sources:
            _online_sources = (
                "musicbrainz_genres",
                "discogs_genres",
                "listenbrainz_genres",
                "lastfm_tags",
            )
            try:
                from services.popularity.popularity_cache_policy import (
                    discogs_genre_window_days as _discogs_window_days,
                    musicbrainz_genre_window_days as _mb_window_days,
                    provider_lookup_is_fresh as _provider_fresh,
                )
            except Exception:
                _discogs_window_days = lambda: 30
                _mb_window_days = lambda: 30
                _provider_fresh = lambda *_a, **_k: False
            for _source_field in _online_sources:
                if track.get(_source_field) not in _EMPTY_GENRE_MARKERS:
                    continue
                if _source_field == "musicbrainz_genres":
                    if _provider_fresh(
                        track.get("musicbrainz_last_updated"), _mb_window_days()
                    ):
                        continue
                elif _source_field == "discogs_genres":
                    if _provider_fresh(
                        track.get("discogs_last_updated"), _discogs_window_days()
                    ):
                        continue
                return True, f"track '{title}' is missing {_source_field}"

        for field in required_single_fields:
            if field == "musicbrainz_albumtype" and not include_metadata_targets:
                continue
            val = track.get(field)
            # ⚠️ See the note above: 0.0 is a real assessment for final_score,
            # so the ``<= 0`` arm must NOT run for it. ``musicbrainz_albumtype``
            # is a text column, so ``<= 0`` never applied there anyway.
            if field == "final_score":
                if val is None or val == "":
                    return True, f"track '{title}' missing final score"
            elif val is None or val == "":
                if (
                    field == "musicbrainz_albumtype"
                    and "musicbrainz_albumtype_checked_at" in track
                    and _metadata_lookup_checked_recently(
                        track, "musicbrainz_albumtype_checked_at"
                    )
                ):
                    continue
                return True, f"track '{title}' missing {field}"
            elif (
                field == "musicbrainz_albumtype"
                and "musicbrainz_albumtype_checked_at" in track
                and str(track.get("album_lookup_skip") or "").strip().lower()
                not in ("1", "true", "on", "yes")
                and not _metadata_lookup_checked_recently(
                    track, "musicbrainz_albumtype_checked_at"
                )
            ):
                return True, f"track '{title}' album type not verified against MusicBrainz"

        if not include_metadata_targets:
            continue

        mbid = str(track.get("recording_mbid") or track.get("mbid") or "").strip()
        if not mbid:
            # ── Durable "searched, found nothing" relief ───────────────────
            #
            # A missing recording MBID used to force the album through the
            # whole pipeline on every scan, because "a re-run could fill it".
            # But track_stage now persists ``recording_mbid_checked_at`` the
            # moment its MusicBrainz recording search CONFIRMS a miss — the
            # same outcome the in-memory negative ``_mbid_cache`` records, made
            # durable because that cache is per-process. A fresh stamp is
            # terminal: re-running the search returns the same nothing, so the
            # album may skip. The stamp ages out with the negative-cache TTL
            # (matching ``_MBID_NEGATIVE_TTL_SECONDS``), at which point the
            # track is re-searchable again (and the completeness gate re-applies).
            # A miss stamped while the search used a compilation PLACEHOLDER
            # ("Various Artists") is uninformative: track_stage now retries with
            # the file's own ARTIST tag when the row has a file. Do not let such
            # a stamp hide the album from the pass that can finally resolve it.
            _row_artist = str(track.get("artist") or "").strip()
            _placeholder_with_file = (
                (
                    not _row_artist
                    or is_track_artist_placeholder(_row_artist)
                )
                and bool(str(track.get("file_path") or "").strip())
            )
            if _recording_mbid_checked_recently(track) and not _placeholder_with_file:
                pass
            else:
                return True, f"track '{title}' missing recording MBID"

        if "musicbrainz_albumartistid" in track and not str(
            track.get("musicbrainz_albumartistid") or ""
        ).strip():
            if not (
                "album_artist_mbid_checked_at" in track
                and _metadata_lookup_checked_recently(
                    track, "album_artist_mbid_checked_at"
                )
            ):
                return True, f"track '{title}' missing album-artist MBID"

        if "musicbrainz_artistid" in track and not str(
            track.get("musicbrainz_artistid") or ""
        ).strip():
            if not (
                "artist_mbid_checked_at" in track
                and _metadata_lookup_checked_recently(
                    track, "artist_mbid_checked_at"
                )
                and (
                    "release_identity_checked_at" not in track
                    or _release_identity_checked_recently(track)
                )
            ):
                return True, f"track '{title}' missing artist MBID"

        if (
            mbid
            and "musicbrainz_workid" in track
            and not str(track.get("musicbrainz_workid") or "").strip()
        ):
            if not (
                "work_mbid_checked_at" in track
                and _metadata_lookup_checked_recently(
                    track, "work_mbid_checked_at"
                )
            ):
                return True, f"track '{title}' missing work MBID"

        # ── Release-derived identity, only when the album is bound ──────────
        #
        # A MusicBrainz release already carries each track's release-track id
        # and recording artist id, so an empty value on a RELEASE-BOUND album is
        # an UNAPPLIED update — exactly what a non-forced scan skipped while a
        # manual lookup filled it. The stamp guard keeps an extra that no release
        # track can map from forcing the album through on every scan:
        # ``release_identity_checked_at`` is written whenever the scan actually
        # resolved the release, whether or not this row mapped.
        #
        # The ``in track`` guards make this inert when a caller's SELECT does not
        # carry the columns (tests, older callers).
        if (
            _album_is_bound
            and mbid
            and "musicbrainz_releasetrackid" in track
            and "musicbrainz_artistid" in track
            and "release_identity_checked_at" in track
            and not _release_identity_checked_recently(track)
        ):
            if not str(track.get("musicbrainz_releasetrackid") or "").strip():
                return True, f"track '{title}' missing release-track MBID"
            if not str(track.get("musicbrainz_artistid") or "").strip():
                return True, f"track '{title}' missing artist MBID"

        # ── External identities, only when the row proves they're fillable ──
        #
        # Neither id can be conjured: a release-group id needs a release to
        # resolve it, and a Discogs album id needs the album to exist there.
        # Requiring them outright would flag every album that legitimately has
        # none and re-run it forever — the same trap the genre rule above just
        # escaped. Each is therefore required only when the row already carries
        # the evidence that makes it resolvable:
        #
        #   * a release MBID  → we are holding the release, so its release
        #     group is one lookup away;
        #   * Discogs genres  → Discogs already answered for THIS album, so its
        #     id exists and we simply failed to store it.
        #
        # The ``in track`` guards make this safe when a caller's SELECT does
        # not carry the column at all: a column the row never had is not a
        # field the row is missing.
        if "musicbrainz_releasegroupid" in track and "musicbrainz_album_mbid" in track:
            has_release = str(track.get("musicbrainz_album_mbid") or "").strip()
            has_rg = str(track.get("musicbrainz_releasegroupid") or "").strip()
            if has_release and not has_rg:
                if (
                    "release_group_checked_at" in track
                    and _metadata_lookup_checked_recently(
                        track, "release_group_checked_at"
                    )
                ):
                    pass
                else:
                    return True, f"track '{title}' missing release-group MBID"
            elif has_rg and not has_release:
                if not (
                    "release_mbid_checked_at" in track
                    and _metadata_lookup_checked_recently(
                        track, "release_mbid_checked_at"
                    )
                ):
                    return True, f"track '{title}' missing album MBID"
            elif not has_release and not has_rg:
                if not (
                    "release_group_checked_at" in track
                    and _metadata_lookup_checked_recently(
                        track, "release_group_checked_at"
                    )
                ):
                    return True, f"track '{title}' missing MusicBrainz release/release-group"

        if "discogs_album_id" in track and "discogs_genres" in track:
            discogs_knows_album = track.get("discogs_genres") not in _EMPTY_GENRE_MARKERS
            has_discogs_id = str(track.get("discogs_album_id") or "").strip()
            if discogs_knows_album and not has_discogs_id:
                if (
                    "discogs_album_id_checked_at" in track
                    and _metadata_lookup_checked_recently(
                        track, "discogs_album_id_checked_at"
                    )
                ):
                    pass
                else:
                    return True, f"track '{title}' missing Discogs album id"

    return False, ""


def _track_metadata_gap(
    track: dict[str, Any],
    *,
    album_is_bound: bool,
    require_all_genre_sources: bool = False,
) -> str | None:
    """The first thing a metadata pass could still fill for ONE track, or None.

    The per-track reading of :func:`is_album_incomplete`, so a scan can tell
    WHICH tracks of an album need the pass instead of treating the whole album
    as all-or-nothing.
    """
    incomplete, reason = is_album_incomplete(
        [track],
        require_all_genre_sources=require_all_genre_sources,
        album_is_bound=album_is_bound,
    )
    return reason if incomplete else None


def _track_popularity_due(track: dict[str, Any], *, force: bool = False) -> bool:
    """Would a popularity pass give this ONE track new work?

    Mirrors ``track_stage``'s cache decision: a scored track whose sources were
    all asked and whose stamps are inside the age-based window is reused as-is,
    so the pass can leave it alone. A missing score, a provider that was never
    asked, or a stamp older than the window means the track is due.
    """
    try:
        from services.popularity.popularity_cache_policy import (
            popularity_sources_are_complete,
            should_freeze_track,
            should_use_cached_score,
        )
    except Exception:  # pragma: no cover - defensive
        return True
    if force:
        return True
    if not _track_has_assessed_score(track):
        return True
    if not popularity_sources_are_complete(track):
        return True
    if should_freeze_track(track):
        return False
    return not should_use_cached_score(track)


def _track_singles_due(track: dict[str, Any]) -> bool:
    """True when this track has no fresh singles verdict."""
    try:
        from services.popularity.popularity_cache_policy import singles_detection_is_fresh
    except Exception:  # pragma: no cover - defensive
        return True
    return not singles_detection_is_fresh(track)


def _track_missing_listenbrainz(track: dict[str, Any]) -> bool:
    """True when this track has NO ListenBrainz answer yet.

    ⭐ THE SAME DEFINITION AS ``get_artists_missing_listenbrainz``: no stamp
    (never asked) AND no listen count. A count copied by the ISRC popularity
    sync — or a pre-stamp row — is DATA, not a gap, even with a NULL stamp.

    Used by the "missing ListenBrainz data only" scan to keep ONLY the tracks
    that actually need the lookup; the rest of the artist's albums are out of
    scope (reported: one missing track queued an artist whose scan then walked
    all 24 of their albums / 286 tracks).
    """
    if str(track.get("listenbrainz_last_updated") or "").strip():
        return False
    try:
        return float(track.get("listenbrainz_listens") or 0) <= 0
    except (TypeError, ValueError):
        return True


def album_due_track_ids(
    tracks: list[dict[str, Any]],
    *,
    options: dict[str, Any],
) -> list[str]:
    """Track ids a NORMAL (non-forced) pass over this album can actually change.

    ⭐ THE SCAN PLAN, PER ALBUM.

    A non-forced pass on an album that is not skipped used to run the album's
    enrichment and a track job for EVERY track, even when a single track had a
    gap. Reported (Ad Infinitum — Abyss): 10 tracks "Preserved · popularity
    frozen", 1 checked — yet the album waited 57s on the MusicBrainz breaker,
    ran cover detection and queued the tag write for all 11 files.

    A track is due when the pass this run represents can change it:

    * metadata pass  — :func:`_track_metadata_gap` says a field is still fillable;
    * popularity     — :func:`_track_popularity_due` (missing score, source never
      asked, or stamp older than the window, and not frozen);
    * singles        — :func:`_track_singles_due` (no stamp or past the window).

    ``finalise_only`` returns every track: a finalise pass rates the whole album
    from stored scores and subsets nothing.
    """
    tracks = [t for t in (tracks or []) if isinstance(t, dict)]
    if not tracks:
        return []

    metadata_only = bool(options.get("metadata_only"))
    genres_only = bool(options.get("genres_only"))
    popularity_only = bool(options.get("popularity_only"))
    singles_only = bool(
        options.get("singles_only")
        or options.get("singles_with_missing_popularity")
        or options.get("singles_detection_only")
    )
    finalise_only = bool(options.get("finalise_only"))
    if finalise_only:
        return [str(t.get("id") or "").strip() for t in tracks if str(t.get("id") or "").strip()]

    if options.get("missing_lb_only"):
        # ⭐ "Missing ListenBrainz data only" is a LISTENBRAINZ LOOKUP pass:
        # only the tracks with no LB answer are due — metadata gaps and the
        # singles verdict belong to the ordinary scan.
        return [
            str(t.get("id") or "").strip()
            for t in tracks
            if str(t.get("id") or "").strip() and _track_missing_listenbrainz(t)
        ]

    full_pass = not (metadata_only or genres_only or popularity_only or singles_only)
    check_metadata = metadata_only or genres_only or full_pass
    check_popularity = popularity_only or full_pass
    check_singles = singles_only or full_pass

    album_is_bound = _album_is_release_bound(tracks)
    forced_popularity = _stage_is_forced(options, "force_popularity_scoring")

    due: list[str] = []
    for track in tracks:
        track_id = str(track.get("id") or "").strip()
        if not track_id:
            continue
        if check_metadata and _track_metadata_gap(
            track,
            album_is_bound=album_is_bound,
            require_all_genre_sources=genres_only,
        ):
            due.append(track_id)
            continue
        if check_popularity and _track_popularity_due(track, force=forced_popularity):
            due.append(track_id)
            continue
        if check_singles and _track_singles_due(track):
            due.append(track_id)
            continue
    return due


def _cleanup_album_genres_in_scan(
    tracks: list[dict[str, Any]],
    *,
    artist: str = "",
    album: str = "",
) -> int:
    """Canonically clean stored Final Genres for every non-manual track row.

    The scan may skip an already-scored album, so cleanup must not depend on a
    metadata rerun. This runs before the skip gate, normalises casing, drops
    junk/non-genre tokens and clamps to the configured core/marker limits, and
    writes only rows whose value actually changed. User-manual genres are left
    untouched.

    ⚠️ ITS OWN SCAN SETTING (``features.genre_cleanup_during_scans``).
    This is a per-track rewrite (``finalise_genres`` on every row) that runs
    before the skip gate for every album the scan visits — a different action
    from "scanning" and one a load-time scan plan can legitimately skip. The
    flag (Scan Behaviour card, default on) turns it off without a code change,
    like ``repair_album_annotations`` does for the inline annotation repair.
    """
    try:
        from helpers.config_helpers import get_feature

        if not bool(get_feature("genre_cleanup_during_scans", True)):
            return 0
    except Exception:
        pass
    try:
        from helpers.config_helpers import get_genre_track_limit
        from services.enrichment.genre_aggregation_service import _marker_append_limit
        from services.enrichment.genre_resync_service import normalize_genre_value

        max_core = max(1, int(get_genre_track_limit()))
        max_markers = _marker_append_limit()
    except Exception:
        return 0

    updates: list[dict[str, Any]] = []
    for track in tracks or []:
        if not isinstance(track, dict):
            continue
        if str(track.get("genre_source") or "").strip().casefold() == "user_manual":
            continue
        before = str(track.get("genres") or "").strip()
        if not before:
            continue
        try:
            from services.enrichment.genre_finalise import (
                finalise_genres,
                render_genre_output,
            )

            _finalised = finalise_genres(
                before,
                row=track,
                album_context={"album": str(track.get("album") or album or "")},
                track_title=str(track.get("title") or ""),
            )
            after = render_genre_output(_finalised.get("genres") or [])
            _groups = json.dumps(
                _finalised.get("genre_source_groups") or {},
                ensure_ascii=False,
            )
        except Exception:
            continue
        if after == before:
            continue
        track_id = str(track.get("id") or "").strip()
        if not track_id:
            continue
        track["genres"] = after
        updates.append(
            {
                "id": track_id,
                "genres": after,
                "genre_source_groups": _groups,
            }
        )

    if not updates:
        return 0
    try:
        from sqlalchemy import text as _text

        from db.engine import db_session as _db_session

        with _db_session() as session:
            session.execute(
                _text(
                    "UPDATE tracks SET genres = :genres, "
                    "genre_source = 'popularr_generated', "
                    "genre_source_groups = :genre_source_groups "
                    "WHERE CAST(id AS TEXT) = :id"
                ),
                updates,
            )
            session.commit()
        logger.debug(
            "Canonicalised stored genres during scan",
            artist=artist,
            album=album,
            changed=len(updates),
        )
    except Exception as exc:
        logger.debug(
            "Scan genre cleanup persist failed",
            artist=artist,
            album=album,
            error=str(exc),
        )
    return len(updates)


def _tracks_without_singles_verdict(
    tracks: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Tracks of this album that never completed a singles assessment.

    ``single_detection_last_updated`` is stamped ONLY when detection ran to
    completion — ``track_stage``'s singles block is its sole writer and a
    raised exception leaves it untouched — so a row without one is a track the
    pass genuinely MISSED. A negative verdict still HAS a timestamp, which is
    what makes "assessed" safe to skip on.

    One definition, two callers: the ``skip_unchanged_albums`` gate and the
    opt-in singles gap fill. They must never disagree about "assessed" — two
    definitions of it is how a gate ends up unable to satisfy itself.
    """
    return [
        track
        for track in (tracks or [])
        if not (track or {}).get("single_detection_last_updated")
    ]


def _album_scored_but_never_rated(tracks: list[dict[str, Any]] | None) -> bool:
    """True when an album's tracks are SCORED but NONE of them have stars.

    This is the signature of a run interrupted between the per-album score
    persistence and the DEFERRED artist-level star flush (``_flush_artist_
    star_ratings`` runs at the artist boundary, not per album): every track
    was scored and written, but the pass stopped before any star was posted.
    The next NON-FORCED scan's skip gate would then SKIP the album as "no
    changes detected" (all tracks already carry ``final_score``) while its
    stars stay NULL forever — the reported "when an artist was rescanned with
    a non forced scan later on, it runs the finalize pass on it and no tracks
    are getting 5 star in the scan".

    The heal: count such an album as incomplete so the completeness override
    forces it through — where, with stored scores reused (no re-scoring, no
    network beyond the normal cached enrich), ``_post_album_stars`` finally
    assigns them. Safe by construction:

      * an album with NO scored track stays untouched (it is not "waiting for
        a flush", it was never rated for a reason);
      * an album where ANY track already has a star is left alone (a
        different, partial-rating story);
      * tracks excluded from stats (``exclude_from_stats``) are ignored on
        BOTH sides, so an all-excluded album is never forced through forever.
    """
    if not tracks:
        return False
    eligible = [t for t in tracks if not bool(t.get("exclude_from_stats"))]
    if not eligible:
        return False
    scored = any(float(t.get("final_score") or 0) > 0 for t in eligible)
    rated = any(int(t.get("stars") or 0) > 0 for t in tracks)
    return bool(scored) and not rated


def _stars_reconciled_is_false(value: Any) -> bool:
    """True only for an EXPLICIT falsy ``stars_reconciled``.

    ``None``/missing means "reconciled" — a row that predates the column was
    already finalised by the old deferred flush — so it must NOT trigger a
    re-run. Only a stored ``FALSE`` (provisional stars) does.
    """
    return value is not None and not value


def _album_needs_star_reconcile(tracks: list[dict[str, Any]] | None) -> bool:
    """True when an album's stars were posted PROVISIONALLY and never
    reconciled against the artist's complete catalogue.

    The two-phase rating posts each album's stars the moment it finishes
    (``_post_album_stars(..., reconciled=False)``), so an interrupted artist
    leaves every completed album RATED — which means the older
    ``_album_scored_but_never_rated`` heal (scored but NO stars) no longer fires
    for it. Without this check those albums would be SKIPPED on the next scan
    and keep provisional ratings — computed against a partial artist context —
    forever. Forcing them through re-runs the album (cached scores, no network)
    so the artist boundary reconciles it.

    Safe by construction, mirroring ``_album_scored_but_never_rated``:
      * an album with NO stars is that heal's job, not this one;
      * the flag defaults TRUE, so a row whose column predates this change (or
        was never provisionally rated) is never forced through;
      * a ``None``/missing value counts as reconciled (see the helper above),
        so a SELECT that omits the column cannot trigger an endless re-run.
    """
    if not tracks:
        return False
    if not any(int(t.get("stars") or 0) > 0 for t in tracks):
        return False
    return any(_stars_reconciled_is_false(t.get("stars_reconciled")) for t in tracks)


def _mark_tracks_stars_provisional(tracks: list[dict[str, Any]] | None) -> None:
    """Mark an album's rows as awaiting V2 reconcile without rating it yet."""
    ids = sorted({
        str(t.get("track_id") or t.get("id") or "").strip()
        for t in (tracks or [])
        if str(t.get("track_id") or t.get("id") or "").strip()
    })
    if not ids:
        return
    try:
        from sqlalchemy import bindparam

        with db_session() as session:
            session.execute(
                text(
                    "UPDATE tracks SET stars_reconciled = FALSE "
                    "WHERE CAST(id AS TEXT) IN :ids"
                ).bindparams(bindparam("ids", expanding=True)),
                {"ids": ids},
            )
    except Exception as exc:
        logger.debug("Mark provisional stars failed", count=len(ids), error=str(exc))


def _pass_runs_singles(options: dict[str, Any]) -> bool:
    """True when this pass runs the singles block at all.

    Mirrors ``track_stage``'s own gate on that section
    (``if not metadata_only and not popularity_only and not _sd_fresh:``), so
    "a pass that CAN fill a singles gap" has one definition. A metadata-only
    or popularity-only pass runs no singles detection, so backfilling one is
    not something it could do.
    """
    return (
        not options.get("metadata_only")
        and not options.get("popularity_only")
        and not options.get("skip_singles_detection")
    )


def _singles_gap_fill(
    *,
    tracks: list[dict[str, Any]] | None,
    runs_singles: bool,
    enabled: bool,
) -> list[dict[str, Any]]:
    """Tracks that keep an ALREADY-SCANNED album from being skipped.

    Returns the tracks with no singles verdict when the opt-in gap fill
    applies, otherwise an empty list. The caller un-skips the album when this
    is non-empty, and only those tracks do any work: every other track answers
    ``singles_detection_is_fresh`` and returns "(cached)" immediately.
    """
    if not runs_singles or not enabled:
        return []
    return _tracks_without_singles_verdict(tracks)


def _sanitize_release_name(album_name: str) -> str:
    if not album_name:
        return ""
    cleaned = re.sub(
        r'\s*[\(\[].*?(edition|deluxe|remaster|version|bonus|expanded|explicit|clean).*?[\)\]]',
        '',
        album_name,
        flags=re.IGNORECASE
    ).strip()
    return cleaned if cleaned else album_name


def _is_comp_artist(artist_name: str) -> bool:
    if not artist_name:
        return False
    return artist_name.strip().lower() in (
        "various artists", "various artists -", "various",
        "compilation", "soundtrack"
    )


def _duration_seconds(value: Any) -> float | None:
    try:
        v = float(value or 0)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _refresh_album_live_context(album, album_context, track_contexts, album_type_field) -> None:
    if not album_type_field:
        return
    _album_type = str(album_type_field)
    album_context["musicbrainz_album_type"] = _album_type
    _primary = normalize_primary_release_type(_album_type)
    if _primary:
        album_context["primary_release_type"] = _primary
    album_context["live_album_type"] = detect_live_album_type(album, _album_type)
    album_context["is_live_album"] = bool(album_context["live_album_type"])
    _comp_category = classify_compilation_category(
        artist=str(album_context.get("artist") or ""),
        album=str(album or ""),
        tracks=[(_tc.get("track") or {}) for _tc in (track_contexts or [])],
        album_artist=album_context.get("album_artist"),
        type_text=_album_type,
    )
    album_context["is_compilation"] = _comp_category != ""
    album_context["is_va_compilation"] = _comp_category == "va"
    album_context["is_single_artist_compilation"] = _comp_category == "single_artist"
    for _tc in track_contexts or []:
        _track = _tc.get("track") or {}
        _tc["album_context_live"] = 1 if album_context["is_live_album"] else 0
        _tc["exclude_from_stats"] = should_exclude_track_from_stats(
            title=_tc.get("title") or "",
            album=album,
            is_live=int(_track.get("is_live") or 0),
            album_context_live=_tc["album_context_live"],
            album_type=_album_type,
            duration=_duration_seconds(_track.get("duration")),
        )


def _rename_title(*, track_id: str, old_title: str, new_title: str) -> None:
    """Write a CONFIDENT MusicBrainz rename to the track row.

    Deliberately narrow: only ``title``, only by id. The album stage owns
    ``is_live`` / ``is_acoustic`` / ``musicbrainz_genres`` and clears them as
    part of its own rename, so touching them here would fight it.

    The file tag is NOT written here — the album's tag-sync pass runs later in
    the same scan and picks the track up through ``tag_changed``, which is the
    one place file writes are scoped and counted.
    """
    from db.engine import db_session
    from sqlalchemy import text

    if not track_id or not new_title or new_title == old_title:
        return
    with db_session() as session:
        session.execute(
            text("UPDATE tracks SET title = :title WHERE CAST(id AS TEXT) = :id"),
            {"title": new_title, "id": track_id},
        )


def _collapse_album_mb_batch(mb_batch: dict[str, dict[str, Any]], track_contexts: list[dict[str, Any]], current_album: str) -> None:
    folder_counts: dict[str, int] = {}
    for _tc in track_contexts or []:
        _fp = str((_tc.get("track") or {}).get("file_path") or "")
        if not _fp:
            continue
        _parts = _fp.replace("\\", "/").rstrip("/").split("/")
        if len(_parts) >= 2 and _parts[-2]:
            _folder = _parts[-2].strip()
            folder_counts[_folder] = folder_counts.get(_folder, 0) + 1

    anchor = (max(folder_counts.items(), key=lambda kv: (kv[1], len(kv[0])))[0] if folder_counts else str(current_album or "").strip())
    album_counts: Counter = Counter()
    distinct_albums: list[str] = []

    for _meta in (mb_batch or {}).values():
        _album = str((_meta or {}).get("album") or "").strip()
        if not _album:
            continue
        album_counts[_album] += 1
        if _album not in distinct_albums:
            distinct_albums.append(_album)

    canonical = None
    if anchor and distinct_albums:
        def _score(name: str) -> float:
            return SequenceMatcher(None, anchor.lower(), name.lower()).ratio()

        best_score = 0.0
        for _name in distinct_albums:
            _sim = _score(_name)
            _tie = album_counts[_name]
            if _sim > best_score or (_sim == best_score and _tie > album_counts.get(canonical, 0)):
                best_score = _sim
                canonical = _name

        if best_score < 0.85:
            canonical = None

    if not canonical and distinct_albums:
        canonical = max(distinct_albums, key=lambda n: (album_counts[n], len(n)))

    if not canonical:
        return

    for _meta in (mb_batch or {}).values():
        if _meta and str(_meta.get("album") or "").strip():
            _meta["album"] = canonical


def _cached_identity_corroborates(
    local_title: str,
    entry: dict[str, Any] | None,
) -> bool:
    """Whether a cached ``album_tracklist`` identity can be trusted WITHOUT
    re-running the per-album ListenBrainz tracklist pass.

    The cached row is trusted only when it carries the RELEASE title the
    identity was resolved from (``release_track_title``, added in migration
    020) AND that title still corroborates the LOCAL title. Rows written
    before the column existed, and rows cached from a DIFFERENT edition of the
    album (the positional poison), have no corroboration → the caller re-runs
    the (cheap) pass, which either re-persists a valid identity or drops the
    stale one in the per-row merge below.
    """
    rel_title = str((entry or {}).get("release_track_title") or "").strip()
    if not rel_title:
        return False
    return bool(_position_title_corroborates(local_title, rel_title))


def _build_album_recording_batch(
    *,
    album: str,
    track_dicts: list[dict[str, Any]],
    prefetched_popularity: dict[str, dict[str, Any]] | None = None,
    snapshot: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-track MusicBrainz identity and metadata, keyed as ``track_stage`` reads it.

    ⭐ THE ALBUM RELEASE IS THE AUTHORITY; A STORED ROW IS THE FLOOR.

    Identity priority:
      1. the album release snapshot (position first, then a unique release title),
      2. the album-tracklist map (the same release, matched by the LB pass),
      3. the row's own stored recording id.
    A row that none of those identify gets NO entry, which is exactly the case
    where ``track_stage`` should run its per-track recording search (album not in
    MusicBrainz, ambiguous edition, duplicate titles without a position, bonus
    tracks).

    Metadata (writer/composer/lyricist, genres, ISRC, work, release id) comes from
    the ONE release fetch in the snapshot. The bulk recording search is only used
    for legacy callers (no snapshot) or an album that is not in MusicBrainz but
    whose rows were identified elsewhere (ListenBrainz release metadata).
    """
    identities: list[dict[str, Any]] = []
    seen_mbids: list[str] = []

    _title_counts: Counter = Counter()
    for _t in track_dicts or []:
        _title_key = normalize_for_aggregation(str(_t.get("title") or ""))
        if _title_key:
            _title_counts[_title_key] += 1

    def _first_value(track: dict[str, Any], *keys: str) -> str:
        for key in keys:
            value = str(track.get(key) or "").strip()
            if value:
                return value
        return ""

    for _t in track_dicts or []:
        title = str(_t.get("title") or "").strip()
        artist = str(_t.get("artist") or "").strip()
        if not title or not artist:
            continue

        _title_key = normalize_for_aggregation(title)
        _disc = _t.get("disc_number")
        _track_number = _t.get("track_number")

        # The position-qualified alias first: it names THIS row's track on the
        # release. A title-keyed alias has no layout guarantee.
        _tracklist_entry: dict[str, Any] = {}
        _from_tracklist = False
        _by_position = False
        _position_entry = (prefetched_popularity or {}).get(
            track_identity_key(_title_key, _disc, _track_number)
        ) or {}
        if _position_entry.get("recording_mbid"):
            _tracklist_entry = _position_entry
            _from_tracklist = True
            _by_position = True
        else:
            _title_entry = (prefetched_popularity or {}).get(_title_key) or {}
            if _title_entry.get("recording_mbid"):
                _tracklist_entry = _title_entry
                _from_tracklist = True

        _match = snapshot.match_local(_t) if snapshot is not None else None
        _snapshot_identity = _match.identity if _match else None
        _stored_mbid = _first_value(
            _t, "recording_mbid", "mbid", "musicbrainz_trackid"
        )

        # ⭐ The release OUTRANKS a cached identity: a stale identity in
        # track_popularity_cache must be corrected by the album that owns it.
        if _snapshot_identity is not None and _snapshot_identity.recording_mbid:
            recording_mbid = _snapshot_identity.recording_mbid
            if getattr(snapshot, "source", "") == "musicbrainz":
                _by_position = bool(_match.by_position)
                _length_verified = bool(_match.length_verified)
                _identity_source = "release"
            else:
                # A DB-only snapshot carries the row's own identity. It is never
                # evidence that the release title may be applied.
                _by_position = False
                _length_verified = False
                _identity_source = "stored"
        elif _from_tracklist:
            recording_mbid = str(_tracklist_entry.get("recording_mbid") or "").strip()
            _length_verified = bool(_tracklist_entry.get("length_verified"))
            _identity_source = "tracklist"
        elif _stored_mbid:
            recording_mbid = _stored_mbid
            _by_position = False
            _length_verified = False
            _identity_source = "stored"
        else:
            continue

        if not recording_mbid:
            continue

        if (
            _snapshot_identity is None
            and not _by_position
            and _title_counts.get(_title_key, 0) > 1
        ):
            # Same-titled siblings with no usable position to tell them apart:
            # a title-keyed identity would pin one to the other's recording.
            logger.debug(
                "Album recording identity skipped",
                reason="duplicate local title without a usable position",
                title=title,
                album=album,
            )
            continue

        release_track_mbid = ""
        release_title = ""
        if _snapshot_identity is not None:
            release_track_mbid = _snapshot_identity.release_track_mbid
            release_title = _snapshot_identity.release_title
        if not release_track_mbid:
            release_track_mbid = str(_tracklist_entry.get("release_track_mbid") or "").strip()
        if not release_track_mbid:
            release_track_mbid = _first_value(_t, "musicbrainz_releasetrackid")
        if not release_title:
            release_title = str(_tracklist_entry.get("release_track_title") or "").strip()

        identities.append({
            "recording_mbid": recording_mbid,
            "release_track_title": release_title,
            "release_track_mbid": release_track_mbid,
            "artist": artist,
            "title": title,
            "disc": _disc,
            "track_number": _track_number,
            "title_is_unique": _title_counts.get(_title_key, 0) == 1,
            # Title auto-application requires BOTH a track-number match AND a
            # verified length match. Everything short is a recommendation.
            "by_position": _by_position,
            "length_verified": _length_verified,
            "identity_source": _identity_source,
        })
        if recording_mbid not in seen_mbids:
            seen_mbids.append(recording_mbid)

    if not identities:
        return {}

    # Metadata the release snapshot already supplied. Identities whose snapshot
    # entry is only a bare identity still get ONE bulk lookup for the whole
    # album instead of triggering a per-track recording.get on a forced scan.
    metadata: dict[str, dict[str, Any]] = {}
    if snapshot is not None:
        metadata.update(getattr(snapshot, "recordings", {}) or {})
    _rich_keys = (
        "artist_mbid", "writer", "work_mbid", "is_cover",
        "is_cover_relation", "genres",
    )
    _bulk_ids = [
        mbid for mbid in seen_mbids
        if not any(
            (metadata.get(mbid) or {}).get(key)
            for key in _rich_keys
        )
    ]
    if _bulk_ids:
        try:
            from services.enrichment.musicbrainz_service import get_shared_mb_service
            metadata.update(
                get_shared_mb_service().lookup_recordings_by_mbid_bulk(
                    _bulk_ids,
                    album_name=album,
                ) or {}
            )
        except Exception as exc:
            logger.debug(
                "Bulk recording lookup for the album failed", album=album, error=str(exc)
            )

    batch: dict[str, dict[str, Any]] = {}
    for identity in identities:
        entry = dict(metadata.get(identity["recording_mbid"]) or {})
        if bool(entry.get("video")):
            # A music-video recording is never the audio track's identity.
            logger.debug(
                "Album recording identity skipped",
                reason="video recording",
                title=identity.get("title"),
                album=album,
                recording_mbid=identity.get("recording_mbid"),
            )
            continue
        entry["recording_mbid"] = identity["recording_mbid"]
        entry["identity_source"] = identity["identity_source"]
        if identity.get("release_track_mbid"):
            # MUSICBRAINZ_RELEASETRACKID is this recording's position ON THE
            # RELEASE — a different entity from the recording id.
            entry["release_track_mbid"] = identity["release_track_mbid"]
        if identity["release_track_title"]:
            # The RELEASE's own title for this position carries the version
            # marker when the local file lost it.
            entry["title"] = identity["release_track_title"]
            entry.setdefault("release_title", identity["release_track_title"])

        # Title auto-application requires BOTH a track-number match AND a
        # verified length match. Everything short of that is a recommendation.
        entry["_title_match_confirmed"] = bool(
            identity["by_position"] and identity["length_verified"]
        )

        batch[album_recording_batch_key(
            identity["artist"], identity["title"],
            identity["disc"], identity["track_number"],
        )] = entry
        if identity["title_is_unique"]:
            # Legacy title-only key, for a caller with no track number. Written
            # only when the title identifies exactly one row.
            batch[album_recording_batch_key(identity["artist"], identity["title"])] = entry
    return batch


def _select_album_release_mbid(
    track_contexts: list[dict[str, Any]] | None,
    artist: str,
    album: str,
    *,
    expected_track_count: int | None = None,
) -> str:
    """Concrete release ID for a scanned album.

    The release ID must win over the release-group ID: album-level proposals
    fetch ``/release/{id}``, so a group ID silently returns no metadata and
    leaves the release fields waiting for a manual lookup. A group-only album is
    resolved to a concrete release for the same reason.
    """
    release_mbid = ""
    group_mbid = ""
    for ctx in track_contexts or []:
        row = ctx.get("track") if isinstance(ctx, dict) else None
        if not isinstance(row, dict):
            continue
        if not release_mbid:
            for col in ("musicbrainz_album_mbid", "musicbrainz_albumid"):
                candidate = str(row.get(col) or "").strip()
                if candidate:
                    release_mbid = candidate
                    break
        if not group_mbid:
            group_mbid = str(row.get("musicbrainz_releasegroupid") or "").strip()
        if release_mbid and group_mbid:
            break
    if not release_mbid:
        try:
            from services.popularity.stages.album_stage import (
                _resolve_album_release_mbid,
            )

            release_mbid = _resolve_album_release_mbid(artist, album)
        except Exception:
            release_mbid = ""
    if group_mbid and (
        not release_mbid or release_mbid.casefold() == group_mbid.casefold()
    ):
        try:
            from services.enrichment.musicbrainz_service import resolve_release_id

            resolved = str(
                resolve_release_id(
                    group_mbid,
                    expected_track_count=expected_track_count or None,
                )
                or ""
            ).strip()
            if resolved:
                release_mbid = resolved
        except Exception as exc:
            logger.debug(
                "Could not resolve album release id from release group",
                artist=artist, album=album,
                release_group_mbid=group_mbid, error=str(exc),
            )
    return release_mbid


def _year_of_value(value: Any) -> int | None:
    """Leading 4-digit year of a tag value ("2018", "2018-04-20", 2018) or None."""
    text_value = str(value or "").strip()
    if len(text_value) >= 4 and text_value[:4].isdigit():
        return int(text_value[:4])
    return None


def _resolve_album_authoritative_year(
    tracks: list[dict[str, Any]] | None,
    mb_batch: dict[str, dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """Resolve ONE release-year pair for an entire album.

    Returns ``(original_year, edition_year)``.

    WHY THIS EXISTS: ``tracks.year`` and ``tracks.release_year`` are written
    PER TRACK by the enrichment stage, and MusicBrainz resolves each recording
    to whichever release lists it first.  A multi-edition album therefore ends
    up with a different ``release_year`` on different tracks of the SAME
    folder.  That splits the album in the UI, which groups on (name, year):

    - ``routes/ui_routes.py`` builds ``album_key = f"{album}::{year}"`` and
      ``_leading_year()`` falls back to ``release_year`` when ``year`` is
      empty, so one folder renders as two "albums".
    - the dashboard's recent-albums query groups on
      ``COALESCE(year, release_year)`` for the same reason.

    Resolving the pair ONCE per album and forcing every track onto it is what
    keeps a folder as one album.

    ``original_year`` is the EARLIEST year seen: ``year`` stores the album's
    ORIGINAL release (what the release-group represents), so a reissue must
    group with the original pressing.

    ``edition_year`` is the MOST COMMON ``release_year`` seen — the edition is
    a property of the release, not of the individual recording, so the
    majority verdict is the release's.  Ties break to the EARLIEST year so the
    result is deterministic and errs toward the original pressing.

    STORED track values are preferred and the MusicBrainz batch is only
    consulted when the tracks carry NO year at all.  A year already in the
    database may be a deliberate edit, and sourcing from it first keeps this
    helper's ``year`` verdict identical to the track-local ``min()`` it
    replaces instead of silently re-dating every album from MusicBrainz.

    ``(None, None)`` when nothing is known, so the caller leaves the columns
    alone rather than inventing a year.
    """
    _original_years: list[int] = []
    _edition_years: list[int] = []

    for _track in tracks or []:
        _year = _year_of_value(_track.get("year"))
        if _year is not None:
            _original_years.append(_year)
        _edition = _year_of_value(_track.get("release_year"))
        if _edition is not None:
            _edition_years.append(_edition)

    if not _original_years or not _edition_years:
        for _meta in (mb_batch or {}).values():
            if not isinstance(_meta, dict):
                continue
            # ``_recording_to_metadata`` names these explicitly; a raw release
            # search result carries only ``date``.  Accept all three shapes.
            if not _original_years:
                _year = _year_of_value(
                    _meta.get("original_release_year") or _meta.get("year") or _meta.get("date")
                )
                if _year is not None:
                    _original_years.append(_year)
            if not _edition_years:
                _edition = _year_of_value(
                    _meta.get("version_release_year") or _meta.get("release_year") or _meta.get("date")
                )
                if _edition is not None:
                    _edition_years.append(_edition)
            if _original_years and _edition_years:
                break

    _original = min(_original_years) if _original_years else None

    _edition: int | None = None
    if _edition_years:
        _counts = Counter(_edition_years)
        _best_count = max(_counts.values())
        _edition = min(year for year, count in _counts.items() if count == _best_count)

    return _original, _edition


def _resolve_scan_type(options: dict[str, Any]) -> str:
    if options.get("genres_only"):
        return "genres"
    if options.get("metadata_only"):
        return "metadata"
    if options.get("singles_only") or options.get("singles_with_missing_popularity"):
        return "singles"
    if options.get("popularity_only"):
        return "popularity"
    return "combined"


def scan_window_days(options: dict[str, Any], *, album_is_old: bool) -> int:
    """The configured skip window (days) for this pass's scan mode.

    One definition, two callers: the album loop's skip gate and the load-time
    scan plan. They must agree — an album the plan drops as "inside its window"
    must be one the loop would have skipped, and vice versa.
    """
    try:
        from helpers.config_helpers import get_feature

        if options.get("genres_only"):
            return int(get_feature("genre_skip_days", 7) or 0)
        if options.get("metadata_only"):
            key = "metadata_old_album_skip_days" if album_is_old else "metadata_skip_days"
            return int(get_feature(key, 30 if album_is_old else 7) or 0)
        if options.get("popularity_only"):
            key = "popularity_old_album_skip_days" if album_is_old else "popularity_skip_days"
            return int(get_feature(key, 30 if album_is_old else 7) or 0)
        if options.get("singles_only") or options.get("singles_with_missing_popularity"):
            key = "singles_old_album_skip_days" if album_is_old else "singles_skip_days"
            return int(get_feature(key, 30 if album_is_old else 7) or 0)
        key = "album_old_album_skip_days" if album_is_old else "album_skip_days"
        return int(get_feature(key, 30 if album_is_old else 7) or 0)
    except Exception:
        return 7


def _provider_refresh_due(
    tracks: list[dict[str, Any]], options: dict[str, Any] | None = None,
) -> bool:
    """True when a skipped metadata/genre album still has a provider check due.

    The Metadata Scan Window skips an album's metadata work, but the MusicBrainz
    genre, Discogs genre and cover checks are independent per-track gates. If
    any of those is due (including a track with no completed cover verdict),
    the runner runs a provider-refresh-only pass instead of skipping the album
    outright (and suppresses the normal metadata updates).
    """
    if not tracks:
        return False
    try:
        from helpers.config_helpers import get_config, get_feature
        from services.popularity.popularity_cache_policy import (
            cover_verdict_is_complete,
            discogs_genre_window_days,
            musicbrainz_genre_window_days,
            provider_lookup_is_fresh,
        )

        mb_days = musicbrainz_genre_window_days()
        disc_days = discogs_genre_window_days()
        cover_enabled = bool(get_feature("cover_detection_enabled", True))
        skip_covers = bool((options or {}).get("skip_cover_detection"))
        disc_cfg_root = get_config() or {}
        disc_cfg = (
            (disc_cfg_root.get("api_integrations", {}) or {}).get("discogs", {}) or {}
        )
        disc_token = str(disc_cfg.get("token") or "").strip()
        disc_valid = bool(
            disc_token
            and disc_token.lower() not in ("your_discogs_token", "placeholder")
        )
    except Exception:
        return False

    for track in tracks:
        if not isinstance(track, dict):
            continue
        title = str(track.get("title") or "").strip()
        artist = str(track.get("artist") or "").strip()
        recording_mbid = str(
            track.get("recording_mbid") or track.get("mbid") or ""
        ).strip()
        release_group_mbid = str(
            track.get("musicbrainz_releasegroupid") or ""
        ).strip()
        if (
            title
            and artist
            and (recording_mbid or release_group_mbid)
            and not provider_lookup_is_fresh(
                track.get("musicbrainz_last_updated"), mb_days
            )
        ):
            return True

        album_artist = str(track.get("album_artist") or artist).strip().casefold()
        if (
            disc_valid
            and title
            and artist
            and album_artist not in {"various artists", "variousartist", "va"}
            and not provider_lookup_is_fresh(
                track.get("discogs_last_updated"), disc_days
            )
        ):
            return True

        if cover_enabled and not skip_covers:
            if not cover_verdict_is_complete(track):
                return True
    return False


def _singles_popularity_due(
    *,
    artist: str,
    album: str,
    album_is_old: bool,
    finalise: bool,
) -> bool:
    """Decide whether a singles/finalise pass should refresh scores too.

    ``finalise=True`` answers **without touching ``scan_history`` at all**.
    A finalise pass must never touch a score that exists, so the answer would
    be discarded two lines later — but computing it cost two
    ``was_album_scanned`` lookups, each of which used to read every row of its
    ``scan_type``.  Reported as *"~4 minutes to progress one album that had all
    recent scan data"*: two unanswerable questions sat between the album's
    header line and its first track.

    The window and the two-type check (``popularity``, then ``combined``) are
    unchanged — only the order of the questions moved.
    """
    if finalise:
        return False

    try:
        _pop_window = int(get_feature("popularity_skip_days", 7) or 0)
        if album_is_old:
            _pop_window = int(get_feature("popularity_old_album_skip_days", 30) or 0)
    except Exception:
        _pop_window = 7

    if _pop_window <= 0:
        # Config says "always rescan popularity" — nothing to look up.
        return True

    scored_recently = was_album_scanned(artist, album, "popularity", _pop_window) or was_album_scanned(
        artist, album, "combined", _pop_window
    )
    return not scored_recently


def _complete_lb_tag_batch_results(
    recording_mbids: list[str],
    results: dict[str, list[dict[str, Any]]] | None,
) -> dict[str, list[dict[str, Any]]]:
    """Mark every requested MBID as answered for this pass.

    When the album-level ListenBrainz batch fails (or omits an MBID with no
    tags), leaving that key absent makes ``track_stage`` treat it as never
    fetched and issue a separate one-MBID request for every track. A down
    ListenBrainz host then gets one request per track, reopening the host
    cooldown after each window. An empty list means "attempted, no tags" and
    suppresses that redundant per-track fan-out.
    """
    complete: dict[str, list[dict[str, Any]]] = {}
    for key, value in (results or {}).items():
        key = str(key or "").strip()
        if key:
            complete[key] = value if isinstance(value, list) else []
    for mbid in recording_mbids or []:
        key = str(mbid or "").strip()
        if key:
            complete.setdefault(key, [])
    return complete


def _album_release_is_old(tracks: list[dict[str, Any]] | None, now=None) -> bool:
    try:
        age_months = int(get_feature("old_album_age_months", 48) or 48)
    except Exception:
        age_months = 48

    if age_months <= 0:
        return False

    try:
        years: list[int] = []
        for _t in tracks or []:
            _y = _t.get("year") or _t.get("release_year")
            if _y:
                try:
                    years.append(int(str(_y)[:4]))
                except (TypeError, ValueError):
                    continue
        if not years:
            return False

        _min_year = min(years)
        _now = now or datetime.now()
        _age_months = (_now.year - _min_year) * 12 + _now.month
        return _age_months >= age_months
    except Exception:
        return False


def _load_mb_single_titles(artist: str) -> set[str]:
    if not artist:
        return set()
    try:
        titles: set[str] = set()
        with db_session() as session:
            result = session.execute(
                text(
                    "SELECT title FROM missing_releases "
                    "WHERE LOWER(artist) = LOWER(:artist) AND LOWER(COALESCE(category, '')) = 'single'"
                ),
                {"artist": artist},
            )
            titles.update(str(row[0]).strip().lower() for row in result.fetchall() or [] if row[0])

        try:
            titles |= get_artist_single_titles(artist, source="musicbrainz")
        except Exception:
            pass
        return titles
    except Exception as exc:
        logger.debug("Could not pre-load MB singles", artist=artist, error=str(exc))
        return set()


def _load_discogs_single_titles(artist: str) -> set[str]:
    if not artist:
        return set()
    try:
        return get_artist_single_titles(artist, source="discogs") or set()
    except Exception as exc:
        logger.debug("Could not pre-load Discogs singles", artist=artist, error=str(exc))
        return set()


def _load_discogs_promo_titles(artist: str) -> set[str]:
    if not artist:
        return set()
    try:
        return get_artist_promo_titles(artist, source="discogs") or set()
    except Exception as exc:
        logger.debug("Could not pre-load Discogs promos", artist=artist, error=str(exc))
        return set()


def _load_mb_promo_titles(artist: str) -> set[str]:
    if not artist:
        return set()
    try:
        return get_artist_promo_titles(artist, source="musicbrainz") or set()
    except Exception as exc:
        logger.debug("Could not pre-load MusicBrainz promos", artist=artist, error=str(exc))
        return set()


def _close_artist_essential_section(artist_name: str | None, options: dict[str, Any], done: set[str], featured_rows: list | None) -> tuple[set[str], list | None]:
    if not artist_name or options.get("metadata_only"):
        return done, featured_rows

    artist_name = _essential_strip_guest_credit(artist_name) or artist_name
    key = str(artist_name).strip().casefold()

    if not key or key in done or not _essential_playlists_enabled(options):
        return done, featured_rows

    try:
        if featured_rows is None:
            featured_rows = _fetch_essential_featured_rows()
        _essential_started = time.monotonic()
        _sync_essential_playlist(artist_name, featured_rows=featured_rows)
        done.add(key)
        log_scan_detail(
            f"[FINALISE_TIMING] artist='{artist_name}' "
            f"essential_playlist={time.monotonic() - _essential_started:.2f}s"
        )
    except Exception as exc:
        logger.debug("Essential collection failed", artist=artist_name, error=str(exc))

    return done, featured_rows


_COVER_WORDING_RE = re.compile(r"\s*\([^)]+\s+cover\)\s*$", re.IGNORECASE)


def _restore_cover_wording_titles(
    tracks: list[dict[str, Any]],
    snapshots: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Hand the deep cover pass each title AS STORED, where only cover wording differs.

    ``prepare_tracks_for_album`` strips "(X Cover)" from the loaded titles IN
    PLACE, and the deep pass receives those same rows. That hid the wording
    from the title-hint step, and made every confirmed cover look as if it had
    lost its suffix. Each row whose stored title differs from the loaded one
    ONLY by that wording is given the stored title back (on a copy) and marked
    ``_cover_recheck`` so the 90-day "recently checked" window does not skip
    the evidence that exists only on this pass.

    A title that differs for any OTHER reason (a MusicBrainz title the track
    stage promoted, an annotation repair) is left as loaded — restoring it
    would hand the deep pass a stale title to write back.

    Pure: no database access, so it can be tested on its own.
    """
    if not snapshots:
        return tracks
    out: list[dict[str, Any]] = []
    for row in tracks or []:
        snap = snapshots.get(str(row.get("id") or "")) or {}
        stored = str(snap.get("title") or "").strip()
        loaded = str(row.get("title") or "").strip()
        if (
            stored
            and stored != loaded
            and _COVER_WORDING_RE.search(stored)
            and _COVER_WORDING_RE.sub("", stored).strip().casefold() == loaded.casefold()
        ):
            row = dict(row)
            row["title"] = stored
            row["_cover_recheck"] = True
        out.append(row)
    return out


def _run_album_cover_detection(artist: str, album: str, tracks: list[dict[str, Any]], options: dict[str, Any]) -> set[str]:
    """Run the deep cover pass for one album.

    Returns the ids of the tracks whose cover TITLE was written this pass (new
    covers and repaired suffixes), so the album tag sync rewrites exactly those
    files' TITLE tags instead of leaving them fill-if-missing.
    """
    if not artist or not tracks:
        return set()
    if options.get("singles_only") or options.get("singles_with_missing_popularity") or options.get("popularity_only"):
        return set()
    if options.get("skip_cover_detection"):
        return set()

    try:
        _covers_enabled = bool(get_feature("cover_detection_enabled", True))
    except Exception:
        _covers_enabled = True

    if not _covers_enabled:
        return set()

    tracks = _restore_cover_wording_titles(tracks, options.get("_db_snapshots"))

    # ------------------------------------------------------------------
    # Overlay the artist the track stage RESOLVED onto the rows this pass
    # receives.
    #
    # ``tracks`` here is ``album_row["tracks"]`` — the raw DB rows read at load
    # time. The track stage resolves each track's real performer (the whole
    # point of the compilation work: "Various Artists" -> P.O.D./Incubus/…)
    # but applies it to a COPY (``_build_effective_track(track, payload)``), so
    # the raw dict still says "Various Artists". Every cover heuristic below
    # compares the ORIGINAL artist it finds against the track's artist, and with
    # the placeholder still in place that comparison says "different artist" for
    # a track's OWN recording — which is how the false "(X Cover)" titles came
    # back on the popularity scan immediately after a metadata scan had cleaned
    # them.
    #
    # ``options["resolved_track_artists"]`` is keyed by track id and holds the
    # post-resolution artist; absent an entry the raw value is left alone.
    _resolved = options.get("resolved_track_artists") or {}
    if _resolved:
        _overlaid: list[dict[str, Any]] = []
        for _row in tracks:
            _tid = str(_row.get("id") or "")
            _resolved_artist = str(_resolved.get(_tid) or "").strip()
            if _resolved_artist and _resolved_artist != str(_row.get("artist") or "").strip():
                _row = dict(_row)
                _row["artist"] = _resolved_artist
                # The album artist stays as it is — it is the compilation's own
                # key and the cover code uses ``artist`` for the performer.
            _overlaid.append(_row)
        tracks = _overlaid

    # Overlay the recording/work MBIDs the track stage RESOLVED this pass, so
    # the deep cover pass does not re-search MusicBrainz for identity the
    # metadata scan already fetched. ``resolved_track_mbids`` is keyed by track
    # id -> {"recording_mbid": ..., "work_mbid": ...}.
    _resolved_mbids = options.get("resolved_track_mbids") or {}
    if _resolved_mbids:
        _overlaid_mbids: list[dict[str, Any]] = []
        for _row in tracks:
            _tid = str(_row.get("id") or "")
            _mb = _resolved_mbids.get(_tid)
            if _mb and (_mb.get("recording_mbid") or _mb.get("work_mbid")):
                _new = dict(_row)
                if _mb.get("recording_mbid") and not str(_new.get("recording_mbid") or "").strip():
                    _new["recording_mbid"] = _mb["recording_mbid"]
                if _mb.get("work_mbid"):
                    # Both spellings: ``work_mbid`` feeds the cover fallback
                    # fast path; ``musicbrainz_workid`` is the stored column.
                    _new["work_mbid"] = _mb["work_mbid"]
                    _new["musicbrainz_workid"] = _mb["work_mbid"]
                _overlaid_mbids.append(_new)
            else:
                _overlaid_mbids.append(_row)
        tracks = _overlaid_mbids

    try:
        _force_covers = _stage_is_forced(options, "force_cover_detection")
        # Don't re-run an album that already has a durable outage retry pending:
        # the low-concurrency retry worker owns it until the queue is clean.
        if not _force_covers:
            try:
                from services.enrichment.cover_retry_queue import has_pending_for_album

                if has_pending_for_album(artist, album):
                    options["_last_cover_pass_state"] = {
                        "incomplete": True,
                        "retry_pending": True,
                        "dropped_requests": 0,
                        "incomplete_reason": "cover_retry_pending",
                    }
                    log_unified(
                        f"[COVER_DETECT] {artist} - {album}: skipped — durable "
                        "cover retry is already pending"
                    )
                    return set()
            except Exception:
                pass
        # NOTE: no summary is logged here. ``detect_covers_for_album`` reports
        # its own START line, per-technique progress and a full breakdown
        # (checked / settled-in-window / already-confirmed), because it is the
        # only place that knows those counts — this caller sees just the album
        # and a track list. The single count this function used to log said only
        # "N cover(s) found", so an album where nothing needed to be checked and one
        # where every track was checked both produced one identical line.
        _cover_kwargs: dict[str, Any] = {
            "album": album,
            "artist": artist,
            "tracks": tracks,
            "conn": None,
            "force": _force_covers,
            "recording_details": options.get("album_recording_details") or None,
        }
        _on_activity = options.get("_scan_activity")
        if callable(_on_activity):
            try:
                if "on_activity" in inspect.signature(detect_covers_for_album).parameters:
                    _cover_kwargs["on_activity"] = _on_activity
            except (TypeError, ValueError):
                pass
        _results = detect_covers_for_album(**_cover_kwargs) or []
        if _results:
            # Cover verdicts may have changed; mark the covers curated family
            # dirty so a targeted scan's finalise refresh includes it.
            try:
                from services.popularity.scan_scope import mark_curated_dirty

                mark_curated_dirty("covers")
            except Exception:
                pass
        _pass_counts = dict(getattr(_results, "pass_counts", None) or {})
        try:
            from services.enrichment.cover_retry_queue import has_pending_for_album

            if has_pending_for_album(artist, album):
                _pass_counts["retry_pending"] = True
        except Exception:
            pass
        options["_last_cover_pass_state"] = _pass_counts
        return {
            str(r.get("track_id"))
            for r in _results
            if isinstance(r, dict) and r.get("track_id") and r.get("is_cover")
        }
    except Exception as exc:
        options["_last_cover_pass_state"] = {
            "incomplete": True,
            "incomplete_reason": str(exc),
        }
        logger.debug("Cover detection failed", artist=artist, album=album, error=str(exc))
        # ⚠️ Also surfaced on the scan log: the failure used to reach only
        # ``debug.log``, so a pass that silently did nothing looked exactly like
        # a pass that found no covers.
        log_unified(f"[COVER_DETECT] {artist} - {album}: failed ({exc})")
        return set()


def _prefer_specific_release_type(
    detected_album_type: Any,
    primary_release_type: Any,
) -> str:
    """Prefer an explicit primary release type over the generic ``"album"``.

    ``_detect_album_type`` returns the literal default ``"album"`` when it has
    no evidence. That default used to shadow the more specific
    ``album_context["primary_release_type"]`` (usually the file/API
    ``releasetype``) because the call site used
    ``detected or primary``. A release with a generic detected type but an
    explicit single/EP tag now keeps that tag.
    """
    detected = str(detected_album_type or "").strip()
    primary = str(primary_release_type or "").strip()
    if detected.casefold() == "album" and primary and primary.casefold() != "album":
        return primary
    return detected or primary


def _artist_top_marked_cutoffs(scan_scores: list[float], db_scores: list[float], top_percentile: float = 0.10, medium_percentile: float = 0.20, large_catalog_percentile: float | None = None, large_catalog_threshold: int = 30) -> tuple[float | None, float | None, int, int]:
    all_scores = [float(s) for s in scan_scores if float(s or 0) > 0]
    all_scores.extend(float(s) for s in db_scores if float(s or 0) > 0)

    if not all_scores:
        return None, None, 0, 0

    if large_catalog_percentile is not None and len(all_scores) > max(1, int(large_catalog_threshold)):
        top_percentile = large_catalog_percentile

    all_scores.sort(reverse=True)
    top_n = max(1, math.ceil(len(all_scores) * top_percentile))
    medium_n = max(1, math.ceil(len(all_scores) * medium_percentile))
    top_cutoff = all_scores[min(top_n - 1, len(all_scores) - 1)]
    medium_cutoff = all_scores[min(medium_n - 1, len(all_scores) - 1)]

    return top_cutoff, medium_cutoff, top_n, medium_n


def _apply_popularity_marking_bump(album_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for tr in album_results:
        if tr.get("_context_only"):
            continue
        if not bool(tr.get("popularity_marked")) or not bool(tr.get("is_single")):
            continue
        if str(tr.get("single_confidence") or "low") != "medium":
            continue
        if is_instrumental_track_title(str(tr.get("title") or "")):
            tr["popularity_marked"] = False
            continue

        # C7: popularity marking is corroboration, never a high-confidence
        # single authority. Keep the detector's medium verdict; only record
        # the corroborating source.
        try:
            sources = tr.get("single_sources") or []
            if isinstance(sources, str):
                sources = json.loads(sources) if sources.strip() else []
            if not isinstance(sources, list):
                sources = []
        except Exception:
            sources = []

        sources = [s for s in sources if isinstance(s, dict) and str(s.get("source") or "") != "popularity_marked"]
        sources.append({"source": "popularity_marked", "matched": True, "confidence": 0.5})
        tr["single_sources"] = sources
        log_scan_detail(f"[scan_runner] Popularity marking corroborated medium single '{tr.get('title')}' (artist top band)")

    return album_results


def _lock_identity(track: dict[str, Any]) -> str:
    """Row identity for the global 5★ catalogue lock. NEVER a bare title.

    ⚠️ A NORMALISED TITLE CANNOT IDENTIFY A ROW — the same lesson
    ``popularity_sources.track_identity_key`` and
    ``album_recording_batch_key`` already record for the per-album batch. The
    lock was still keyed by title, so a title in the locked set matched EVERY
    track sharing it, including a different recording on another disc.

    Reported on Candlemass — ``Dactylis Glomerata``: Disc 1's ``Dustflow``
    (raw 69.7, above the 60 floor) put ``"dustflow"`` in the set, so Disc 2's
    ``Dustflow`` (raw 40.2, BELOW the floor) was locked to 5★ as well and the
    log printed the same title twice with two different raw scores. Because a
    lock is an ARTIST-wide verdict on a track's OWN popularity, lending it to a
    second, weaker recording inverts the rating the whole pre-pass exists to
    protect.

    ``track_id`` is the canonical identity on an album-RESULT dict: the star
    pipeline and the Navidrome rating sync both read ``track.get("track_id")``.
    ``id`` is accepted as a fallback because the earlier track-stage inputs
    carry the DB column name instead.

    A track with NEITHER id cannot be told apart from a same-titled sibling, so
    it falls back to a namespaced title key. The ``title:`` prefix keeps that
    key from ever colliding with a real id, and it means an id-less library
    keeps exactly today's behaviour rather than silently locking nothing.
    """
    ident = str(track.get("track_id") or track.get("id") or "").strip()
    if ident:
        return ident
    return "title:" + str(track.get("title") or "").strip().lower()


def _lock_flag(value: Any) -> bool:
    """Interpret DB-ish booleans without treating the string ``"0"`` as true."""
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes", "on"}
    return bool(value)


def _compute_global_5star_locked_ids(artist: str, all_results: list[dict[str, Any]], options: dict[str, Any]) -> set[str]:
    """The artist's catalogue-top track IDENTITIES, for the 5★ lock.

    Was ``..._locked_titles`` and returned lowercased TITLES; that made the lock
    contagious across same-titled rows (see ``_lock_identity``). Renamed rather
    than quietly changed, because the old name promised the old behaviour and
    every caller had to be re-read anyway.
    """
    try:
        _sd = get_config().get("single_detection") or {}
        _top_pct = float(_sd.get("global_5star_catalog_top_pct", 0.20) or 0.20)
        _min_raw = float(_sd.get("global_5star_min_raw_score", 60.0) or 60.0)
    except Exception:
        _top_pct, _min_raw = 0.20, 60.0

    eligible: list[dict[str, Any]] = []
    for _tr in all_results:
        if bool(_tr.get("exclude_from_stats")) or bool(_tr.get("is_live")):
            continue
        # A compilation is rated against each track artist's catalogue, so a
        # lock computed from the album artist's catalogue ("Various Artists")
        # is meaningless. The finalise stage deliberately refuses to honour a
        # 5★ lock on a compilation; selecting one here only produced the
        # contradictory "GLOBAL 5★ LOCKED" followed by a 3★ result.
        if _lock_flag(_tr.get("is_compilation")):
            continue
        _raw = float(_tr.get("_raw_combined") or 0)
        if _raw <= 0:
            continue
        _conf = str(_tr.get("single_confidence") or "low").lower()
        _src_raw = _tr.get("single_sources") or []
        _has_src = False
        try:
            _parsed = json.loads(_src_raw) if isinstance(_src_raw, str) else _src_raw
            _has_src = any(isinstance(s, dict) and bool(s.get("matched")) for s in (_parsed or []))
        except Exception:
            _has_src = False

        _candidate = _conf in ("high", "medium") or _has_src or bool(_tr.get("popularity_marked"))
        if not _candidate:
            continue
        eligible.append((_raw, _tr))

    if not eligible:
        return set()

    eligible.sort(key=lambda pair: pair[0], reverse=True)
    n = max(1, math.ceil(len(all_results) * _top_pct))

    return {_lock_identity(_tr) for _raw, _tr in eligible[:n] if _raw >= _min_raw}


def _mark_track_artist_top_band(album_results: list[dict[str, Any]]) -> None:
    try:
        _sd = get_config().get("single_detection") or {}
        _large_catalog_pct = float(_sd.get("artist_top_percentile_large", 0.25) or 0.25)
        _large_catalog_threshold = int(_sd.get("artist_catalog_large_threshold", 30) or 30)
    except Exception:
        _large_catalog_pct, _large_catalog_threshold = 0.25, 30

    by_primary: dict[str, list[float]] = {}
    for _tr in album_results:
        _score = float(_tr.get("popularity_score") or 0)
        if _score <= 0:
            continue
        _primary = strip_featured_artist(str(_tr.get("artist") or ""))
        by_primary.setdefault(_primary, []).append(_score)

    catalogue_cache: dict[str, list[float]] = {}
    for _tr in album_results:
        if _tr.get("_context_only"):
            # Stored sibling: its score still contributes to ``by_primary``
            # above, but its stored marking must not be rewritten.
            continue
        if bool(_tr.get("exclude_from_stats")) or is_instrumental_track_title(str(_tr.get("title") or "")):
            _tr["popularity_marked"] = False
            continue

        _score = float(_tr.get("popularity_score") or 0)
        _primary = strip_featured_artist(str(_tr.get("artist") or ""))
        if not _primary:
            _tr["popularity_marked"] = False
            continue

        if _primary not in catalogue_cache:
            catalogue_cache[_primary] = _load_track_artist_scores(_primary)

        catalogue = catalogue_cache[_primary]
        mates = list(by_primary.get(_primary) or [])
        _own_idx = next((i for i, s in enumerate(mates) if s == _score), None)
        if _own_idx is not None:
            mates.pop(_own_idx)

        _top_cutoff, _medium_cutoff, _, _ = _artist_top_marked_cutoffs(
            mates, catalogue,
            large_catalog_percentile=_large_catalog_pct,
            large_catalog_threshold=_large_catalog_threshold,
        )

        if _top_cutoff is None:
            _tr["popularity_marked"] = False
            continue

        _top_marked = _score > 0 and _score >= _top_cutoff
        _medium_marked = (_score > 0 and _score >= _medium_cutoff and bool(_tr.get("is_single")) and str(_tr.get("single_confidence") or "low") == "medium")
        _tr["popularity_marked"] = bool(_top_marked or _medium_marked)


def _load_track_artist_scores(
    track_artist: str,
    *,
    exclude_album: str | None = None,
) -> list[float]:
    """The artist's stored catalogue scores, re-anchored to the album scale.

    ``exclude_album`` drops the album being rated from its own reference. The
    same reasoning as ``compute_track_artist_scores`` (finalise stage): a
    best-of must not help set the distribution it is judged against, or its
    own hits raise the artist's mean and flatten the album downwards. Applied
    here as well so the remap and the rating share ONE reference — they are two
    halves of the same decision.
    """
    if not track_artist:
        return []
    primary = strip_featured_artist(track_artist)
    if not primary:
        return []

    exclude_key = str(exclude_album or "").strip().casefold()

    db_rows: list[tuple[str, str]] = []
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT title, album, final_score FROM tracks "
                    "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                    "AND final_score > 0"
                ),
                {"artist": primary},
            ).fetchall()
            db_rows = [
                (str(r[1] or ""), float(r[2] or 0))
                for r in rows or []
                if r[2]
                and not is_bonus_track_title(str(r[0] or ""))
                and not (
                    exclude_key
                    and str(r[1] or "").strip().casefold() == exclude_key
                )
            ]
    except Exception as exc:
        logger.debug("Track artist score load failed", track_artist=track_artist, error=str(exc))
        return []

    if not db_rows:
        return []

    try:
        return list(reanchor_scores_to_album_relative(db_rows))
    except Exception as exc:
        logger.debug("Track artist score re-anchor failed", track_artist=track_artist, error=str(exc))
        return [float(s) for _alb, s in db_rows]


def _stored_context_result(track: dict[str, Any]) -> dict[str, Any] | None:
    """A stored album row reshaped as a rating result, for CONTEXT ONLY.

    A track-scoped scan processes one track. Its siblings must still shape the
    album/artist z-scores and the live/compilation verdict, so they are fed to
    the rating pass as stored values and marked ``_context_only``. Every write
    path skips that marker: the siblings' scores, stars, tags and Navidrome
    ratings stay exactly as they are.

    Returns ``None`` for a row the library has not assessed yet (no stored
    score and no stars) — an unscanned sibling must not invent a distribution
    point.
    """
    track_id = str(track.get("id") or "").strip()
    if not track_id:
        return None

    final = track.get("final_score")
    raw = track.get("raw_score")
    stars = int(track.get("stars") or track.get("star_rating") or 0)
    assessed = (
        final is not None
        or (raw is not None and float(raw or 0) > 0)
        or stars > 0
    )
    if not assessed:
        return None

    score = float(final if final is not None else (track.get("popularity") or 0) or 0)
    row = dict(track)
    row.update({
        "track_id": track_id,
        "popularity_score": score,
        "final_score": score,
        # The pre-remap blend is what the album-relative remap references.
        "_raw_combined": float(raw or score or 0),
        "stars": stars,
        "is_single": bool(track.get("is_single")),
        "single_confidence": track.get("single_confidence") or "low",
        "single_sources": track.get("single_sources") or "",
        "exclude_from_stats": bool(track.get("exclude_from_stats")),
        "_context_only": True,
    })
    return row


def _album_reference_scores(album_results: list[dict[str, Any]], score_key: str = "popularity_score") -> list[float]:
    full = [float(r.get(score_key) or 0) for r in album_results if float(r.get(score_key) or 0) > 0]
    if len(full) < 3:
        return full

    eligible = [
        float(r.get(score_key) or 0)
        for r in album_results
        if float(r.get(score_key) or 0) > 0 and not bool(r.get("exclude_from_stats"))
    ]

    if len(eligible) >= 3:
        return eligible
    return full


def _apply_album_relative_normalization(
    album_results: list[dict[str, Any]],
    is_compilation: bool = False,
    *,
    artist_scores_cache: dict[tuple[str, str], list[float]] | None = None,
) -> int:
    if is_compilation:
        return _apply_track_artist_relative_normalization(
            album_results,
            artist_scores_cache=artist_scores_cache,
        )

    # A SINGLE release has no album distribution to normalise against. Its
    # stars are referenced against the ARTIST catalogue in `_assign_stars`, so
    # remapping the score onto its own 1-3 tracks would reintroduce the very
    # self-reference the rating path is avoiding.
    if album_results:
        _release_type = str(
            album_results[0].get("detected_album_type")
            or album_results[0].get("album_type")
            or album_results[0].get("musicbrainz_albumtype")
            or album_results[0].get("spotify_album_type")
            or ""
        )
        try:
            if normalize_primary_release_type(_release_type) == "single":
                return 0
        except Exception:
            pass

    raw_scores = _album_reference_scores(album_results, score_key="_raw_combined")
    if len(raw_scores) < 3:
        return 0

    changed = 0
    rows: list[dict[str, Any]] = []

    for tr in album_results:
        raw = float(tr.get("_raw_combined") or 0)
        if raw <= 0:
            continue
        if tr.get("_context_only"):
            # Stored sibling: it shapes ``raw_scores`` above but is never
            # remapped or written by a track-scoped scan.
            continue
        remapped = apply_album_relative_popularity(raw, raw_scores)
        # ⭐ TWO COLUMNS, TWO QUESTIONS.
        # ``popularity`` is album-relative (stars/standout decisions);
        # ``final_score`` stays the pre-remap blend so it is comparable ACROSS
        # albums and artists. Writing the remap into final_score is what let a
        # lower-listener track on one album outrank a major hit on another.
        _previous_final = float(tr.get("final_score") or 0)
        tr["final_score"] = raw
        _final_restored = abs(_previous_final - raw) > 0.001

        if abs(remapped - float(tr.get("popularity_score") or 0)) > 0.001:
            tr["popularity_score"] = remapped
            tr["popularity"] = remapped
            tr["popularity_adjusted"] = True
            rows.append(tr)
            changed += 1
        elif _final_restored:
            rows.append(tr)

    if rows:
        _persist_album_relative_scores(rows)
    return changed


def _apply_track_artist_relative_normalization(
    album_results: list[dict[str, Any]],
    *,
    artist_scores_cache: dict[tuple[str, str], list[float]] | None = None,
) -> int:
    """Remap each track's score onto its credited artist's catalogue band.

    The album under rating is EXCLUDED from that band (see
    ``_load_track_artist_scores``): on a compilation its own tracks are the
    hits being judged, and letting them define the reference is circular.

    ⚠️⚠️ ``popularity_score`` IS REMAPPED; ``final_score`` IS NOT.

    This function used to write the per-artist value into BOTH, which made
    ``final_score`` — the column every cross-track comparison reads (the album
    page's ordering, playlist selection, the popularity report, the star
    monotonicity invariant) — an ARTIST-RELATIVE number on a compilation. Two
    tracks on one album were then measured against two different populations,
    so the values were not comparable even to each other.

    Measured on "Triple J's Hottest 100 (1996)":

        The Prodigy       mean LF  962,642   mean final_score  97.45
        Bush              mean LF  553,215   mean final_score  84.54
        The Smashing Pumpkins mean LF 1,888,518 mean final_score 66.92
        Powderfinger      mean LF   16,977   mean final_score  66.99

    — a 111x listener gap between Smashing Pumpkins and Powderfinger worth
    0.07 score points, while Beck (525k listeners) scored 60.27 against Bush's
    84.54 (553k). Sorting that album by ``final_score`` interleaved the low and
    high bands (25 adjacent star inversions), which is why the report only reads
    sensibly through ``raw_score``.

    ``popularity_score`` keeps the remap because that is what the compilation
    star tier reads ("is this a hit for THIS artist"), which is the question the
    per-artist band is the right answer to. ``final_score`` stays the pre-remap
    blend so it remains one scale across the whole album.
    """
    changed = 0
    rows: list[dict[str, Any]] = []
    artist_scores_cache: dict[tuple[str, str], list[float]] = (
        artist_scores_cache if artist_scores_cache is not None else {}
    )
    album_raw_scores = _album_reference_scores(album_results, score_key="_raw_combined")
    _exclude_album = str(
        (album_results[0].get("album") if album_results else "") or ""
    ).strip()

    for tr in album_results:
        raw = float(tr.get("_raw_combined") or 0)
        if raw <= 0:
            continue
        if tr.get("_context_only"):
            continue

        track_artist = str(tr.get("artist") or "").strip()
        if not track_artist:
            continue

        primary = strip_featured_artist(track_artist)
        _score_key = (primary, str(_exclude_album or "").strip().casefold())
        if _score_key not in artist_scores_cache:
            artist_scores_cache[_score_key] = _load_track_artist_scores(
                primary, exclude_album=_exclude_album or None
            )

        artist_scores = artist_scores_cache[_score_key]
        if len(artist_scores) >= ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
            remapped = apply_track_artist_relative_popularity(raw, artist_scores)
        else:
            remapped = apply_album_relative_popularity(raw, album_raw_scores)

        # ⚠️ ``final_score`` is FORCED back to the pre-remap blend on every row
        # that has one, not merely left alone. A frozen row can still carry a
        # per-artist ``final_score`` written by an earlier scan, and setdefault-
        # style preservation would keep that incomparable value forever.
        _previous_final = float(tr.get("final_score") or 0)
        tr["final_score"] = raw
        _final_restored = abs(_previous_final - raw) > 0.001

        if abs(remapped - float(tr.get("popularity_score") or 0)) > 0.001:
            tr["popularity_score"] = remapped
            tr["popularity"] = remapped
            tr["_artist_relative_score"] = remapped
            tr["popularity_adjusted"] = True
            changed += 1
            rows.append(tr)
        elif _final_restored:
            # The only change was un-remapping ``final_score``; it still has to
            # be written back or the DB keeps the per-artist value.
            rows.append(tr)

    if rows:
        _persist_album_relative_scores(rows)
    return changed


def _persist_album_relative_scores(rows: list[dict[str, Any]]) -> None:
    """Write remapped scores for an album in ONE round trip.

    ⚠️ BATCHED. This used to issue one ``UPDATE`` per row inside a single
    session, and it runs TWICE per album (the provisional pass and the
    artist-boundary reconcile), so an album of T tracks cost 2T statements. The
    values are per-row, not shared, so this is an executemany — the same SQL,
    one DBAPI round trip instead of T.
    """
    if not rows:
        return
    params: list[dict[str, Any]] = []
    for tr in rows:
        tid = str(tr.get("track_id") or "")
        if not tid:
            continue
        _relative = tr.get("popularity")
        if _relative is None:
            _relative = tr.get("popularity_score")
        if _relative is None:
            # Legacy/manual callers carry only final_score; never zero their
            # relative column in the same write.
            _relative = tr.get("final_score")
        params.append({
            "p": float(_relative or 0),
            "f": float(tr.get("final_score") or 0),
            "id": tid,
        })
    if not params:
        return
    try:
        from db.engine import run_with_deadlock_retry

        def _run() -> None:
            with db_session() as session:
                session.execute(
                    text(
                        "UPDATE tracks SET popularity = :p, final_score = :f "
                        "WHERE CAST(id AS TEXT) = :id"
                    ),
                    params,
                )

        # Contention with the background tag writer (or another album writer)
        # on the same rows fails as a lock TIMEOUT (55P03) after 15 s — retry
        # the batch rather than losing the remapped scores.
        run_with_deadlock_retry(_run)
    except Exception as exc:
        # WARNING: when this fails the remapped scores silently never save.
        logger.warning("Album-relative score persist failed", error=str(exc))


def _persist_popularity_marking(rows: list[dict[str, Any]]) -> None:
    """Write popularity marking for an album in ONE round trip.

    ⚠️ BATCHED, for the same reason as ``_persist_album_relative_scores``: this
    ran one ``UPDATE`` per row, twice per album. The two per-row ``continue``
    guards are applied while BUILDING the parameter list, so the statement itself
    is unchanged.
    """
    if not rows:
        return
    params: list[dict[str, Any]] = []
    for tr in rows:
        if tr.get("_context_only"):
            continue
        tid = str(tr.get("track_id") or "")
        if not tid:
            continue

        conf = tr.get("single_confidence")
        sources = tr.get("single_sources")

        # Do not overwrite if confidence is missing or degraded on frozen tracks
        if not conf and tr.get("popularity_frozen"):
            continue

        params.append(
            {
                "marked": bool(tr.get("popularity_marked")),
                "conf": str(conf) if conf else None,
                "sources": json.dumps(sources, ensure_ascii=False) if sources is not None else None,
                "id": tid,
            }
        )
    if not params:
        return
    try:
        from db.engine import run_with_deadlock_retry

        def _run() -> None:
            with db_session() as session:
                session.execute(
                    text(
                        "UPDATE tracks SET popularity_marked = :marked, "
                        "single_confidence = COALESCE(:conf, single_confidence), "
                        "single_sources = COALESCE(CAST(:sources AS JSONB), single_sources) "
                        "WHERE CAST(id AS TEXT) = :id"
                    ),
                    params,
                )

        run_with_deadlock_retry(_run)
    except Exception as exc:
        logger.warning("Popularity marking persist failed", error=str(exc))


def _execute_track_jobs_safely(
    track_jobs, max_workers, artist, album, on_activity=None
) -> list[dict[str, Any] | None]:
    """
    Executes track processing synchronously inside an isolated thread pool.
    Removed timeouts to prevent zombie thread leaks and DB connection pool starvation.

    ⚠️ COOPERATIVE CANCELLATION IS CHECKED BETWEEN TRACKS.

    The artist boundary is the safe place to *stop* the whole pipeline, but it
    is only reached once the current album has fully finished. An abandoned
    artist that is mid-album therefore kept working every remaining track of
    that album — and on a large compilation that can be minutes of DB and
    provider work after the full-scan loop has already given up on it. Checking
    here, before each track is submitted, lets the straggler unwind at the
    next track boundary instead.

    Cancellation is reported as ``{"abandoned": True}`` rather than a partial
    list: the callers treat a non-list as an incomplete phase and skip the
    album, which is exactly right for an artist that was told to stop.
    """
    results = [None] * len(track_jobs)
    if not track_jobs:
        return results

    def _cancelled() -> bool:
        try:
            from services.scan_work_cancel import is_cancelled as _work_cancelled

            return bool(
                _scan_cancellation.is_cancelled(artist) or _work_cancelled()
            )
        except Exception:
            return False

    if _cancelled():
        return {"ok": False, "abandoned": True, "reason": "artist scan cancelled"}

    from services.scan_work_cancel import (
        bind_cancel_token,
        check_cancelled,
        current_cancel_token,
    )

    # Capture in the parent thread: ThreadPoolExecutor workers do not inherit
    # ContextVars, so the token must be bound explicitly inside each worker.
    _work_cancel_token = current_cancel_token()

    def _run_single(job_tuple):
        with bind_cancel_token(_work_cancel_token):
            check_cancelled()
            # ⭐ A REAL TRACK START IS PROGRESS. A 95-track album (or its MB-outage
            # retry) can run for many minutes before the album result exists; the
            # stall watchdog otherwise sees "no result" and cancels a working album
            # at 30m while the ListenBrainz limiter is simply serialising the calls.
            if on_activity is not None:
                try:
                    on_activity()
                except Exception:
                    pass
            _prepared, _tc, _opts, _frozen = job_tuple
            title = _prepared.get("title", "Unknown")
            # ⭐ ATTRIBUTE MB BREAKER DROPS TO THIS TRACK. The global counter cannot
            # tell which of the four concurrent tracks dropped a request; the
            # per-thread counter can, so only those tracks need the retry.
            try:
                from api_clients.musicbrainz_http import (
                    reset_thread_circuit_drop_count,
                    thread_circuit_drop_count,
                )

                reset_thread_circuit_drop_count()
                _track_drop_tracking = True
            except Exception:
                _track_drop_tracking = False
            try:
                res = process_track(
                    track=_prepared,
                    track_context=_tc,
                    album_context=_opts.get("album_context", {}),
                    album_result=_opts.get("album_result", {}),
                    options=_opts,
                    album_lb_listens=_opts.get("album_lb_listens"),
                    artist_max_lf_listeners=_opts.get("artist_max_lf_listeners", 0),
                    artist_lf_context=_opts.get("artist_lf_context", {}),
                    album_tracks=_opts.get("album_tracks", []),
                    mb_cached_singles=_opts.get("mb_cached_singles", set()),
                    mb_cached_promos=_opts.get("mb_cached_promos", set()),
                    mb_singles_cache_complete=_opts.get("mb_singles_cache_complete", False),
                    discogs_cached_singles=_opts.get("discogs_cached_singles", set()),
                    discogs_cached_promos=_opts.get("discogs_cached_promos", set()),
                    prefetched_popularity=_opts.get("prefetched_popularity", {}),
                )
            except Exception as exc:
                logger.error(f"[TRACK-WORKER] Error processing track '{title}': {exc}")
                return None
            if (
                _track_drop_tracking
                and isinstance(res, dict)
                and thread_circuit_drop_count() > 0
            ):
                res["_mb_outage_dropped"] = True
            return res

    cancelled = False
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="track_worker"
    ) as pool:
        future_to_idx = {}
        for i, job in enumerate(track_jobs):
            if _cancelled():
                cancelled = True
                break
            future_to_idx[pool.submit(_run_single, job)] = i
        for future in concurrent.futures.as_completed(future_to_idx.keys()):
            idx = future_to_idx[future]
            try:
                results[idx] = future.result()
            except Exception as exc:
                logger.warning("Track worker crashed", artist=artist, album=album, error=str(exc))
            if _cancelled():
                cancelled = True
                break

    if cancelled:
        logger.info(
            "Track phase cancelled between tracks — abandoning the album",
            artist=artist,
            album=album,
        )
        return {"ok": False, "abandoned": True, "reason": "artist scan cancelled"}

    return results


def _dedupe_track_payloads(payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One payload per track id, LAST write wins.

    ⭐ THE MUSICBRAINZ-OUTAGE RETRY RE-RUNS THE TRACK PHASE. The first pass's
    finished tracks are already in ``_deferred_persist``; re-running the phase
    adds a second payload for the same ids. Draining both wrote every track
    twice — the reported 54 results for a 27-track album. The second pass is
    the authoritative one, so it replaces the first in place (the save order is
    kept). Payloads without a usable id are passed through; bulk upsert needs
    them to decide for itself.
    """
    deduped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    passthrough: list[dict[str, Any]] = []
    for payload in payloads or []:
        if not isinstance(payload, dict):
            continue
        key = str(payload.get("id") or payload.get("track_id") or "").strip()
        if not key:
            passthrough.append(payload)
            continue
        if key not in deduped:
            order.append(key)
        deduped[key] = payload
    return [deduped[key] for key in order] + passthrough


def _merge_retry_track_results(
    full_results: list[dict[str, Any] | None],
    retry_results: list[dict[str, Any] | None] | dict[str, Any],
    indices: list[int],
) -> list[dict[str, Any] | None]:
    """Replace only the retried tracks, matched by ``track_id``.

    ``retry_results`` is aligned with the retry SUBSET, not the full job list, so
    it cannot be assigned by position. A non-list (the phase was abandoned) leaves
    the first pass untouched.
    """
    if not isinstance(full_results, list) or not isinstance(retry_results, list):
        return full_results
    by_id = {
        str(result.get("track_id") or ""): result
        for result in retry_results
        if isinstance(result, dict) and str(result.get("track_id") or "")
    }
    for index in indices:
        if not (0 <= index < len(full_results)):
            continue
        current = full_results[index]
        if not isinstance(current, dict):
            continue
        replacement = by_id.get(str(current.get("track_id") or ""))
        if replacement is not None:
            full_results[index] = replacement
    return full_results


def _artist_resume_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").strip().lower())


def _album_resume_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


def _album_checkpoint_path(options: dict[str, Any]) -> str | None:
    raw = options.get("stop_progress_file") or options.get("progress_file")
    path = str(raw or "").strip()
    return path or None


def _album_resume_target(
    options: dict[str, Any], checkpoint_path: str | None
) -> tuple[str, str]:
    """The saved (artist, album) this scan should resume after, or ("", "").

    Applies only when the scan is indeed resuming that artist: either the
    explicit ``resume_from`` points at the saved artist (dashboard resume /
    popularity-mode resume) or a targeted artist scan names it. A fresh scan
    from the top or a scan for a different artist ignores the saved point.
    """
    if not checkpoint_path:
        return "", ""
    resume_from = str(options.get("resume_from") or "").strip()
    artist_filter = str(options.get("artist_filter") or "").strip()
    if not resume_from and not artist_filter:
        return "", ""
    point = get_album_scan_checkpoint(checkpoint_path) or {}
    stored_artist = str(point.get("artist") or "").strip()
    stored_album = str(point.get("album") or "").strip()
    if not stored_artist or not stored_album:
        return "", ""
    target_artist = artist_filter or resume_from
    if _artist_resume_key(target_artist) != _artist_resume_key(stored_artist):
        return "", ""
    return stored_artist, stored_album


def _apply_album_resume_point(
    albums: list[dict[str, Any]], artist: str, album: str
) -> list[dict[str, Any]]:
    """Drop the resumed artist's albums up to and including ``album``.

    Albums from other artists are kept. If the saved album cannot be found
    (renamed or removed), nothing is skipped so the artist starts from the top.
    """
    if not artist or not album or not albums:
        return albums
    target_artist = _artist_resume_key(artist)
    target_album = _album_resume_key(album)
    match_index: int | None = None
    for index, row in enumerate(albums):
        row_artist = str(row.get("artist") or row.get("album_artist") or "")
        if _artist_resume_key(row_artist) != target_artist:
            continue
        if _album_resume_key(row.get("album")) == target_album:
            match_index = index
            break
    if match_index is None:
        return albums
    kept: list[dict[str, Any]] = []
    skipped = 0
    for index, row in enumerate(albums):
        row_artist = str(row.get("artist") or row.get("album_artist") or "")
        if index <= match_index and _artist_resume_key(row_artist) == target_artist:
            skipped += 1
            continue
        kept.append(row)
    if skipped:
        log_unified(
            f"Resuming artist '{artist}' after album '{album}' — "
            f"skipping {skipped} already-scanned album(s)"
        )
    return kept


def run_scan(
    *,
    verbose: bool = False,
    resume_from: str | None = None,
    artist_filter: str | None = None,
    album_filter: str | None = None,
    artists: list[str] | None = None,
    track_id_filter: str | None = None,
    skip_header: bool = False,
    force: bool = False,
    filter_missing: bool = False,
    singles_only: bool = False,
    singles_with_missing_popularity: bool = False,
    popularity_only: bool = False,
    metadata_only: bool = False,
    genres_only: bool = False,
    finalise_only: bool = False,
    clear_single_detection_sources: list | None = None,
    stop_progress_file: str | None = None,
    caller_scan_type: str | None = None,
    **extra_kwargs: Any,
) -> dict[str, Any]:
    options = {
        "verbose": verbose,
        "resume_from": resume_from,
        "artist_filter": artist_filter,
        "album_filter": album_filter,
        "artists": artists,
        "track_id_filter": track_id_filter,
        "skip_header": skip_header,
        "force": force,
        "filter_missing": filter_missing,
        "singles_only": singles_only,
        "singles_with_missing_popularity": singles_with_missing_popularity,
        "popularity_only": popularity_only,
        "metadata_only": metadata_only,
        "genres_only": genres_only,
        "finalise_only": finalise_only,
        "clear_single_detection_sources": clear_single_detection_sources,
        "stop_progress_file": stop_progress_file,
        "caller_scan_type": caller_scan_type,
        **extra_kwargs,
    }

    # ⚠️ Derived from ``options``, so it MUST be bound before its first use.
    # It used to be assigned ~100 lines further down, just after the scan
    # banner — but the banner itself reads it (``_scan_mode_label``), so every
    # scan with ``force=False`` died with
    #   UnboundLocalError: cannot access local variable '_singles_pass' where
    #   it is not associated with a value
    # which aborted the whole artist.  ``force=True`` masked it: the expression
    # ``"Forced Scan" if force else (...)`` short-circuits and never evaluates
    # ``_singles_pass``, so only non-forced scans crashed.
    _singles_pass = bool(
        options.get("singles_only") or options.get("singles_with_missing_popularity")
    )

    try:
        _essentia_enabled = bool(get_feature("run_essentia", False))
    except Exception:
        _essentia_enabled = False
    options["run_essentia"] = _essentia_enabled

    _deferred_persist = DeferredPersistSink()

    update(stage="loading", progress=3, message="Loading scan candidates...")
    albums = load_candidates(options)
    _album_cp_path = _album_checkpoint_path(options)
    _resumed_album_skip_applied = False
    if _album_cp_path:
        _resume_artist, _resume_album = _album_resume_target(options, _album_cp_path)
        if _resume_album:
            _albums_before_resume = len(albums)
            albums = _apply_album_resume_point(albums, _resume_artist, _resume_album)
            _resumed_album_skip_applied = len(albums) != _albums_before_resume
    total_albums = len(albums)
    start(total_items=total_albums)

    if not albums:
        if _resumed_album_skip_applied and _album_cp_path:
            # The saved album was the artist's last one — the artist is done.
            try:
                clear_album_scan_checkpoint(_album_cp_path)
            except Exception as exc:
                logger.debug("Album checkpoint clear failed", error=str(exc))
        if force:
            log_unified("Popularity Scan - No candidate tracks/albums were loaded from the library — check the library has been imported.")
        else:
            log_unified("Popularity Scan - No tracks found. All tracks may already have popularity data (run in Forced mode to rescan).")
        update(stage="complete", progress=100, message="No albums to scan.", processed=0, total_items=0)
        finish(success=True)
        return {
            "success": True, 
            "albums_processed": 0, 
            "tracks_processed": 0,
            "run_essentia": _essentia_enabled,
        }

    _banner_artist = str(options.get("artist_filter") or "").strip()
    _banner_album = str(options.get("album_filter") or "").strip()

    # Readable section report framing. The detailed per-call instrumentation
    # ([MB] call started/completed, [ENRICH]/[SCAN] section tracing) is
    # debug-gated, so at the default log level this banner plus the per-stage
    # sections below are the whole scan narrative.
    _scan_mode_label = (
        "Genre Refresh" if options.get("genres_only")
        else "Finalise Pass" if options.get("finalise_only")
        else "Forced Scan" if force
        else ("Singles Pass" if _singles_pass else "Normal Scan")
    )
    if _banner_album:
        _scan_mode_label += " (single album)"

    # Genre orphan deletion is a GLOBAL operation. It runs in the global
    # playlist rebuild (daily/manual/full-scan end), never at the start of an
    # artist or album scan: an incremental scan has no library-wide view.

    albums_processed = 0
    tracks_processed = 0
    skipped_albums = 0
    # The SUBSET of `skipped_albums` that was abandoned by the per-album budget
    # rather than found up to date. Kept separate so the end-of-run summary can
    # tell the truth about why nothing was processed (see _zero_track_summary).
    abandoned_albums = 0
    # Albums parked because the MusicBrainz breaker was open. They are in the
    # durable retry queue and will be revisited without holding this scan.
    parked_albums = 0
    results: list[dict[str, Any]] = []
    last_checkpoint_artist: str | None = None
    scan_type = _resolve_scan_type(options)

    # ── Unified scan events / heartbeat ────────────────────────────────────
    # Presentation only: these never alter a scan decision. The heartbeat is a
    # single coordinator (not one per worker), and every emit is fail-safe.
    _scan_log = None
    _scan_heartbeat = None
    _scan_scope = ""
    _preserved_tracks = 0
    _scan_started_monotonic = time.monotonic()
    try:
        from helpers import scan_log as _scan_log_mod

        _scan_log = _scan_log_mod
        _scan_scope = (
            f"{_banner_artist} — {_banner_album}" if _banner_album
            else (_banner_artist or "library")
        )
        _scan_log.reset_playlist_outcomes()
        _scan_log.SCAN_WARNINGS.reset()
        _scan_log.set_playlist_batch(True)
        _scan_log.scan_started(
            scope=_scan_scope,
            mode=_scan_mode_label,
            albums=total_albums,
            tracks=sum(
                len(c.get("tracks") or []) if isinstance(c, dict) else 0
                for c in albums
            ),
            scan_id=f"scan-{int(_scan_started_monotonic)}",
            force=bool(force),
        )
    except Exception as _scan_log_exc:
        logger.debug("Scan event setup failed", error=str(_scan_log_exc))
        _scan_log = None
        _scan_heartbeat = None

    _scan_threads = 4
    try:
        _scan_threads = int(((get_config().get("popularity") or {}).get("scan_threads") or 4))
    except Exception:
        pass
    _scan_threads = max(1, min(_scan_threads, 8))

    try:
        _prefetch_budget = float(get_prefetch_budget_seconds() or 0) or None
    except Exception:
        _prefetch_budget = None

    # Per-ALBUM wall-clock budget.  ``None`` disables it.  This is the budget
    # that actually matches a stuck call (one album not finishing), so it is
    # what isolates the damage to a single album instead of discarding the
    # artist.
    _album_budget = _resolve_album_budget()

    # ── Track-scoped scan ─────────────────────────────────────────────────
    # Only the named track is processed. The rest of its album is still
    # loaded and fed to the RATING pass as stored context (``_context_only``),
    # so the album/artist z-scores are the same ones a full album scan would
    # use while only the target is written.
    _track_scan_id = str(options.get("track_id_filter") or "").strip()
    _track_scoped = bool(_track_scan_id)

    log_unified(f"[POPULARITY] Scan mode: {scan_type.capitalize()} — {total_albums} album(s) queued")
    if _track_scoped:
        log_unified(
            f"[POPULARITY] Track-scoped scan: {_track_scan_id} — sibling tracks "
            "contribute their stored scores; only this track is written"
        )
    if force:
        log_unified("[POPULARITY] Forced mode — album-skip and score-freeze checks are DISABLED")

    if not artist_filter and not album_filter:
        try:
            _letters = []
            for _cand in albums or []:
                _c = str((_cand.get("artist") or " ")[0].upper())
                _c = "#" if not _c.isalpha() else _c
                if not _letters or _letters[-1] != _c:
                    _letters.append(_c)
            if _letters:
                log_unified(f"[POPULARITY] Letter groups queued: {' → '.join(_letters)}")
        except Exception:
            pass

    artist_lf_context_cache: dict[str, dict[str, Any]] = {}
    artist_mb_singles_cache: dict[str, set[str]] = {}
    #: Whether the artist's MusicBrainz single/EP title list came from a FRESH
    #: prefetch (a complete answer) — lets single detection skip a per-track
    #: release-group search for this artist.
    artist_mb_singles_complete: dict[str, bool] = {}
    artist_mb_promo_cache: dict[str, set[str]] = {}
    artist_discogs_singles_cache: dict[str, set[str]] = {}
    artist_discogs_promo_cache: dict[str, set[str]] = {}
    artist_all_tracks: dict[str, list[dict[str, Any]]] = {}
    for _cand in albums or []:
        _cand_artist = str(_cand.get("artist") or "")
        if _cand_artist:
            artist_all_tracks.setdefault(_cand_artist, []).extend(_cand.get("tracks") or [])

    last_prefetch_artist: str | None = None
    prefetched_popularity: dict[str, dict[str, Any]] = {}
    effective_stop_file = stop_progress_file or extra_kwargs.get("progress_file")
    _last_letter: str | None = None
    _last_quarter = 0
    _artist_scan_results: dict[str, list[dict[str, Any]]] = {}
    _per_album_posted_keys: set[tuple[str, str]] = set()
    #: artist -> set of locked track IDENTITIES (``_lock_identity``), NOT titles.
    _artist_5star_locked_ids: dict[str, set[str]] = {}
    _artist_pending_albums: dict[str, list[dict[str, Any]]] = {}
    _artist_db_rows_cache: dict[str, list[Any]] = {}
    _artist_db_listen_cache: dict[str, list[Any]] = {}
    # Keyed artist -> {casefolded source album -> rename entry}, NOT a list.
    # A list allowed the same rename to be queued once per album_row (multi-disc
    # sets, or the same album under differing album_artist casing) and then
    # applied repeatedly, re-appending the edition annotation each time.
    _deferred_album_renames: dict[str, dict[str, dict[str, Any]]] = {}
    _essential_featured_rows: list | None = None
    _essential_playlists_done: set[str] = set()
    _section_artist: str | None = None
    _pre_scan_done_artist: str | None = None

    def _load_artist_db_scores(artist: str, scanned_titles: set[str]) -> list[float]:
        db_rows: list[tuple[str, str]] = []
        try:
            if artist not in _artist_db_rows_cache:
                with db_session() as session:
                    rows = session.execute(
                        text(
                            "SELECT title, album, final_score FROM tracks "
                            "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                            "AND final_score > 0"
                        ),
                        {"artist": artist},
                    ).fetchall()
                _artist_db_rows_cache[artist] = rows or []

            rows = _artist_db_rows_cache[artist]
            db_rows = [
                (str(r[1] or ""), float(r[2] or 0))
                for r in rows
                if r[2] and str(r[0] or "").strip().lower() not in scanned_titles and not is_bonus_track_title(str(r[0] or ""))
            ]
        except Exception as exc:
            logger.debug("Artist DB score fetch failed", artist=artist, error=str(exc))

        try:
            db_scores = reanchor_scores_to_album_relative(db_rows)
        except Exception as exc:
            logger.debug("Artist DB score re-anchor failed", artist=artist, error=str(exc))
            db_scores = [float(s) for _alb, s in db_rows]

        return list(db_scores)

    def _load_artist_db_listeners(artist: str, scanned_titles: set[str]) -> list[float]:
        try:
            if artist not in _artist_db_listen_cache:
                with db_session() as session:
                    rows = session.execute(
                        text(
                            "SELECT title, lastfm_listeners FROM tracks "
                            "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                            "AND COALESCE(lastfm_listeners, 0) > 0"
                        ),
                        {"artist": artist},
                    ).fetchall()
                _artist_db_listen_cache[artist] = rows or []

            rows = _artist_db_listen_cache[artist]
            return [
                float(r[1] or 0)
                for r in rows
                if float(r[1] or 0) > 0 and str(r[0] or "").strip().lower() not in scanned_titles and not is_bonus_track_title(str(r[0] or ""))
            ]
        except Exception as exc:
            logger.debug("Artist DB listen fetch failed", artist=artist, error=str(exc))
            return []

    def _post_album_stars(artist: str, album_results: list[dict[str, Any]], is_compilation: bool = False, is_va_compilation: bool = False, reconciled: bool = False, provisional: bool = False, album: str = "") -> dict[str, Any]:
        if not album_results or options.get("metadata_only"):
            return {}
        # ⚠️ ALBUM-RELATIVE NORMALIZATION RUNS UNDER V2 TOO. This updates the
        # legacy ``popularity`` column (album-relative) while leaving
        # ``final_score`` on the catalogue-wide pre-remap blend. Run it on the
        # per-album pass only; the artist-boundary reconcile pass has already
        # applied it and must not repeat the writes under V2.
        if not reconciled:
            try:
                _apply_album_relative_normalization(
                    album_results,
                    is_compilation=(is_compilation or is_va_compilation),
                    artist_scores_cache=options.setdefault(
                        "_track_artist_scores_cache", {}
                    ),
                )
            except Exception as exc:
                logger.debug("Album-relative normalization failed", error=str(exc))
        # Rating Engine V2 owns the final stars. Running V1's provisional and
        # reconciled passes first was wasted work and produced contradictory
        # V1 demotion logs before V2 overwrote them at finalise.
        try:
            from helpers.config_helpers import get_rating_v2_config

            _v2_enabled = bool(get_rating_v2_config().get("enabled"))
        except Exception:
            # ⚠️ FAIL CLOSED. During a crash/resume the config read can fail
            # while the database is recovering. Interpreting that as "V2 is
            # off" let V1 rate the whole resumed scan. V2 is the default, so an
            # unreadable config must keep V1 OUT, not let it take over.
            _v2_enabled = True
        if _v2_enabled:
            # V2 is catalogue-global: do NOT run the whole-library evaluation
            # once per album batch. Record the album as awaiting the boundary
            # pass (finalise_scan applies once for an artist/VA scope; a full
            # scan defers all applies to its end). Mark the rows provisional so
            # an interrupted scan is forced to reconcile them next time.
            if album and provisional and not reconciled:
                _pending_by_artist = options.setdefault(
                    "_rating_v2_pending_albums", {}
                )
                _pending = _pending_by_artist.setdefault(artist, [])
                if album not in _pending:
                    _pending.append(album)
                try:
                    from services.popularity.scan_scope import (
                        mark_rating_v2_pending,
                        rating_v2_deferred,
                    )

                    if rating_v2_deferred():
                        mark_rating_v2_pending(artist, album)
                except Exception:
                    pass
                _mark_tracks_stars_provisional(album_results)
            return {}

        _artist_results = _artist_scan_results.get(artist, [])
        scan_scores = [
            float(r.get("popularity_score") or 0)
            for r in _artist_results
            if float(r.get("popularity_score") or 0) > 0 and not bool(r.get("exclude_from_stats"))
        ]

        scanned_titles = {str(r.get("title") or "").strip().lower() for r in _artist_results}
        _db_scores = _load_artist_db_scores(artist, scanned_titles)
        artist_scores = scan_scores + _db_scores

        # ⚠️ MATCHED BY TRACK IDENTITY, NOT TITLE. The set holds
        # ``_lock_identity`` values; comparing titles here is what let a locked
        # Disc-1 track hand its 5★ verdict to a weaker same-titled track on
        # Disc 2.
        _locked_set = _artist_5star_locked_ids.get(artist) or set()
        if _locked_set:
            # ⚠️ In a POPULARITY-ONLY scan the lock is announced but NOT applied:
            # `_assign_stars` excludes the lock branch when `popularity_only` is
            # set (a pinned contract), and that mode also blocks `is_standout`
            # and the forced-percentile floor while `_album_z_band_star` caps at
            # 4★. A studio-album track therefore cannot reach 5★ in this mode.
            # Logging "LOCKED" without saying so made the log contradict the
            # stored rating.
            _lock_applies = (
                not bool(options.get("popularity_only"))
                and not bool(is_compilation)
                and not bool(is_va_compilation)
            )
            for _tr in album_results:
                if _lock_identity(_tr) in _locked_set:
                    if not _lock_applies:
                        # Never set the flag when finalise will refuse it. The
                        # old code still logged (and stored) a lock that the
                        # compilation rules then overrode.
                        if is_compilation or is_va_compilation:
                            log_scan_detail(
                                f"[scan_runner] '{_tr.get('title')}' → catalog top "
                                "(5★ lock NOT applied: compilation rated per track artist)"
                            )
                        elif bool(options.get("popularity_only")):
                            log_scan_detail(
                                f"[scan_runner] '{_tr.get('title')}' → catalog top "
                                "(5★ lock NOT applied: popularity-only scan caps regular albums at 4★)"
                            )
                        continue
                    _tr["_global_5star_locked"] = True
                    if not bool(_tr.get("exclude_from_stats")) and not bool(_tr.get("is_live")):
                        log_scan_detail(f"[scan_runner] '{_tr.get('title')}' → GLOBAL 5★ LOCKED (raw {float(_tr.get('_raw_combined') or 0):.1f}, catalog top)")

        try:
            _sd = get_config().get("single_detection") or {}
            _top_pct = float(_sd.get("artist_top_percentile", 0.10) or 0.10)
            _medium_pct = float(_sd.get("artist_medium_bump_percentile", 0.20) or 0.20)
            _large_pct = float(_sd.get("artist_top_percentile_large", 0.25) or 0.25)
            _large_threshold = int(_sd.get("artist_catalog_large_threshold", 30) or 30)
        except Exception:
            _top_pct, _medium_pct, _large_pct, _large_threshold = 0.10, 0.20, 0.25, 30

        if is_va_compilation:
            _top_cutoff = _medium_cutoff = None
        else:
            _top_cutoff, _medium_cutoff, _top_n, _medium_n = _artist_top_marked_cutoffs(
                scan_scores, _db_scores,
                top_percentile=_top_pct,
                medium_percentile=_medium_pct,
                large_catalog_percentile=_large_pct,
                large_catalog_threshold=_large_threshold,
            )

        if not options.get("popularity_only") and (is_va_compilation or _top_cutoff is not None):
            if is_va_compilation:
                _mark_track_artist_top_band(album_results)
            elif _top_cutoff is not None:
                for _tr in album_results:
                    if _tr.get("_context_only"):
                        continue
                    if bool(_tr.get("exclude_from_stats")) or is_instrumental_track_title(str(_tr.get("title") or "")):
                        _tr["popularity_marked"] = False
                        continue

                    _score = float(_tr.get("popularity_score") or 0)
                    _top_marked = _score >= _top_cutoff and _score > 0
                    _medium_marked = (_score >= _medium_cutoff and _score > 0 and bool(_tr.get("is_single")) and str(_tr.get("single_confidence") or "low") == "medium")
                    _tr["popularity_marked"] = bool(_top_marked or _medium_marked)

            _apply_popularity_marking_bump(album_results)
            try:
                _persist_popularity_marking(album_results)
            except Exception as exc:
                logger.debug("Popularity marking persist skipped", artist=artist, error=str(exc))

        try:
            _outcome = post_album_star_ratings(
                album_results=album_results,
                artist=artist,
                artist_scores=artist_scores,
                options=options,
                # Only this layer still holds the album CONTEXT, so the
                # compilation verdict is passed DOWN. Re-deriving it inside
                # the finalise stage read ``album_results[0]["album_type"]``,
                # a key the track stage never writes, so it always came back
                # empty and every compilation was rated as a studio album.
                is_compilation=bool(is_compilation),
                is_va_compilation=bool(is_va_compilation),
                # Two-phase rating: this call's provenance.
                stars_reconciled=bool(reconciled),
                # Phase 1 suppresses the per-track lines and the SCAN RESULTS
                # table (partial artist context); the reconcile pass prints them.
                provisional=bool(provisional),
            )
            if int(_outcome.get("star_ratings") or 0) > 0:
                _per_album_posted_keys.add((artist, str(album_results[0].get("album") or "")))
                return _outcome
        except Exception as exc:
            logger.debug("Per-album star posting failed", artist=artist, error=str(exc))

        return {}

    def _flush_artist_star_ratings(artist: str) -> None:
        pending = _artist_pending_albums.pop(artist, [])
        if not pending or options.get("metadata_only"):
            return

        try:
            _all_artist_results = _artist_scan_results.get(artist, [])
            # A VA/compilation pending album has no artist-wide catalogue to
            # lock against: its tracks are rated per resolved track artist in
            # finalise. Do not announce a "Various Artists" pre-pass lock.
            _has_non_compilation_album = any(
                not _lock_flag(p.get("is_compilation"))
                and not _lock_flag(p.get("is_va_compilation"))
                for p in pending
            )
            if len(_all_artist_results) >= 5 and _has_non_compilation_album:
                _locked_ids = _compute_global_5star_locked_ids(artist, _all_artist_results, options)
                if _locked_ids:
                    _artist_5star_locked_ids[artist] = _locked_ids
                    log_scan_detail(f"[scan_runner] Global 5★ pre-pass: locked {len(_locked_ids)} catalog top track(s) for '{artist}'")
        except Exception as exc:
            logger.debug("Global 5★ pre-pass failed", artist=artist, error=str(exc))

        # ⭐ The albums whose ratings were actually posted for THIS artist.
        # The cover pass below needs them: they are the albums whose tracks
        # can feed a genre playlist, and therefore the playlists that owe a
        # cover check.
        if pending:
            log_scan_detail(
                f"[GLOBAL_RECONCILIATION] Cross-album caps and locks for "
                f"'{artist}' ({len(pending)} pending album(s))"
            )
        _updated_albums: list[str] = []
        _previous_genres_by_album: dict[str, set[str]] = {}
        _finalise_timings: dict[str, float] = {}
        _artist_started = time.monotonic()

        for _pending in pending:
            _album_results_this = _pending.get("album_results") or []
            if not _album_results_this:
                continue
            _posted = _post_album_stars(
                artist,
                _album_results_this,
                is_compilation=bool(_pending.get("is_compilation")),
                is_va_compilation=bool(_pending.get("is_va_compilation")),
                # The artist-boundary RECONCILE pass: the global 5★ lock and
                # the popularity-marking cutoffs were computed over the artist's
                # COMPLETE catalogue above, so this rating is FINAL.
                reconciled=True,
            )
            if _posted:
                _report_album_summary(_pending.get("report") or {}, _album_results_this)
                _album_name = str(_pending.get("album") or "")
                _updated_albums.append(_album_name)
                _previous_genres_by_album[_album_name] = set(
                    _pending.get("previous_genres") or set()
                )
                for _timing_key, _timing_value in (_posted.get("timings") or {}).items():
                    _finalise_timings[_timing_key] = (
                        _finalise_timings.get(_timing_key, 0.0) + float(_timing_value or 0.0)
                    )

        # ── Incremental genre refresh, ONCE per artist ──────────────────────
        #
        # Normal finalisation refreshes only the genre playlists this artist's
        # albums can have changed. The affected set is the union of the genres
        # loaded before the scan and the genres stored now, so a genre MOVE
        # refreshes BOTH playlists, and a rating change within one genre still
        # refreshes that genre. Library-wide reconciliation is deferred to the
        # daily/manual global rebuild.
        if _updated_albums:
            _genre_started = time.monotonic()
            try:
                refresh_genre_playlists_for_albums(
                    artist,
                    _updated_albums,
                    previous_genres_by_album=_previous_genres_by_album,
                    timings=_finalise_timings,
                )
            except Exception as exc:
                logger.debug("Genre playlist refresh failed", artist=artist, error=str(exc))
            if "genre_playlist_refresh" not in _finalise_timings:
                _finalise_timings["genre_playlist_refresh"] = time.monotonic() - _genre_started

        # ── AI cover art for the genre playlists this artist feeds ──────────
        #
        # This pass only asks which genre playlists the artist's updated tracks
        # feed and ensures each carries its AI cover. The playlist CONTENT is
        # synced by the incremental refresh above (and, for the full library,
        # reconciled by the daily/manual global rebuild).
        #
        # Never fatal: an image API that is out of quota must not cost the
        # scan its ratings.
        if _updated_albums and not _track_scoped:
            _cover_started = time.monotonic()
            try:
                refresh_genre_playlist_covers_for_artist(artist, _updated_albums)
            except Exception as exc:
                logger.debug("Genre playlist cover pass failed", artist=artist, error=str(exc))
            _finalise_timings["cover_playlists"] = time.monotonic() - _cover_started

        _finalise_timings["total"] = time.monotonic() - _artist_started
        logger.info(
            "[FINALISE_TIMING]",
            artist=artist,
            **{key: round(value, 3) for key, value in _finalise_timings.items()},
        )
        log_scan_detail(
            f"[FINALISE_TIMING] artist='{artist}' "
            f"ratings={_finalise_timings.get('ratings', 0.0):.2f}s "
            f"persistence={_finalise_timings.get('persistence', 0.0):.2f}s "
            f"file_tags={_finalise_timings.get('file_tags', 0.0):.2f}s "
            f"navidrome_ratings={_finalise_timings.get('navidrome_ratings', 0.0):.2f}s "
            f"essential_playlist={_finalise_timings.get('essential_playlist', 0.0):.2f}s "
            f"affected_genres={_finalise_timings.get('affected_genres', 0.0):.2f}s "
            f"genre_playlist_refresh={_finalise_timings.get('genre_playlist_refresh', 0.0):.2f}s "
            f"total={_finalise_timings['total']:.2f}s"
        )

    def _report_album_summary(report: dict[str, Any], album_results: list[dict[str, Any]]) -> None:
        """Emit the one authoritative per-track result block for this album.

        Called right after the album's star ratings are assigned, so every
        rating shown is finalised. The decorative ALBUM SUMMARY block was
        removed: its star counts duplicated this per-track list, and its genre
        columns were never populated. Every field falls back safely.
        """
        if not report:
            return
        try:
            # Context-only siblings are used for album-relative scoring; they
            # are not tracks on this album and must not appear as results.
            album_results = [
                r for r in album_results if not r.get("_context_only")
            ]
            # One authoritative per-track result block, AFTER stars are final.
            # Genres live on the DB row (the finalisation/tag pass owns them),
            # so attach them before rendering rather than guessing from the
            # track-stage payload.
            _genre_by_id: dict[str, Any] = {}
            _genre_lookup_failed = False
            _ids = [
                str(r.get("track_id") or r.get("id") or "").strip()
                for r in album_results
                if str(r.get("track_id") or r.get("id") or "").strip()
            ]
            if _ids:
                try:
                    with db_session() as _session:
                        _rows = _session.execute(
                            text(
                                "SELECT CAST(id AS TEXT) AS id, genres FROM tracks "
                                "WHERE CAST(id AS TEXT) IN :ids"
                            ).bindparams(bindparam("ids", expanding=True)),
                            {"ids": list(dict.fromkeys(_ids))},
                        ).fetchall()
                    _genre_by_id = {
                        str(_r[0]): _r[1] for _r in (_rows or [])
                    }
                except Exception as _genre_exc:
                    _genre_lookup_failed = True
                    logger.debug(
                        "Final-results genre fetch failed", error=str(_genre_exc)
                    )
            for _r in album_results:
                _tid = str(_r.get("track_id") or _r.get("id") or "").strip()
                if _tid and _tid in _genre_by_id and not _r.get("genres"):
                    _r["genres"] = _genre_by_id[_tid]

            try:
                from helpers import scan_log as _scan_log_mod

                if _genre_lookup_failed:
                    _scan_log_mod.log_event(
                        "genres.unavailable",
                        "Final genres unavailable for this album — database read failed.",
                        level="warn",
                        album=str(report.get("album") or ""),
                    )
                _scan_log_mod.album_final_results(
                    str(report.get("album") or ""),
                    album_results,
                    show_genres=not _genre_lookup_failed,
                    # A library scan gets the section report, not one full table
                    # per album; an album-scoped scan still gets the table.
                    show_ratings=bool(options.get("album_filter")),
                )
            except Exception as _results_exc:
                logger.debug(
                    "Final results block failed", error=str(_results_exc)
                )
        except Exception as exc:
            logger.debug("Album summary report failed", error=str(exc))

    def _close_artist_section(artist_name: str | None) -> None:
        nonlocal _essential_featured_rows, _essential_playlists_done
        if artist_name:
            try:
                _flush_artist_star_ratings(artist_name)
            except Exception as exc:
                logger.debug("Deferred star-rating flush failed", artist=artist_name, error=str(exc))

            try:
                _renames = _deferred_album_renames.pop(artist_name, {}) or {}
                for _name_update in _renames.values():
                    try:
                        _old = str(_name_update.get("album") or "")
                        _new = str(_name_update.get("new_name") or "")

                        # Re-validate at apply time: an earlier rename in this
                        # batch, or the album tag sync, may have moved the album
                        # since this entry was queued.
                        _resolved, _verdict = safe_album_rename(_old, _new)
                        if not _resolved:
                            logger.debug(
                                "[ALBUM_NAME] Rename skipped at apply time",
                                artist=artist_name, album=_old,
                                proposed=_new, reason=_verdict,
                            )
                            continue

                        _res = apply_album_name_update(
                            artist=artist_name,
                            album=_old,
                            new_name=_resolved,
                            reason=str(_name_update.get("reason") or ""),
                        ) or {}
                        if _res.get("changed"):
                            log_scan_detail(f"[ALBUM_NAME] '{artist_name} - {_old}' → '{_resolved}' (reason={_name_update.get('reason')}, db={_res.get('db_updated')}, files={_res.get('files_updated')})")
                        else:
                            logger.debug(
                                "[ALBUM_NAME] Rename produced no change",
                                artist=artist_name, album=_old, new_name=_resolved,
                            )
                    except Exception as exc:
                        logger.warning("[ALBUM_NAME] Deferred rename failed", artist=artist_name, album=_name_update.get("album"), error=str(exc))
            except Exception as exc:
                logger.debug("[ALBUM_NAME] Deferred rename batch failed", artist=artist_name, error=str(exc))

        _essential_playlists_done, _essential_featured_rows = _close_artist_essential_section(
            artist_name, options, _essential_playlists_done, _essential_featured_rows
        )

        if _essential_playlists_done:
            options["_essential_playlists_done"] = _essential_playlists_done
        if _essential_featured_rows is not None:
            options["_essential_featured_rows"] = _essential_featured_rows

    # The heartbeat starts immediately before the album loop — after every
    # pre-loop setup step — so a setup exception cannot leave a daemon thread
    # emitting after the scan.
    def _log_navidrome_call_stats() -> None:
        """One Navidrome call summary per scan — which endpoint spent the time."""
        try:
            from api_clients.navidrome import format_global_api_call_stats

            summary = format_global_api_call_stats()
            if summary:
                log_scan_detail(f"[NAVIDROME] {summary}")
        except Exception as exc:
            logger.debug("Navidrome call stats unavailable", error=str(exc))

    # The artist the heartbeat is currently watching. Updated at each album
    # boundary (see the album loop); the stall callback uses it to ask the RIGHT
    # artist to unwind. A frozen album never advances to the next boundary, so
    # without a stall callback the heartbeat only ever WARNED about a 17-hour
    # freeze and the worker kept running.
    _stall_artist: dict[str, str | None] = {"name": artist_filter}

    def _on_stall_cancel(label: str) -> None:
        _name = _stall_artist.get("name") or artist_filter
        if not _name:
            return
        try:
            if _scan_cancellation.request_cancel(_name):
                log_unified(
                    f"Scan stalled at {label} — cancelling artist '{_name}' so its "
                    "worker unwinds"
                )
        except Exception as exc:
            logger.debug("Stall cancellation request failed", artist=_name, error=str(exc))

    def _abort_scan_for_stop(artist: str = "") -> bool:
        """Unwind the scan cleanly when a stop/cancel interrupts the album loop.

        A stop observed inside a MusicBrainz wait used to ``break`` out of the
        album loop, which fell through to ``finalise_scan`` (still running the
        whole-library Rating V2 pass), reported the scan ``completed``, and
        summarised the run as "All albums were skipped". Take the same unwind
        the album-boundary stop/cancel checks use instead.
        """
        _close_artist_section(_section_artist)
        if effective_stop_file and is_stop_requested(effective_stop_file):
            log_unified("Scan stopped by user request")
        elif artist and _scan_cancellation.is_cancelled(artist):
            log_unified(
                f"Scan cancelled for artist '{artist}' — abandoned after exceeding its time budget; moving on"
            )
        else:
            log_unified("Scan cancelled")
        try:
            if _scan_log:
                _scan_log.scan_completed(
                    scope=_scan_scope or _banner_artist or "library",
                    outcome="cancelled",
                    albums=albums_processed,
                    tracks=tracks_processed,
                    preserved=_preserved_tracks,
                    failed=abandoned_albums,
                    duration_s=time.monotonic() - _scan_started_monotonic,
                    playlists=_scan_log.playlist_outcome_summary(),
                )
                _scan_log.SCAN_WARNINGS.emit_summary()
                _scan_log.set_playlist_batch(False)
        except Exception:
            pass
        finish(success=False)
        return False

    try:
        if _scan_log:
            try:
                from api_clients.navidrome import reset_global_api_call_stats

                reset_global_api_call_stats()
            except Exception:
                pass
            _scan_heartbeat = _scan_log.ScanHeartbeat(
                activity=lambda: f"{albums_processed}/{total_albums} albums complete",
                on_stop=_log_navidrome_call_stats,
                on_stall_cancel=_on_stall_cancel,
            )
            _scan_heartbeat.start()
    except Exception as _heartbeat_exc:
        logger.debug("Scan heartbeat start failed", error=str(_heartbeat_exc))
        _scan_heartbeat = None

    # Publish the heartbeat's touch to the stage helpers. ``_wait_for_musicbrainz``
    # calls it while waiting out a MusicBrainz outage (and cover detection uses
    # it as ``on_activity``) so the stall watchdog does not cancel a scan that is
    # deliberately waiting on the provider.
    try:
        options["_scan_activity"] = (
            _scan_heartbeat.touch if _scan_heartbeat is not None else None
        )
        options["_scan_set_activity"] = (
            _scan_heartbeat.set_activity if _scan_heartbeat is not None else None
        )
        options["_scan_get_activity"] = (
            _scan_heartbeat.get_activity if _scan_heartbeat is not None else None
        )
    except Exception:
        pass

    _album_loop_exhausted = False
    _registered_cancel_tokens: list[tuple[str, Any]] = []
    try:
        from services.scan_work_cancel import current_cancel_token as _current_work_cancel_token

        _artist_cancel_token = _current_work_cancel_token()
        if _artist_cancel_token is not None:
            _registered_artists: set[str] = set()
            for _cancel_row in albums:
                _cancel_artist = _cancel_row.get("artist") or artist_filter
                if _cancel_artist and _cancel_artist not in _registered_artists:
                    _registered_artists.add(_cancel_artist)
                    _scan_cancellation.register_cancel_token(
                        _cancel_artist, _artist_cancel_token
                    )
                    _registered_cancel_tokens.append((_cancel_artist, _artist_cancel_token))
            if artist_filter and artist_filter not in _registered_artists:
                _scan_cancellation.register_cancel_token(artist_filter, _artist_cancel_token)
                _registered_cancel_tokens.append((artist_filter, _artist_cancel_token))
    except Exception as _cancel_token_exc:
        logger.debug(
            "Artist cancel-token registration failed",
            error=str(_cancel_token_exc),
        )
    try:
        for album_index, album_row in enumerate(albums, start=1):
            # A DB outage is INFRASTRUCTURE, not this album's failure. Abort at
            # the album boundary and let the artist pipeline pause/retry instead
            # of walking every remaining album into a recovering database.
            try:
                from db.engine import (
                    DatabaseUnavailable,
                    db_outage_retry_after,
                    is_db_outage_active,
                )

                if is_db_outage_active():
                    raise DatabaseUnavailable(db_outage_retry_after())
            except ImportError:
                pass

            if effective_stop_file and is_stop_requested(effective_stop_file):
                _close_artist_section(_section_artist)
                log_unified("Scan stopped by user request")
                try:
                    if _scan_log:
                        _scan_log.scan_completed(
                            scope=locals().get("_scan_scope") or _banner_artist or "library",
                            outcome="cancelled",
                            albums=albums_processed,
                            tracks=tracks_processed,
                            preserved=_preserved_tracks,
                            failed=abandoned_albums,
                            duration_s=time.monotonic() - _scan_started_monotonic,
                            playlists=_scan_log.playlist_outcome_summary(),
                        )
                        _scan_log.SCAN_WARNINGS.emit_summary()
                        _scan_log.set_playlist_batch(False)
                except Exception:
                    pass
                finish(success=False)
                return False

            # ── Per-artist cancellation (abandoned straggler) ──────────────
            # When the full-scan loop abandons THIS artist for exceeding its
            # budget, it asks us to stop here.  Same safe boundary as the user
            # stop above: the previous album has completed, so unwinding cannot
            # leave a half-written album — but unlike the user stop it unwinds
            # one artist, not the whole scan.
            #
            # Without this the abandoned worker kept running: it held a DB
            # connection and shared HTTP rate-limiter slots while the loop had
            # already moved on, which made the NEXT artist likelier to time out
            # too (probed: 8 slow artists -> 8 concurrent pipelines). It also kept
            # writing its OWN artist index into the progress row, driving
            # percent_complete BACKWARDS behind the main loop.
            if _scan_cancellation.is_cancelled(album_row.get("artist") or artist_filter):
                _close_artist_section(_section_artist)
                log_unified(
                    f"Scan cancelled for artist '{album_row.get('artist') or artist_filter}' "
                    "— abandoned after exceeding its time budget; moving on"
                )
                try:
                    if _scan_log:
                        _scan_log.scan_completed(
                            scope=locals().get("_scan_scope") or _banner_artist or "library",
                            outcome="cancelled",
                            albums=albums_processed,
                            tracks=tracks_processed,
                            preserved=_preserved_tracks,
                            failed=abandoned_albums,
                            duration_s=time.monotonic() - _scan_started_monotonic,
                            playlists=_scan_log.playlist_outcome_summary(),
                        )
                        _scan_log.SCAN_WARNINGS.emit_summary()
                        _scan_log.set_playlist_batch(False)
                except Exception:
                    pass
                finish(success=False)
                return False

            # ── Pause while the user is doing an interactive MusicBrainz lookup ──
            # A browser request that touches MusicBrainz holds a foreground
            # lease for its lifetime (released when the request ends, plus a
            # short grace). Waiting at the album boundary keeps the scan out of
            # the way so the lookup is instant and the scan's own traffic
            # cannot re-open the circuit breaker underneath it. Bounded and
            # cancellable — a leaked lease can never wedge the scan.
            try:
                from services.musicbrainz_priority import (
                    wait_while_foreground_active,
                )

                _fg_waited = wait_while_foreground_active()
                if _fg_waited >= 0.5:
                    logger.debug(
                        "Scan paused for an interactive MusicBrainz lookup",
                        waited_s=round(_fg_waited, 2),
                    )
            except Exception:
                pass

            artist = album_row.get("artist") or ""
            if artist and artist != _section_artist:
                _artist_norm = str(artist).strip().lower()
                _section_norm = str(_section_artist or "").strip().lower()
                if _artist_norm != _section_norm:
                    _close_artist_section(_section_artist)
                    _section_artist = artist

            # -------------------------------------------------------------
            # Pass-1 artist pre-scan: preload catalogue score/listen baselines
            # so track-level relative scoring has an artist anchor available
            # before the first album of this artist is processed.
            # -------------------------------------------------------------
            if artist:
                _artist_key_norm = str(artist).strip().casefold()
                if _pre_scan_done_artist != _artist_key_norm:
                    _pre_scan_done_artist = _artist_key_norm
                    try:
                        _section_albums = [_ar for _ar in albums if (_ar.get("artist") or "") == artist]
                        _section_titles: set[str] = set()
                        _pre_scores: list[float] = []
                        _pre_listens: list[float] = []

                        for _ar in _section_albums:
                            for _t in (_ar.get("tracks") or []):
                                _t_title = str(_t.get("title") or "").strip().lower()
                                _section_titles.add(_t_title)
                                _score = float(_t.get("final_score") or _t.get("popularity") or _t.get("popularity_score") or 0)
                                if _score > 0:
                                    _pre_scores.append(_score)
                                _lf = float(_t.get("lastfm_listeners") or 0)
                                if _lf > 0:
                                    _pre_listens.append(_lf)

                        _pre_scores += _load_artist_db_scores(artist, _section_titles)
                        try:
                            _pre_listens += _load_artist_db_listeners(artist, _section_titles)
                        except Exception as exc:
                            logger.debug("Pass-1 listen baseline failed", artist=artist, error=str(exc))

                        _pre_primary = strip_featured_artist(artist)
                        if len(_pre_scores) >= ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
                            options["artist_stats_override"] = list(_pre_scores)
                        else:
                            options.pop("artist_stats_override", None)

                        if len(_pre_listens) >= ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
                            options["artist_listen_override"] = list(_pre_listens)
                        else:
                            options.pop("artist_listen_override", None)

                        log_scan_detail(f"[scan_runner] Pass-1 artist pre-scan: {_pre_primary} - {len(_pre_scores)} catalogue score(s), {len(_pre_listens)} listen(s) pre-loaded")
                    except Exception as exc:
                        logger.debug("Pass-1 artist pre-scan failed", artist=artist, error=str(exc))
                        options.pop("artist_stats_override", None)
                        options.pop("artist_listen_override", None)

            album = album_row.get("album") or ""
            tracks = album_row.get("tracks") or []

            # ⭐ "MISSING LISTENBRAINZ DATA ONLY" IS AN ALBUM/Track SCOPE, NOT
            # JUST AN ARTIST SCOPE.
            #
            # Reported: the dashboard option queued an artist because ONE track
            # lacked LB data, and the scan then walked ALL 24 albums (286
            # tracks) of the artist — every track "Preserved · popularity
            # frozen". An album with nothing missing is out of scope: skip it
            # before the genre snapshot, the MusicBrainz breaker wait, the
            # album enrich and the tag sync.
            if (
                options.get("missing_lb_only")
                and tracks
                and not any(_track_missing_listenbrainz(_t) for _t in tracks)
            ):
                skipped_albums += 1
                continue

            def _should_stop_scan() -> bool:
                """User stop OR this artist's cancellation, checked while paused."""
                try:
                    from services.scan_work_cancel import is_cancelled as _work_cancelled

                    _abandoned_work = bool(_work_cancelled())
                except Exception:
                    _abandoned_work = False
                return bool(
                    (effective_stop_file and is_stop_requested(effective_stop_file))
                    or _scan_cancellation.is_cancelled(artist)
                    or _abandoned_work
                )
            # Snapshot the genres as LOADED. The scan's genre writers update
            # the database, and comparing this with the rows at finalise time
            # is what catches a genre MOVE (old playlist AND new playlist).
            try:
                _, _previous_max_genres = _genre_refresh_config()
                _album_previous_genres = _playlist_genres_from_rows(
                    tracks, max_genres=_previous_max_genres
                )
            except Exception as _genre_snapshot_exc:
                logger.debug(
                    "Album genre snapshot failed",
                    artist=artist, album=album, error=str(_genre_snapshot_exc),
                )
                _album_previous_genres = set()
            _genre_cleanup_changed = _cleanup_album_genres_in_scan(
                tracks, artist=artist, album=album
            )
            _album_start = len(results)
            # Report accumulator for this album's closing ALBUM SUMMARY block.
            # Populated as each stage completes; emitted when the album's star
            # ratings are assigned (see _flush_artist_star_ratings).
            _album_report: dict[str, Any] = {
                "album": album,
                "artist": artist,
                "tracks_processed": len(tracks or []),
                "metadata_corrections": 0,
                "genres_added": 0,
                "genres_removed": 0,
                "singles_detected": 0,
                "playlists_updated": 0,
                "started_at": time.monotonic(),
                "release_year": None,
                "album_type": "",
                "release_mbid_found": False,
            }

            _first = (artist or " ")[0].upper()
            _letter = "#" if not _first.isalpha() else _first
            if _letter != _last_letter:
                _last_letter = _letter
                log_scan_detail(f"Popularity Scan - Letter '{_letter}'")

            log_scan_detail(
                f"[{album_index}/{total_albums}] Processing: "
                f"\"{str(album or '').strip()}\" ({len(tracks or [])} Tracks)"
            )

            _is_compilation_artist = _is_comp_artist(artist)
            if artist and artist not in artist_mb_singles_cache and not _is_compilation_artist:
                artist_mb_singles_cache[artist] = _load_mb_single_titles(artist)
            mb_cached_singles = artist_mb_singles_cache.get(artist) or set()
            if artist and artist not in artist_mb_singles_complete and not _is_compilation_artist:
                try:
                    artist_mb_singles_complete[artist] = artist_release_cache_is_fresh(
                        artist, "musicbrainz"
                    )
                except Exception:
                    artist_mb_singles_complete[artist] = False
            mb_singles_complete = bool(artist_mb_singles_complete.get(artist, False))

            if artist and artist not in artist_mb_promo_cache and not _is_compilation_artist:
                artist_mb_promo_cache[artist] = _load_mb_promo_titles(artist)
            mb_cached_promos = artist_mb_promo_cache.get(artist) or set()

            if artist and artist not in artist_discogs_singles_cache and not _is_compilation_artist:
                artist_discogs_singles_cache[artist] = _load_discogs_single_titles(artist)
            discogs_cached_singles = artist_discogs_singles_cache.get(artist) or set()

            if artist and artist not in artist_discogs_promo_cache and not _is_compilation_artist:
                artist_discogs_promo_cache[artist] = _load_discogs_promo_titles(artist)
            discogs_cached_promos = artist_discogs_promo_cache.get(artist) or set()

            _mode_meta = bool(options.get("metadata_only"))
            _mode_genres = bool(options.get("genres_only"))
            _mode_pop = bool(options.get("popularity_only"))
            _mode_singles = bool(options.get("singles_only") or options.get("singles_with_missing_popularity"))
            _mode_finalise = bool(options.get("finalise_only"))
            _album_is_old = _album_release_is_old(tracks)

            # Can this pass fill a singles gap at all? Same predicate
            # ``track_stage`` uses for its singles section. See
            # ``_singles_gap_fill``.
            _runs_singles = _pass_runs_singles(options)

            skip_album = False
            _provider_refresh_only = False
            force_metadata_for_this_album = False

            # FINALISE USED TO BYPASS THESE GATES ENTIRELY, on the reasoning that
            # the per-album file-tag sync below is the whole point of the pass and
            # the freshness gates would leave every already-scanned album (i.e.
            # almost all of them) never finalised.
            #
            # Reported: *"a non forced Finalise scan took 3 minutes to complete"*
            # for ONE album, with 12 more queued — because a non-forced run re-visited
            # every album in the library no matter what Config said. It now follows
            # the CONFIG RULES for the scan type it runs: `_resolve_scan_type` maps
            # a finalise pass to ``singles`` (it is dispatched as `singles_only`),
            # so the **Singles Scan Window** — and the singles half of
            # `Skip Unchanged Albums` — decide, each against the ``singles`` history
            # this very pass records. `0` still means always run, Force still
            # bypasses, and the completeness override below still forces an
            # incomplete album through.
            #
            # DELIBERATE TRADE-OFF: an album skipped here does NOT get its file-tag
            # sync on this pass. That is what "skip" means, and it is the rule the
            # user configured.
            if not album_filter:
                # ⭐ A FORCED pass may still be rate-limited. "Force" means
                # bypass the normal skip windows, not "run the same expensive
                # finalise/singles pass every time the button is pressed".
                if force:
                    try:
                        if _mode_finalise:
                            _forced_days = int(
                                get_feature("forced_finalise_skip_days", 0) or 0
                            )
                        elif _mode_singles:
                            _forced_days = int(
                                get_feature("forced_singles_skip_days", 0) or 0
                            )
                        else:
                            _forced_days = 0
                    except Exception:
                        _forced_days = 0
                    if _forced_days > 0 and was_album_scanned(
                        artist, album, scan_type, _forced_days
                    ):
                        skip_album = True
                        log_scan_detail(
                            f"Popularity Scan - Skipping forced "
                            f"{'finalise' if _mode_finalise else 'singles'} pass for "
                            f"\"{str(album or '').strip()}\" "
                            f"(ran within last {_forced_days} days)"
                        )

            if not force and not album_filter:
                try:
                    # One definition with the load-time scan plan
                    # (``scan_window_days``) so plan and gate cannot disagree.
                    skip_days = scan_window_days(options, album_is_old=_album_is_old)
                except Exception:
                    skip_days = 7

                if skip_days > 0:
                    if was_album_scanned(artist, album, scan_type, skip_days):
                        skip_album = True
                        log_scan_detail(f"Popularity Scan - Skipping album \"{str(album or '').strip()}\" (scanned within last {skip_days} days)")
                    elif get_feature("skip_unchanged_albums", True) and tracks and not _mode_meta:
                        # "Assessed" is asked through the ONE helper, so this gate
                        # and the gap fill below cannot disagree about it.
                        _singles_unassessed = _tracks_without_singles_verdict(tracks)
                        # "Assessed" is ONE helper (module-level, tested behaviourally):
                        # a stored 0.0 IS an assessment, only NULL means "never
                        # scored" — see _track_has_assessed_score.
                        if _mode_singles:
                            all_done = not _singles_unassessed
                        elif _mode_pop:
                            all_done = all(_track_has_assessed_score(t) for t in tracks)
                        else:
                            all_done = (
                                all(_track_has_assessed_score(t) for t in tracks)
                                and not _singles_unassessed
                            )
                        if all_done:
                            skip_album = True
                            log_scan_detail(f"Popularity Scan - Skipping album \"{str(album or '').strip()}\" (no changes detected)")

                # Completeness override: never skip an album that is still missing
                # genres/tags, scores, album type, or MusicBrainz identity fields.
                # This runs for every album/mode so missing information is always
                # looked up and filled during the scan; confirmed-miss stamps keep
                # genuinely unfillable entities from looping.
                incomplete, reason = is_album_incomplete(
                    tracks,
                    require_all_genre_sources=_mode_genres,
                    include_metadata_targets=True,
                )
                if incomplete:
                    if skip_album:
                        skip_album = False
                        log_unified(f"Popularity Scan - Album recently scanned but incomplete — forcing rerun ({reason})")
                    else:
                        logger.debug(
                            "Album has missing metadata — completing during scan",
                            artist=artist,
                            album=album,
                            reason=reason,
                        )
                    force_metadata_for_this_album = True
                if _genre_cleanup_changed and skip_album:
                    skip_album = False
                    log_unified(
                        f"Popularity Scan - Album \"{str(album or '').strip()}\" had non-canonical genres "
                        "cleaned — refreshing playlists"
                    )

                # ── Finalise: missing popularity evidence ───────────────
                # A finalise pass normally reuses stored scores. But a track
                # with LF=0 or LB=0 has no evidence for that provider; look it
                # up instead of skipping the album as already finalised.
                if skip_album and _mode_finalise:
                    try:
                        from services.popularity.popularity_cache_policy import (
                            popularity_sources_are_complete,
                        )

                        _missing_popularity = [
                            _t for _t in tracks
                            if not popularity_sources_are_complete(_t)
                        ]
                    except Exception:
                        _missing_popularity = []
                    if _missing_popularity:
                        skip_album = False
                        log_scan_detail(
                            f"Popularity Scan - Album \"{str(album or '').strip()}\" "
                            f"has {len(_missing_popularity)} track(s) missing a "
                            "Last.fm/ListenBrainz count — finalise will look it up"
                        )

                # ── Opt-in singles gap fill (features.run_singles_on_skipped_albums)
                #
                # "The idea behind it was that if it had scanned an album but
                # somehow missed a track it wouldn't keep skipping that track."
                #
                # The window above answers *"has this album been scanned?"* — which
                # is NOT the same question as *"did every track get a verdict?"*.
                # A track the earlier pass never reached (its worker abandoned on
                # the per-album budget, a track added to the album afterwards, a
                # detection that ERRORED and so stamped no timestamp) leaves the
                # album looking finished, so ``was_album_scanned`` skips it again on
                # every pass and the gap is never filled.
                #
                # Only the tracks WITHOUT a verdict do any work — the rest answer
                # ``singles_detection_is_fresh`` and return "(cached)" at 0.0s — so
                # the cost is one assessment per genuinely-missed track, ONCE: the
                # verdict is then cached for its TTL and the window takes over again.
                #
                # Deliberately does NOT set ``force_metadata_for_this_album``: this
                # fills the singles verdict, it does not re-run the metadata pass.
                if skip_album:
                    _unassessed = _singles_gap_fill(
                        tracks=tracks,
                        runs_singles=_runs_singles,
                        enabled=bool(get_feature("run_singles_on_skipped_albums", False)),
                    )
                    if _unassessed:
                        skip_album = False
                        log_scan_detail(
                            f"Popularity Scan - Album \"{str(album or '').strip()}\" has "
                            f"{len(_unassessed)} of {len(tracks or [])} track(s) with no "
                            "singles verdict — running it instead of skipping "
                            "(Run Singles Detection on Skipped Albums)"
                        )

            # ── Starless self-heal ─────────────────────────────────────────────
            # An album whose tracks are scored but NONE have stars is the
            # signature of a run interrupted BEFORE the deferred artist-level star
            # flush (``_flush_artist_star_ratings`` runs at the ARTIST boundary,
            # not per album). The next non-forced scan must NOT skip it as "no
            # changes detected" — that leaves its stars NULL forever. Forcing it
            # through here reuses the stored scores (no re-scoring, no metadata
            # re-run — deliberately does NOT set ``force_metadata_for_this_album``)
            # so ``_post_album_stars`` finally assigns them.
            #
            # Metadata-only passes never rate, so they must keep skipping these
            # albums (else the completeness override would re-run them forever).
            if skip_album and not options.get("metadata_only") and _album_scored_but_never_rated(tracks):
                skip_album = False
                log_scan_detail(
                    f"Popularity Scan - Album \"{str(album or '').strip()}\" scored but never rated "
                    "(no stars) — running it to assign them"
                )

            # A PROVISIONALLY-rated album (phase 1 ran, the artist-boundary
            # reconcile never did — an interrupted artist) must also be re-run, or
            # its provisional stars would be skipped forever. Same shape as the heal
            # above: reuse the stored scores, do NOT force a metadata re-run.
            if skip_album and not options.get("metadata_only") and _album_needs_star_reconcile(tracks):
                skip_album = False
                log_scan_detail(
                    f"Popularity Scan - Album \"{str(album or '').strip()}\" has provisional stars "
                    "(artist not reconciled) — running it to finalise ratings"
                )

            # ⭐ FILES CHANGED OUTSIDE POPULARR MUST NOT BE SKIPPED.
            #
            # The DB can look complete while a file was edited or replaced by an
            # external tagger. Compare the newest file mtime with the newest DB
            # stamp for this album: a newer file means the DB has not seen it, so
            # the ordinary "recently scanned" skip would leave that edit
            # unimported until the window elapsed. Only runs for an album that
            # would otherwise be skipped, and fails OPEN (a stat failure keeps
            # the normal skip).
            if skip_album and not options.get("popularity_only"):
                try:
                    from services.metadata.album_freshness_service import (
                        album_files_changed_since_scan,
                    )

                    _files_changed, _freshness = album_files_changed_since_scan(
                        tracks, artist=artist, album=album
                    )
                except Exception:
                    _files_changed, _freshness = False, {}
                if _files_changed:
                    skip_album = False
                    force_metadata_for_this_album = True
                    log_unified(
                        "Popularity Scan - Album files changed since the last "
                        f"scan ({_freshness.get('reason')}) — re-running "
                        f"\"{str(album or '').strip()}\""
                    )

            if (
                skip_album
                and options.get("metadata_only")
                and not force
                and not album_filter
                and not options.get("finalise_only")
                and not _track_scoped
                and _provider_refresh_due(tracks, options)
            ):
                skip_album = False
                _provider_refresh_only = True
                log_unified(
                    f"Popularity Scan - Album \"{str(album or '').strip()}\" metadata "
                    "is inside its window; refreshing due provider genres/covers only"
                )

            if skip_album:
                skipped_albums += 1
                continue

            # ⭐ PARK, DON'T SLEEP. While the MusicBrainz breaker is open every
            # request is discarded; processing this album now would leave it
            # incomplete. Park it in the durable retry queue and move on so the
            # rest of the library can still make progress.
            #
            # A missing-ListenBrainz pass does not touch MusicBrainz for the
            # due lookup (ListenBrainz is a different provider), so an open MB
            # breaker must not park these albums.
            if not options.get("missing_lb_only"):
                try:
                    if not _wait_for_musicbrainz(
                        artist=artist,
                        album=album,
                        should_stop=_should_stop_scan,
                        options=options,
                    ):
                        return _abort_scan_for_stop(artist)
                except _AlbumParkedForMusicBrainz:
                    skipped_albums += 1
                    parked_albums += 1
                    continue

            # -------------------------------------------------------------
            # Load-time snapshot of every track row.
            #
            # Taken HERE — before annotation repair and
            # ``prepare_tracks_for_album``, both of which rewrite the loaded
            # dicts IN PLACE. ``track_stage`` diffs its result against this
            # copy and persists ONLY the columns that changed, so:
            #
            #   * an edit saved on the album page while this scan runs is no
            #     longer overwritten by the scan's stale copy of the row;
            #   * the freeze flag set out-of-band below is no longer reset;
            #   * the in-place cleanups (cover-wording title strip, annotation
            #     repair) still differ from the snapshot, so they ARE saved;
            #   * ``tag_changed`` compares against what the row really held.
            #
            # ``_previous_genres`` is the same moment's genres, handed to
            # ``sync_album_file_tags`` as the baseline for "did this track's
            # genres change this pass" — by the time it runs, the track stage
            # has already rewritten ``genres`` in the DB.
            # -------------------------------------------------------------
            _db_snapshots: dict[str, dict[str, Any]] = {
                str(_t.get("id")): dict(_t)
                for _t in (tracks or [])
                if isinstance(_t, dict) and _t.get("id") is not None
            }
            options["_db_snapshots"] = _db_snapshots
            _previous_genres: dict[str, Any] = {
                _tid: _snap.get("genres") for _tid, _snap in _db_snapshots.items()
            }

            # -------------------------------------------------------------
            # Annotation repair.
            #
            # Collapses duplicated annotations in this album's name and track
            # titles before anything else touches them, so the rest of the
            # iteration - enrichment, track processing, and the
            # sync_album_file_tags() call further down - all operate on the
            # corrected values and propagate them out to the audio file tags
            # on this same pass.
            #
            # Skipped for popularity-only and singles passes, which write no
            # metadata. Disable with features.repair_album_annotations.
            # -------------------------------------------------------------
            if not _mode_pop and not _mode_singles and not _track_scoped and not _provider_refresh_only:
                try:
                    _repair = repair_album_annotations(artist, album, tracks)
                    if _repair.get("album_repaired"):
                        # Adopt the corrected name for the remainder of this
                        # album iteration. Every subsequent DB query in this
                        # loop filters on `album`, so this MUST be reassigned
                        # or those queries will look for the old, now
                        # non-existent name.
                        album = str(_repair.get("album") or album)
                        album_row["album"] = album
                except Exception as exc:
                    logger.warning(
                        "Album annotation repair failed",
                        artist=artist, album=album, error=str(exc),
                    )

            progress = 5 + int((album_index / total_albums) * 90)
            current_item = f"{artist} - {album}"

            _progress_cb = options.get("progress_callback")
            if callable(_progress_cb):
                try:
                    _progress_cb(album_index, total_albums, current_item)
                except Exception as exc:
                    logger.debug("progress_callback failed", error=str(exc))

            if effective_stop_file and artist and artist != last_checkpoint_artist:
                try:
                    _row_scan_type = "full_scan" if effective_stop_file == get_scan_progress_path("full_scan") else "popularity_scan"
                    # PERCENTAGE OWNERSHIP: when the row is ``full_scan`` the OUTER
                    # orchestrator owns percent_complete — it reports progress across
                    # ALL artists (0-100), whereas ``progress`` here is only this
                    # artist's album fraction on a 5-95 scale.  Writing it to the
                    # shared row made the bar drop back to ~5% at every new artist,
                    # which is the reported "doesn't properly detail where the scan
                    # is".  The checkpoint exists to record WHERE we are (artist +
                    # item) for resume/display, so on the full_scan row it updates
                    # only those.
                    if _row_scan_type == "full_scan":
                        _extra = {
                            "status": "running",
                            "current_item": current_item,
                        }
                    else:
                        _extra = {
                            "status": "running",
                            "percent_complete": progress,
                            "current_item": current_item,
                            "current_stage": "Albums",
                            "processed_items": album_index,
                            "total_items": total_albums,
                        }
                    write_progress_with_current_artist(
                        effective_stop_file, _row_scan_type, True,
                        current_artist=artist,
                        extra=_extra,
                    )
                    if not artist_filter and not album_filter:
                        save_artist_scan_checkpoint(artist, effective_stop_file)
                    # A NEW artist being entered means the previous artist
                    # finished all of its albums, so drop its album point. The
                    # resumed artist keeps its saved point (keep_artist) so an
                    # interruption before the next album completes still
                    # resumes from the same place.
                    try:
                        clear_album_scan_checkpoint(
                            effective_stop_file, keep_artist=artist
                        )
                    except Exception as _cp_exc:
                        logger.debug(
                            "Album checkpoint artist rollover failed",
                            error=str(_cp_exc),
                        )
                    last_checkpoint_artist = artist
                except Exception as exc:
                    logger.debug("Progress checkpoint write failed", error=str(exc))

            if artist and artist not in artist_lf_context_cache and not _is_comp_artist(artist):
                try:
                    artist_lf_context_cache[artist] = get_artist_lastfm_context(artist, None, None)
                except Exception as exc:
                    logger.debug("Last.fm context fetch failed", artist=artist, error=str(exc))
                    artist_lf_context_cache[artist] = {"mean": 0, "stdev": 0, "total": 0, "values": []}

            artist_lf_context = artist_lf_context_cache.get(artist) or {}

            update(stage="album", progress=progress, message=f"Preparing {current_item}", current_item=current_item, processed=album_index, total_items=total_albums)

            try:
                album_context, track_contexts = prepare_tracks_for_album(
                    artist=artist,
                    album=album,
                    tracks=tracks,
                    album_artist=album_row.get("album_artist"),
                    spotify_album_type=album_row.get("spotify_album_type"),
                    musicbrainz_album_type=album_row.get("musicbrainz_album_type"),
                )
                stat_eligible_tracks = get_stat_eligible_tracks(track_contexts)
            except Exception as exc:
                logger.warning("Album prep failed", artist=artist, album=album, error=str(exc))
                log_unified(f"[POPULARITY] Album '{str(artist or '').strip()} - {str(album or '').strip()}' skipped (prep error: {exc})")
                record_scan(scan_type, "failed", message=f"Album prep failed: {exc}", artist=artist, album=album)
                albums_processed += 1
                continue

            _album_fully_scanned = False
            try:
                if not _provider_refresh_only:
                    record_scan(scan_type, "started", message=f"{scan_type} scan: {artist} - {album}", artist=artist, album=album)

                options["metadata_completion"] = bool(force_metadata_for_this_album)
                _full_pass = bool(force_metadata_for_this_album) or not (
                    _mode_meta or _mode_pop or _mode_singles
                    or options.get("singles_detection_only")
                )
                if _full_pass:
                    options["defer_full_enrichment"] = True

                # ⭐ ONLY THE TRACKS THIS PASS CAN CHANGE.
                #
                # A non-forced pass on a non-skipped album used to enrich the
                # album (MusicBrainz waits included) and run a track job for
                # EVERY track even when a single track had a gap — the reported
                # Ad Infinitum — Abyss pass: 10 tracks "Preserved · popularity
                # frozen", 1 checked, yet it waited on the breaker and queued
                # the tag write for all 11 files. ``_due_track_ids`` names the
                # tracks that actually need work; the rest are carried as
                # stored context (``_context_only``), exactly like a
                # track-scoped scan.
                #
                # Only a STRICT, non-empty subset is used: an empty set means
                # the album is here for an album-level reason (star heals,
                # genre cleanup, files changed), which needs the full pass.
                _due_track_ids: set[str] | None = None
                _due_needs_metadata = True
                _album_level_force = bool(
                    _genre_cleanup_changed
                    or _album_scored_but_never_rated(tracks)
                    or _album_needs_star_reconcile(tracks)
                )
                _missing_lb_only = bool(options.get("missing_lb_only"))
                if _missing_lb_only and not force and not _track_scoped and not album_filter:
                    # ⭐ A missing-ListenBrainz pass is a LOOKUP pass ONLY: the
                    # tracks without an LB answer run, the rest of the album is
                    # stored context, and the album is NOT re-enriched — no
                    # MusicBrainz breaker wait, no album metadata refresh (the
                    # reported scan waited on the breaker and re-ran every track
                    # for an album whose only gap was one ListenBrainz count).
                    _lb_due = album_due_track_ids(tracks, options=options)
                    if _lb_due:
                        _due_track_ids = set(_lb_due)
                        _due_needs_metadata = False
                        log_scan_detail(
                            f"[POPULARITY] Missing-LB scan: {len(_due_track_ids)} of "
                            f"{len(tracks or [])} track(s) of '{artist} - {album}' "
                            "need a ListenBrainz lookup"
                        )
                elif (
                    not force
                    and not _track_scoped
                    and not _provider_refresh_only
                    and not album_filter
                    and not _mode_finalise
                    and not _album_level_force
                ):
                    try:
                        _due_list = album_due_track_ids(tracks, options=options)
                    except Exception as exc:
                        logger.debug(
                            "Scan plan failed — scanning the whole album",
                            artist=artist, album=album, error=str(exc),
                        )
                        _due_list = []
                    _all_track_ids = {
                        str(t.get("id") or "").strip()
                        for t in (tracks or [])
                        if str(t.get("id") or "").strip()
                    }
                    if 0 < len(_due_list) < len(_all_track_ids):
                        _due_track_ids = set(_due_list)
                        _bound = _album_is_release_bound(tracks)
                        _due_needs_metadata = bool(force_metadata_for_this_album) or any(
                            _track_metadata_gap(
                                t,
                                album_is_bound=_bound,
                                require_all_genre_sources=_mode_genres,
                            )
                            for t in (tracks or [])
                            if str(t.get("id") or "").strip() in _due_track_ids
                        )
                        log_scan_detail(
                            f"[POPULARITY] Scan plan: {len(_due_track_ids)} of "
                            f"{len(_all_track_ids)} track(s) of '{artist} - {album}' "
                            "need this pass — the rest are fresh"
                        )

                if (
                    _track_scoped
                    or _provider_refresh_only
                    or (_due_track_ids is not None and not _due_needs_metadata)
                ):
                    # Stored album identity only: a track-scoped scan must not
                    # re-persist sibling rows, and a provider-refresh-only pass
                    # must skip metadata updates while still doing due genres/covers.
                    _stored_album_type = str(
                        album_row.get("musicbrainz_album_type")
                        or album_row.get("spotify_album_type")
                        or ""
                    ).strip()
                    album_result = {
                        "detected_album_type": _stored_album_type,
                        "album_context": {},
                    }
                    log_scan_detail(
                        f"[POPULARITY] "
                        f"{'Track-scoped' if _track_scoped else ('Scan-plan' if _due_track_ids is not None and not _due_needs_metadata else 'Provider-refresh-only')}: "
                        f"using stored album identity for '{artist} - {album}' (no album enrichment)"
                    )
                else:
                    log_scan_detail(f"[POPULARITY] Enriching album: {artist} - {album}")

                    _album_wait_stopped = False
                    _album_attempts = 0
                    while True:
                        if not _wait_for_musicbrainz(
                            artist=artist,
                            album=album,
                            should_stop=_should_stop_scan,
                            options=options,
                        ):
                            _album_wait_stopped = True
                            break

                        album_result = _bounded_album_phase(
                            enrich_album,
                            album_row=album_row,
                            album_context=album_context,
                            stat_eligible_tracks=stat_eligible_tracks,
                            options=options,
                            section="enrich_album",
                            log_context={"artist": artist, "album": album},
                            seconds=_album_budget,
                        ) or {}

                        _album_abandoned, _album_abandon_reason = _album_phase_was_abandoned(
                            album_result
                        )
                        if not _album_abandoned:
                            break
                        _album_attempts += 1

                        # COMPLETENESS BEFORE MOVING ON. A phase that hit its
                        # wall-clock budget (typically while waiting on the
                        # MusicBrainz breaker) is retried for THIS SAME ALBUM
                        # instead of skipping it and leaving holes for another
                        # full scan. A scan attempts to complete even if it has
                        # to wait — it is never parked for a later retry.
                        log_unified(
                            f"[POPULARITY] Album '{artist} - {album}' did not complete "
                            f"({_album_abandon_reason}) — waiting and retrying the same album"
                        )
                        if _should_stop_scan():
                            _album_wait_stopped = True
                            break
                        # Let the abandoned worker (cancel already requested by the
                        # budget) unwind and release the per-album guard before
                        # retrying. Without this wait the retry bounces straight
                        # off the guard and used to look like a completed phase.
                        try:
                            from services.scanning.abandoned_workers import (
                                ABANDONED_MAX_WAIT_SECONDS,
                                drain_abandoned_workers,
                            )

                            # wait_for_zero is explicit: max_live=0 alone means
                            # "cap disabled — never wait", which made this retry
                            # bounce off the in-progress album guard instantly
                            # and spin thousands of times per second.
                            drain_abandoned_workers(
                                _abandoned_album_workers,
                                0,
                                0,
                                wait_for_zero=True,
                                grace_seconds=ABANDONED_MAX_WAIT_SECONDS,
                                label="[SCAN]",
                            )
                        except Exception as _drain_exc:
                            logger.debug(
                                "Album retry drain failed",
                                artist=artist,
                                album=album,
                                error=str(_drain_exc),
                            )
                        if _album_attempts >= _ALBUM_ENRICH_MAX_ATTEMPTS:
                            # ⚠️ KEEP RETRYING — DO NOT PARK THE ALBUM. Parking it
                            # made an album scan report "0 tracks processed" after
                            # a transient provider outage. The loop below retries
                            # the same album until the phase completes.
                            log_unified(
                                f"[POPULARITY] Album '{artist} - {album}' still did not "
                                f"complete after {_album_attempts} attempt(s) "
                                f"({_album_abandon_reason}) — continuing to retry"
                            )

                    if _album_wait_stopped:
                        return _abort_scan_for_stop(artist)

                    log_scan_detail(f"[POPULARITY] Album enriched: {artist} - {album} (type={album_result.get('detected_album_type')})")

                # Re-derive live-album context and per-track exclude_from_stats now
                # that the detected album type is known.
                _refresh_album_live_context(
                    album,
                    album_context,
                    track_contexts,
                    str((album_result or {}).get("detected_album_type") or ""),
                )

                track_dicts = [tc["track"] for tc in track_contexts if tc.get("track")]

                # -------------------------------------------------------------
                # Per-artist prefetch: popularity cache, Discogs artist id,
                # release cache, and missing-release tracklists.
                # -------------------------------------------------------------
                # ⚠️ Reset on ARTIST change, BEFORE the guard below can skip it.
                #
                # The block underneath is skipped for a compilation artist (there
                # is no "Various Artists" catalogue to prefetch), and the reset
                # used to live INSIDE it — so moving from a normal artist to a
                # compilation left the PREVIOUS artist's entries in place. Those
                # entries are keyed by normalised title, so any compilation track
                # whose title collided with one of them was answered from another
                # artist's numbers and never looked up. A compilation is exactly
                # where that collision is most likely: it carries the well-known
                # titles.
                if artist and artist != last_prefetch_artist:
                    prefetched_popularity = {}

                if artist and artist != last_prefetch_artist and not _is_compilation_artist:
                    last_prefetch_artist = artist
                    prefetched_popularity = {}
                    _prefetch_state: dict[str, Any] = {"prefetched_popularity": {}}

                    # ⭐ An ALBUM-scoped scan only needs popularity for this
                    # album. The rest of this prefetch is ARTIST-level work
                    # (similar artists, biography/country/image/line-up,
                    # Discogs discography, missing-release tracklists) that one
                    # album cannot change — and it can burn the whole
                    # prefetch budget on every single-album scan.
                    _album_scoped_scan = bool(options.get("album_filter"))

                    def _prefetch_artist_work() -> None:
                        if not _singles_pass:
                            if _track_scoped:
                                _prefetch_tracks = [
                                    _t
                                    for _t in (artist_all_tracks.get(artist) or track_dicts)
                                    if str(_t.get("id") or "").strip() == _track_scan_id
                                ]
                            elif _album_scoped_scan:
                                _prefetch_tracks = track_dicts
                            else:
                                _prefetch_tracks = (
                                    artist_all_tracks.get(artist) or track_dicts
                                )
                            try:
                                _prefetch_state["prefetched_popularity"] = prefetch_artist_popularity(
                                    artist=artist,
                                    tracks=_prefetch_tracks,
                                    force=_stage_is_forced(options, "force_popularity_scoring"),
                                    cache_full_catalogue=True,
                                )
                            except Exception as exc:
                                logger.warning("Popularity cache prefetch failed", artist=artist, error=str(exc))

                        if not _singles_pass and not _album_scoped_scan:
                            try:
                                # Artist-level similar-artists refresh: the
                                # per-album path is DB-READ-ONLY from here on
                                # (the old per-album fetch re-fired the network
                                # for every album whenever the cached list was
                                # EMPTY — an artist with no similar artists paid
                                # Last.fm + MB-id + ListenBrainz per album,
                                # forever). Checked empties are remembered for
                                # 90 days; failures retry once per ARTIST pass.
                                from services.popularity.stages.album_stage import (
                                    refresh_similar_artists,
                                )
                                refresh_similar_artists(artist, options)
                            except Exception as exc:
                                logger.warning("Similar-artists prefetch failed", artist=artist, error=str(exc))

                            try:
                                # Artist-level biography/country/image/line-up
                                # refresh: the per-album path is DB-READ-ONLY from
                                # here on (_read_artist_metadata).  The old
                                # per-album fetch re-ran the DB read + "already
                                # cached" checks for EVERY album of the artist —
                                # the cached values are artist-level, so one check
                                # per artist pass is enough.  Cached values are
                                # used verbatim; failures retry once per artist.
                                from services.popularity.stages.album_stage import (
                                    _fetch_artist_metadata,
                                )
                                _fetch_artist_metadata(artist)
                            except Exception as exc:
                                logger.warning("Artist-metadata prefetch failed", artist=artist, error=str(exc))

                        # Release cache prefetch is needed by single detection
                        # on BOTH full and album-scoped scans. It is only two
                        # MusicBrainz release-group searches plus one Discogs
                        # artist-releases call per artist (cached for
                        # prefetch_cache_days), far cheaper than per-track
                        # provider searches when a single album is scanned.
                        if not _album_scoped_scan or _runs_singles:
                            try:
                                _discogs_id = ""
                                for _t in artist_all_tracks.get(artist) or track_dicts:
                                    _discogs_id = str(_t.get("discogs_artist_id") or "").strip()
                                    if _discogs_id:
                                        break
                                if not _discogs_id:
                                    try:
                                        _tok = ((get_config().get("api_integrations") or {}).get("discogs") or {}).get("token") or ""
                                        if _tok and _tok.lower() not in ("your_discogs_token", "your_token", "placeholder"):
                                            # The artist's OWN album titles, already in
                                            # memory: they are what tells two same-named
                                            # Discogs artists apart, so the lookup picks
                                            # the one with these albums instead of
                                            # whichever Discogs ranks first.
                                            _artist_albums = [
                                                str(_t.get("album") or "").strip()
                                                for _t in (artist_all_tracks.get(artist) or track_dicts)
                                                if str(_t.get("album") or "").strip()
                                            ]
                                            _discogs_id = str(
                                                DiscogsClient(token=_tok).get_artist_id(
                                                    artist, albums=_artist_albums
                                                ) or ""
                                            ).strip()
                                    except Exception as exc:
                                        logger.debug("Discogs artist id resolution failed", artist=artist, error=str(exc))

                                _release_cache_rows = prefetch_artist_releases(
                                    artist, _discogs_id
                                )
                                _prefetch_state["release_rows"] = _release_cache_rows
                            except Exception as exc:
                                logger.warning("Release cache prefetch failed", artist=artist, error=str(exc))

                        if _album_scoped_scan:
                            # Nothing below is album-scoped: similar artists,
                            # artist bio/metadata and missing-release
                            # tracklists are all artist-level.
                            return

                        if not _is_compilation_artist and not _singles_pass:
                            try:
                                refresh_missing_releases_for_artist(artist)
                                populate_missing_release_tracklists(artist, limit=3)
                            except Exception as exc:
                                logger.debug("Missing-releases refresh failed", artist=artist, error=str(exc))

                    log_scan_detail(f"[POPULARITY] Prefetching popularity + release data for '{artist}'")
                    _prefetch_start = time.monotonic()
                    _prefetch_report = _bounded_call_report(
                        _prefetch_artist_work,
                        section="artist_prefetch",
                        log_context={"artist": artist},
                        seconds=_prefetch_budget,
                        label=artist,
                    )
                    if isinstance(_prefetch_report, dict) and _prefetch_report.get("abandoned"):
                        log_unified(f"[POPULARITY] Prefetch for '{artist}' abandoned ({_prefetch_report.get('reason')}) — continuing with partial data")

                    _prefetch_elapsed = time.monotonic() - _prefetch_start
                    prefetched_popularity = _prefetch_state["prefetched_popularity"]
                    # The single-title caches were loaded BEFORE the prefetch
                    # above. If the release cache just gained rows, refresh them
                    # so the current album's single detection sees the new
                    # titles instead of paying per-track provider searches.
                    _release_rows = _prefetch_state.get("release_rows") or {}
                    if isinstance(_release_rows, dict) and any(
                        int(_release_rows.get(_src) or 0) > 0
                        for _src in ("musicbrainz", "discogs")
                    ):
                        if artist and not _is_compilation_artist:
                            artist_mb_singles_cache[artist] = _load_mb_single_titles(artist)
                            mb_cached_singles = artist_mb_singles_cache.get(artist) or set()
                            try:
                                artist_mb_singles_complete[artist] = artist_release_cache_is_fresh(
                                    artist, "musicbrainz"
                                )
                            except Exception:
                                artist_mb_singles_complete[artist] = False
                            mb_singles_complete = bool(
                                artist_mb_singles_complete.get(artist, False)
                            )
                            artist_mb_promo_cache[artist] = _load_mb_promo_titles(artist)
                            mb_cached_promos = artist_mb_promo_cache.get(artist) or set()
                            artist_discogs_singles_cache[artist] = _load_discogs_single_titles(artist)
                            discogs_cached_singles = artist_discogs_singles_cache.get(artist) or set()
                            artist_discogs_promo_cache[artist] = _load_discogs_promo_titles(artist)
                            discogs_cached_promos = artist_discogs_promo_cache.get(artist) or set()
                    log_scan_detail(f"[POPULARITY] Prefetch complete for '{artist}' in {_prefetch_elapsed:.1f}s ({len(prefetched_popularity or {})} tracks pre-loaded)")

                # -------------------------------------------------------------
                # ⭐ ONE RELEASE PULL PER ALBUM.
                #
                # The album's own release is the authority for every track's
                # recording/release-track identity and for writers, genres and
                # ISRCs. It is fetched ONCE here and the same snapshot is handed to
                # the tracklist pass and the batch builder, so neither re-requests
                # the release and the track stage does not fall back to a per-track
                # recording SEARCH for rows the album already identified.
                #
                # A release fetch is skipped when it cannot help:
                #   * popularity-only: identity from the DB is enough for LB counts;
                #   * singles detection only: it never resolves track metadata;
                #   * every row already has recording + release-track id + work id +
                #     genres: nothing to learn.
                # The per-track search remains for rows that do not map (album not
                # in MusicBrainz, ambiguous edition, duplicate titles, bonus tracks).
                # -------------------------------------------------------------
                _release_identity_incomplete = _album_release_identity_incomplete(
                    track_dicts
                )
                _allow_release_network = (
                    not options.get("popularity_only")
                    and not options.get("singles_detection_only")
                    and _release_identity_incomplete
                )
                try:
                    from api_clients.musicbrainz_http import (
                        circuit_drop_count as _mb_drops_now,
                        circuit_remaining_seconds as _mb_remaining_now,
                    )

                    _release_drops_before = int(_mb_drops_now() or 0)
                except Exception:
                    _mb_drops_now = lambda: 0  # type: ignore[assignment]
                    _mb_remaining_now = lambda: 0.0  # type: ignore[assignment]
                    _release_drops_before = 0
                if not _wait_for_musicbrainz(
                    artist=artist,
                    album=album,
                    should_stop=_should_stop_scan,
                    options=options,
                ):
                    return _abort_scan_for_stop(artist)
                try:
                    _album_snapshot = build_album_release_snapshot(
                        artist,
                        album,
                        track_dicts,
                        allow_network=_allow_release_network,
                    )
                except Exception as _snapshot_exc:
                    # A metadata optimisation must never abort an album: fall back
                    # to the previous behaviour (tracklist fetch + per-track
                    # search) by passing no snapshot.
                    logger.debug(
                        "Album release snapshot failed — using per-track fallback",
                        artist=artist,
                        album=album,
                        error=str(_snapshot_exc),
                    )
                    _album_snapshot = None

                _snapshot_source = getattr(_album_snapshot, "source", "") if _album_snapshot else ""
                _release_provider_outage = False
                try:
                    _release_provider_outage = bool(
                        int(_mb_drops_now() or 0) > _release_drops_before
                        or float(_mb_remaining_now() or 0.0) > 0.0
                    )
                except Exception:
                    _release_provider_outage = False
                options["album_release_resolved"] = bool(
                    _snapshot_source == "musicbrainz"
                )
                # A lookup that completed and found NO release is a confirmed
                # miss, not an outage: stamp it so this album stops forcing a
                # metadata pass every scan. An outage leaves the stamp unset so
                # the next scan retries.
                options["album_release_checked_empty"] = bool(
                    _allow_release_network
                    and _snapshot_source != "musicbrainz"
                    and not _release_provider_outage
                    and (
                        getattr(_album_snapshot, "release_mbid", "")
                        or any(
                            str(_t.get("musicbrainz_releasegroupid") or "").strip()
                            for _t in track_dicts
                        )
                    )
                )

                # Hand the cover pass the per-recording details the album
                # release already carried. Without this, its recording-relations
                # step fetches every track's recording again (~1 request per
                # track) for data the release lookup already returned.
                options["album_recording_details"] = (
                    getattr(_album_snapshot, "recording_details", None) or {}
                )
                # True only when the snapshot actually FETCHED the release (not
                # "stored" from the DB, not a failed fetch). track_stage uses it
                # to stamp ``release_identity_checked_at``, so the completeness
                # gate can require release-track/artist IDs without rerunning an
                # album forever for extras no release track can map.
                # (Set above, together with the confirmed-empty lookup flag.)

                # -------------------------------------------------------------
                # Album-level ListenBrainz tracklist resolution (+ cache write).
                # -------------------------------------------------------------
                if not _singles_pass:
                    try:
                        _needs_album_lb = _stage_is_forced(options, "force_popularity_scoring")
                        if not _needs_album_lb:
                            for _t in track_dicts:
                                if not _t.get("title"):
                                    continue
                                _entry = (prefetched_popularity or {}).get(normalize_for_aggregation(_t["title"])) or {}
                                # ``recording_mbid`` is demanded as well as the source
                                # marker: the popularity cache persists the source but
                                # NOT the identity, so keying off the source alone
                                # would skip this pass on every rescan and leave the
                                # album's tracks on whatever recording a title+artist
                                # SEARCH happened to pick. The pass itself costs no
                                # MusicBrainz requests once the release MBID is known
                                # (it is read from the tracks table), so paying for it
                                # every time is what keeps the identity stable.
                                if _entry.get("source") != "album_tracklist" or not _entry.get("recording_mbid"):
                                    _needs_album_lb = True
                                    break
                                # ⭐ A cached album-tracklist identity is trusted ONLY
                                # when its stored RELEASE title still corroborates
                                # the local title. Rows cached from a DIFFERENT
                                # edition of the album (an 80-track local folder
                                # against a 46-track stored release — the
                                # "Alternative 90s" positional poison) carry no
                                # corroboration, and rows written before the
                                # ``release_track_title`` column existed have none
                                # either: re-run the (cheap) pass once, which
                                # either re-persists a valid identity or drops the
                                # stale one.
                                if not _cached_identity_corroborates(_t["title"], _entry):
                                    _needs_album_lb = True
                                    break

                        if _needs_album_lb:
                            if not _wait_for_musicbrainz(
                                artist=artist,
                                album=album,
                                should_stop=_should_stop_scan,
                                options=options,
                            ):
                                return _abort_scan_for_stop(artist)
                            _clean_album = _sanitize_release_name(album)
                            try:
                                _album_lb_by_title, _album_release_mbid = get_listenbrainz_album_tracklist_with_release(
                                    artist, _clean_album, track_dicts, snapshot=_album_snapshot
                                ) or ({}, "")
                            except Exception as e:
                                logger.error(f"album-tracklist LB failed for '{artist} - {_clean_album}': {e}")
                                _album_lb_by_title, _album_release_mbid = {}, ""

                            _cache_rows: list[dict[str, Any]] = []
                            for _t in track_dicts:
                                if not _t.get("title"):
                                    continue
                                _key = normalize_for_aggregation(_t["title"])
                                # ⭐ The per-ROW alias FIRST (mirroring
                                # ``_build_album_recording_batch``): it names THIS
                                # row's recording. Reading the title key alone gave
                                # every same-titled row one version's identity —
                                # measured on "MMXX - Hypa Hypa Edition", where the
                                # release lists eight "Hypa Hypa" tracks (seven
                                # sharing the plain title) and every one of them
                                # read whichever version the loop reached LAST
                                # (186 listens, one recording).
                                _alias_key = track_identity_key(
                                    _key, _t.get("disc_number"), _t.get("track_number")
                                )
                                _row_entry = _album_lb_by_title.get(_alias_key)
                                _entry = _row_entry or _album_lb_by_title.get(_key)
                                _cur = prefetched_popularity.setdefault(_key, {})

                                # IDENTITY first, and INDEPENDENT of the listen count.
                                # ``recording_mbid``/``release_track_title`` come from
                                # the album's OWN MusicBrainz release, position and
                                # duration matched, which is the only unambiguous
                                # answer to "which recording is this track" — a
                                # title+artist search cannot separate a plainly
                                # titled version-marked track from its studio
                                # namesake. Reading them only when
                                # ``listenbrainz_listens`` was non-zero is what left
                                # the unplugged tracks on "Helden X Hymnen" holding
                                # the studio recordings.
                                if _entry and _entry.get("recording_mbid"):
                                    _cur["recording_mbid"] = _entry.get("recording_mbid")
                                    _cur["release_track_title"] = _entry.get("release_track_title") or ""
                                    if _row_entry:
                                        # Mirror the row's identity AND counts into
                                        # its OWN slot. A title-keyed slot cannot
                                        # hold one row's numbers without handing
                                        # them to every same-titled sibling — the
                                        # reported "both Oogie Boogie's Song rows
                                        # scored LB 26.3k" — and the batch builder
                                        # AND track_stage both read the alias
                                        # FIRST, so the per-row answer the
                                        # album-tracklist pass just resolved must
                                        # land here or it never reaches the track.
                                        _row = prefetched_popularity.setdefault(_alias_key, {})
                                        _row["recording_mbid"] = _entry.get("recording_mbid")
                                        _row["release_track_title"] = _entry.get("release_track_title") or ""
                                        _row["length_verified"] = bool(_entry.get("length_verified"))
                                        _row["listenbrainz_listens"] = int(_entry.get("listenbrainz_listens") or 0)
                                        _row["listenbrainz_users"] = int(_entry.get("listenbrainz_users") or 0)
                                        _row["_album_tracklist"] = True
                                        _row["source"] = "album_tracklist"
                                elif _cur.get("source") == "album_tracklist":
                                    # ⭐ The fresh pass has NO identity for this row
                                    # (its release no longer corroborates this
                                    # position — a different edition, or a
                                    # positional alias the source gate now refuses
                                    # to create). The PREVIOUS scan may still have
                                    # cached one: drop the stale identity here so
                                    # the batch and the per-track search resolve
                                    # from the track itself, and clear the source
                                    # marker so the next scan re-runs the pass
                                    # instead of trusting the stale row.
                                    _cur.pop("recording_mbid", None)
                                    _cur.pop("release_track_title", None)
                                    _cur["source"] = ""
                                    log_scan_detail(
                                        f"[scan_runner] Album-tracklist identity dropped — release no longer "
                                        f"corroborates title='{_t.get('title')}' ({artist} - {album})"
                                    )

                                if _entry and _entry.get("listenbrainz_listens"):
                                    # ⚠️ MAX, not assignment. For a compilation the
                                    # release-bound count is FRAGMENTED — ListenBrainz
                                    # reports listens per (recording, release), so
                                    # "Burn" on a soundtrack can read 577 while the
                                    # recording's GLOBAL count is ~150k. Assigning
                                    # here used to overwrite the larger, already
                                    # prefetched global with that fragment, which is
                                    # why compilation tracks scored far too low
                                    # against their true popularity. The higher of
                                    # the two wins, and the pair (listens + users)
                                    # stays from the source that won.
                                    _rel_listens = int(_entry["listenbrainz_listens"] or 0)
                                    _rel_users = int(_entry.get("listenbrainz_users") or 0)
                                    _known_listens = int(_cur.get("listenbrainz_listens") or 0)
                                    if _rel_listens >= _known_listens:
                                        _cur["listenbrainz_listens"] = _rel_listens
                                        _cur["listenbrainz_users"] = _rel_users
                                        _lb_won = "release"
                                    else:
                                        _lb_won = "recording-global"
                                    _cur["_album_tracklist"] = True
                                    _cur["source"] = "album_tracklist"
                                    # Show the ROW's own count when the per-row alias
                                    # answered: the title slot is shared by every
                                    # same-titled row, so printing it made eight
                                    # different versions log the same number.
                                    _shown_listens = (
                                        int(_row_entry.get("listenbrainz_listens") or 0)
                                        if _row_entry
                                        else int(_cur["listenbrainz_listens"] or 0)
                                    )
                                    log_scan_detail(
                                        f"[scan_runner] Album-tracklist LB match for '{_t.get('title')}' "
                                        f"({artist} - {album}): {_shown_listens} listens "
                                        f"(release={_rel_listens}, kept={_lb_won}, "
                                        f"via={'row-alias' if _row_entry else 'title'})"
                                    )
                                if _album_release_mbid:
                                    if _entry and _entry.get("recording_mbid"):
                                        _cur["_album_tracklist"] = True
                                        _cur["source"] = "album_tracklist"
                                        _cache_rows.append({
                                            "artist": artist,
                                            "title": str(_t["title"]),
                                            "lastfm_listeners": int(_cur.get("lastfm_listeners") or 0),
                                            "lastfm_playcount": int(_cur.get("lastfm_playcount") or 0),
                                            "listenbrainz_listens": int(_cur.get("listenbrainz_listens") or 0),
                                            "listenbrainz_users": int(_cur.get("listenbrainz_users") or 0),
                                            "source": "album_tracklist",
                                            # Persist the IDENTITY too (audit G3): the
                                            # runner's guard above skips the whole LB
                                            # tracklist lookup when the seeded entry
                                            # carries source + mbid, so the mapping
                                            # resolved NOW serves every later pass.
                                            "recording_mbid": str(_cur.get("recording_mbid") or "").strip() or None,
                                            # Persist WHICH release title the identity
                                            # was resolved from (migration 020): the
                                            # guard corroborates it against the LOCAL
                                            # title before trusting the row — a row
                                            # cached from a different EDITION is
                                            # re-resolved, not re-applied.
                                            "release_track_title": str(_cur.get("release_track_title") or "").strip() or None,
                                        })

                            if _cache_rows:
                                try:
                                    upsert_track_popularity_bulk(_cache_rows)
                                except Exception as exc:
                                    logger.debug("Album-tracklist cache persist failed", error=str(exc))
                    except Exception as exc:
                        logger.debug("Album-tracklist LB lookup failed", artist=artist, album=album, error=str(exc))

                album_lb_listens: list[int] = []
                for _t in track_dicts:
                    _e = (prefetched_popularity or {}).get(normalize_for_aggregation(_t.get("title") or "")) or {}
                    _tc = int(_e.get("listenbrainz_listens") or 0)
                    if _tc > 0:
                        album_lb_listens.append(_tc)

                artist_max_lf = 0
                if not _singles_pass:
                    try:
                        artist_max_lf = get_lastfm_artist_max_listeners(artist) or 0
                    except Exception as e:
                        logger.error(f"artist max LF listeners failed for '{artist}': {e}")
                        artist_max_lf = 0

                album_count = len(track_contexts)
                try:
                    if _scan_log:
                        _scan_log.album_started(
                            index=album_index,
                            total=total_albums,
                            album=f"{artist} — {album}",
                            tracks=album_count,
                            artist=artist,
                        )
                    if _scan_heartbeat:
                        _stall_artist["name"] = artist
                        _scan_heartbeat.touch()
                        _scan_heartbeat.set_activity(
                            f"{album_index}/{total_albums} albums · {artist} — {album}"
                        )
                except Exception as _event_exc:
                    logger.debug("Album start event failed", error=str(_event_exc))

                # -------------------------------------------------------------
                # MusicBrainz recording identity for this album's tracks.
                #
                # ``track_stage`` consumes this as a batch: a hit supplies the
                # recording MBID -- together with the metadata a search would have
                # fetched for it -- so the ambiguous per-track recording SEARCH is
                # skipped entirely. The map is built from the album's OWN
                # MusicBrainz release (the identity the album-tracklist pass above
                # just resolved, position and duration matched), because a
                # title+artist search cannot tell a plainly titled version-marked
                # track from its studio namesake.
                # -------------------------------------------------------------
                # Reset FIRST: if the build below raises, the previous album's
                # batch must not be offered to this album's tracks.
                options["mb_batch_metadata"] = {}
                # A track-scoped scan only needs identity for the target; the
                # batch builders otherwise search MusicBrainz for every sibling.
                _batch_track_dicts = track_dicts
                if _track_scoped:
                    _batch_track_dicts = [
                        _t for _t in track_dicts
                        if str(_t.get("id") or "").strip() == _track_scan_id
                    ]
                if not options.get("singles_detection_only"):
                    try:
                        options["mb_batch_metadata"] = _build_album_recording_batch(
                            album=album,
                            track_dicts=_batch_track_dicts,
                            prefetched_popularity=prefetched_popularity,
                            snapshot=_album_snapshot,
                        )
                        if options["mb_batch_metadata"]:
                            logger.debug(
                                "[POPULARITY] MusicBrainz recording identity from the album release",
                                artist=artist,
                                album=album,
                                tracks=len(options["mb_batch_metadata"]),
                            )
                    except Exception as exc:
                        logger.debug("MusicBrainz album recording identity failed", artist=artist, album=album, error=str(exc))

                # -------------------------------------------------------------
                # ListenBrainz recording-tag batch (populates listenbrainz_genres,
                # one of the eight sources read by the genre aggregation service).
                # -------------------------------------------------------------
                if not _singles_pass and not options.get("popularity_only"):
                    try:
                        _lb_tag_mbids: list[str] = []
                        for _tc in track_contexts:
                            _t = _tc.get("track") or {}
                            if _track_scoped and str(_t.get("id") or "").strip() != _track_scan_id:
                                continue
                            if _t.get("listenbrainz_genres"):
                                continue
                            _m = str(_t.get("recording_mbid") or _t.get("mbid") or _t.get("musicbrainz_trackid") or "").strip()
                            if _m and _m not in _lb_tag_mbids:
                                _lb_tag_mbids.append(_m)

                        for _mb_entry in (options.get("mb_batch_metadata") or {}).values():
                            _m = str((_mb_entry or {}).get("recording_mbid") or "").strip()
                            if _m and _m not in _lb_tag_mbids:
                                _lb_tag_mbids.append(_m)

                        if _lb_tag_mbids:
                            try:
                                _lb_tag_results = get_recording_tags_batch(_lb_tag_mbids) or {}
                                options["lb_recording_tags_batch"] = (
                                    _complete_lb_tag_batch_results(
                                        _lb_tag_mbids, _lb_tag_results
                                    )
                                )
                            except Exception as e:
                                logger.error(f"LB tag batch failed for '{artist} - {album}': {e}")
                                options["lb_recording_tags_batch"] = (
                                    _complete_lb_tag_batch_results(_lb_tag_mbids, {})
                                )
                    except Exception as exc:
                        logger.debug("LB tag batch failed", artist=artist, album=album, error=str(exc))

                # Singles pass: decide whether popularity is also due for a refresh.
                #
                # The finalise half of that decision now lives at the FRONT of
                # ``_singles_popularity_due``: "…only running the popularity … for
                # files that are missing the information." A stored score is reused
                # whenever ``_has_stored_popularity`` holds (track_stage), and
                # ``refresh_popularity_if_due`` would widen that to a window refresh
                # — finalise must never touch a score that exists (a track with NO
                # stored score computes regardless of this flag). Asking the two
                # scan_history questions first and throwing the answer away was
                # pure cost, so it is no longer asked.
                _pop_due = (
                    _singles_popularity_due(
                        artist=artist,
                        album=album,
                        album_is_old=_album_is_old,
                        finalise=_mode_finalise,
                    )
                    if _mode_singles
                    else False
                )

                # -------------------------------------------------------------
                # Album-authoritative release year.
                #
                # Resolved ONCE here, from every track's stored year plus the
                # album's MusicBrainz batch, and handed to each track through
                # ``album_context`` — so all tracks in the folder persist the same
                # ``year`` AND the same ``release_year``.
                #
                # Without this the enrichment stage writes whatever edition each
                # individual recording resolved to, and the UI (which groups albums
                # on (name, year), falling back to ``release_year``) renders one
                # folder as two or three separate albums.  Runs for every pass
                # that writes metadata: the singles pass touches neither column,
                # and popularity-only skips album identity entirely.
                # -------------------------------------------------------------
                if not _mode_pop and not _mode_singles and not _provider_refresh_only:
                    try:
                        _auth_original, _auth_edition = _resolve_album_authoritative_year(
                            track_dicts,
                            options.get("mb_batch_metadata"),
                        )
                        if _auth_original is not None:
                            album_context["authoritative_year"] = _auth_original
                        if _auth_edition is not None:
                            album_context["authoritative_release_year"] = _auth_edition
                        if _auth_original is not None or _auth_edition is not None:
                            logger.debug(
                                "Album release year unified",
                                artist=artist,
                                album=album,
                                original_year=_auth_original,
                                edition_year=_auth_edition,
                                track_count=len(track_dicts),
                            )
                    except Exception as exc:
                        logger.debug(
                            "Album authoritative year resolution failed",
                            artist=artist,
                            album=album,
                            error=str(exc),
                        )

                _track_jobs: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool]] = []
                # -------------------------------------------------------------
                # Answer this album's tracks from OTHER rows of the SAME recording.
                #
                # ⭐ An ISRC (and a recording MBID) identifies a PERFORMANCE, so
                # the same recording on two albums has the same ListenBrainz
                # listeners — that count is held against the recording MBID — and
                # the same Last.fm listeners, which are held against one
                # artist+title track page. Two copies therefore do not need two
                # lookups.
                #
                # They get two today, because every cache in
                # ``popularity_cache_service`` is keyed by ``(artist, title)``: a
                # different title spelling on the two albums keys two rows, and a
                # compilation credits "Various Artists" while the artist's own
                # album credits the band — and the prefetch above is skipped for
                # a compilation artist entirely.
                #
                # ⚠️ Merged into an ALBUM-SCOPED copy, never into
                # ``prefetched_popularity`` itself. That dict lives for the whole
                # ARTIST pass, and these entries are keyed by normalised title: a
                # seed taken from this album's "Song" (ISRC X) would answer the
                # NEXT album's unrelated track also called "Song" (ISRC Y).
                # ``setdefault`` so the artist-level prefetch, which is fresher
                # and artist-scoped, always wins where it has an answer.
                # -------------------------------------------------------------
                _album_prefetched = prefetched_popularity
                try:
                    from services.popularity.popularity_cache_service import (
                        get_recording_identity_popularity,
                    )

                    _sibling_entries = get_recording_identity_popularity(track_dicts)
                    if _sibling_entries:
                        _album_prefetched = dict(prefetched_popularity or {})
                        _seeded = 0
                        for _key, _entry in _sibling_entries.items():
                            if _key not in _album_prefetched:
                                _album_prefetched[_key] = _entry
                                _seeded += 1
                        if _seeded:
                            logger.debug(
                                "Seeded popularity from the same recording on other rows",
                                artist=artist,
                                album=album,
                                seeded=_seeded,
                            )
                except Exception as exc:
                    # An optimisation must never break a scan: fall back to the
                    # per-track lookup, which is what ran before this existed.
                    logger.debug(
                        "Recording-identity seeding skipped",
                        artist=artist, album=album, error=str(exc),
                    )
                    _album_prefetched = prefetched_popularity

                _album_popularity_override = None
                try:
                    from services.popularity.popularity_stats_service import (
                        calculate_album_stats as _calculate_album_stats_once,
                    )

                    try:
                        _, _, _album_pop_values = _calculate_album_stats_once(
                            None, artist, album, track_dicts
                        )
                    except TypeError:
                        _, _, _album_pop_values = _calculate_album_stats_once(
                            None, artist, album
                        )
                    _album_popularity_override = list(_album_pop_values or [])
                except Exception as _album_stats_exc:
                    logger.debug(
                        "Album popularity stats pre-load failed",
                        artist=artist,
                        album=album,
                        error=str(_album_stats_exc),
                    )

                _skipped_non_target = 0
                for track_context in track_contexts:
                    if _track_scoped:
                        _ctx_track_id = str(
                            (track_context.get("track") or {}).get("id") or ""
                        ).strip()
                        if _ctx_track_id != _track_scan_id:
                            _skipped_non_target += 1
                            continue
                    elif _due_track_ids is not None:
                        # The scan plan: this album ran because SOME tracks are
                        # due; the rest are fresh and are carried as stored
                        # context (see ``_context_only`` below) instead of
                        # getting a track job.
                        _ctx_track_id = str(
                            (track_context.get("track") or {}).get("id") or ""
                        ).strip()
                        if _ctx_track_id not in _due_track_ids:
                            _skipped_non_target += 1
                            continue

                    prepared_track = apply_context_fields_to_track(track_context)
                    _frozen = False

                    if not _stage_is_forced(options, "force_popularity_scoring") and should_freeze_track(prepared_track):
                        _frozen = True
                        logger.debug("Freezing mature track", track=prepared_track.get("title", "?"), existing_score=prepared_track.get("final_score", 0))
                        if not prepared_track.get("popularity_frozen"):
                            try:
                                with db_session() as session:
                                    session.execute(
                                        text(
                                            "UPDATE tracks SET popularity_frozen = TRUE, popularity_frozen_at = CURRENT_TIMESTAMP "
                                            "WHERE CAST(id AS TEXT) = :id AND COALESCE(popularity_frozen, FALSE) = FALSE"
                                        ),
                                        {"id": str(prepared_track.get("id"))},
                                    )
                                # Mirror the write in memory. Otherwise the track
                                # stage persisted the row's stale FALSE straight
                                # back over it (full-row write) and every scan
                                # re-froze the same tracks. With the snapshot diff
                                # the column is unchanged and not written at all;
                                # this keeps the old full-row path correct too.
                                prepared_track["popularity_frozen"] = True
                            except Exception as exc:
                                logger.debug("Could not persist freeze flag", track_id=prepared_track.get("id"), error=str(exc))

                    _track_options = dict(options)
                    _track_options["_deferred_persist"] = _deferred_persist
                    _track_options["refresh_popularity_if_due"] = _pop_due
                    if _provider_refresh_only:
                        _track_options["provider_refresh_only"] = True
                    _track_options["album_context"] = album_context
                    _track_options["album_result"] = album_result
                    _track_options["album_lb_listens"] = album_lb_listens if album_lb_listens else None
                    _track_options["album_popularity_override"] = _album_popularity_override
                    _track_options["artist_max_lf_listeners"] = artist_max_lf
                    _track_options["artist_lf_context"] = artist_lf_context
                    _track_options["album_tracks"] = track_dicts
                    _track_options["mb_cached_singles"] = mb_cached_singles
                    _track_options["mb_cached_promos"] = mb_cached_promos
                    _track_options["mb_singles_cache_complete"] = mb_singles_complete
                    _track_options["discogs_cached_singles"] = discogs_cached_singles
                    _track_options["discogs_cached_promos"] = discogs_cached_promos
                    # ⚠️ The ALBUM-SCOPED dict (see the seeding block above the
                    # loop), not the artist-level one: it carries this album's
                    # recording-identity seeds, and using the artist dict here
                    # would silently discard them.
                    _track_options["prefetched_popularity"] = _album_prefetched

                    if force_metadata_for_this_album:
                        _track_options["force_metadata"] = True
                
                    if _frozen:
                        _track_options["frozen_track"] = True
                        # Preserve existing singles metadata from DB
                        prepared_track["is_single"] = bool(track_context.get("track", {}).get("is_single"))
                        prepared_track["single_confidence"] = track_context.get("track", {}).get("single_confidence") or "low"
                        prepared_track["single_sources"] = track_context.get("track", {}).get("single_sources") or []

                    _track_jobs.append((prepared_track, track_context, _track_options, _frozen))

                if _track_scoped:
                    if _track_jobs:
                        log_unified(
                            f"[POPULARITY] Track-scoped '{album}': processing 1 track, "
                            f"{_skipped_non_target} sibling(s) used as stored context"
                        )
                    else:
                        log_unified(
                            f"[POPULARITY] Track-scoped '{album}': target track "
                            f"{_track_scan_id} not found — album skipped"
                        )
                        skipped_albums += 1
                        albums_processed += 1
                        try:
                            record_scan(
                                scan_type,
                                "failed",
                                message="Track-scoped target not found",
                                artist=artist,
                                album=album,
                            )
                        except Exception:
                            pass
                        continue
                elif _due_track_ids is not None:
                    log_unified(
                        f"[POPULARITY] '{album}': scanning {len(_track_jobs)} of "
                        f"{len(track_contexts)} track(s) — {_skipped_non_target} "
                        "fresh track(s) carried as stored context"
                    )

                # ⭐ THE BREAKER WAIT ONLY WHEN THIS PASS CAN USE MUSICBRAINZ.
                # With a subset of due tracks and none of them missing metadata
                # (a popularity/singles-only gap) there is nothing to wait for —
                # the old unconditional wait parked a whole album for up to 5
                # minutes (the reported 57 s / 118 s / 300 s waits) for lookups
                # it was not going to make.
                if (_due_track_ids is None or _due_needs_metadata) and not _wait_for_musicbrainz(
                    artist=artist,
                    album=album,
                    should_stop=_should_stop_scan,
                    options=options,
                ):
                    return _abort_scan_for_stop(artist)

                def _run_track_phase(jobs=None):
                    _jobs = jobs if jobs is not None else _track_jobs
                    return _bounded_album_phase(
                        _execute_track_jobs_safely,
                        track_jobs=_jobs,
                        max_workers=_scan_threads,
                        artist=artist,
                        album=album,
                        on_activity=(
                            _scan_heartbeat.touch
                            if _scan_heartbeat is not None
                            else None
                        ),
                        section="album_track_phase",
                        log_context={"artist": artist, "album": album},
                        # SCALE the per-album budget by the track count. A large album
                        # (a compilation with no release MBIDs, say) legitimately needs
                        # a full per-track online lookup per track; a flat 900 s cap
                        # cuts it mid-progress and the runner then discards every
                        # finished track's star rating (the reported "no-MBID albums
                        # fail at the end before finalise"). ``_album_budget`` stays the
                        # configured FLOOR, so this only ever gives slow albums room —
                        # the enrich/post-singles phases keep the base (they have their
                        # own per-artist prefetch budget).
                        seconds=_scale_album_budget(_album_budget, len(_jobs)),
                    )

                _track_results_ordered = None
                _track_wait_stopped = False
                while True:
                    _track_results_ordered = _run_track_phase()

                    if _track_phase_is_incomplete(_track_results_ordered):
                        _track_reason = (
                            str(_track_results_ordered.get("reason") or "did not complete")
                            if isinstance(_track_results_ordered, dict)
                            else "did not complete"
                        )
                        if _should_stop_scan():
                            _track_wait_stopped = True
                            break
                        log_unified(
                            f"[POPULARITY] Album '{artist} - {album}' track phase did not "
                            f"complete ({_track_reason}) — waiting and retrying the same album"
                        )
                        if not _wait_for_musicbrainz(
                            artist=artist,
                            album=album,
                            should_stop=_should_stop_scan,
                            options=options,
                        ):
                            _track_wait_stopped = True
                            break
                        continue

                    # ⭐ RETRY ONLY THE TRACKS THAT DROPPED, UNTIL NONE ARE LEFT.
                    # Re-running a 95-track VA album after any drop doubled a
                    # nine-minute phase for a handful of affected tracks. The
                    # per-thread marker identifies exactly which ones; the others
                    # keep their first-pass results. A retry that hits the breaker
                    # again leaves the flag set, so keep retrying those tracks —
                    # a scan attempts to complete rather than discarding them.
                    _retry_incomplete = False
                    while True:
                        _dropped_indices = [
                            i
                            for i, result in enumerate(_track_results_ordered)
                            if isinstance(result, dict)
                            and result.get("_mb_outage_dropped")
                        ]
                        if not _dropped_indices:
                            break
                        log_unified(
                            "[SCAN] MusicBrainz dropped requests on "
                            f"{len(_dropped_indices)} track(s) — waiting and "
                            "retrying only those"
                        )
                        if not _wait_for_musicbrainz(
                            artist=artist,
                            album=album,
                            should_stop=_should_stop_scan,
                            options=options,
                        ):
                            _track_wait_stopped = True
                            break
                        _retry_jobs = [
                            _track_jobs[index] for index in _dropped_indices
                        ]
                        _retry_results = _run_track_phase(_retry_jobs)
                        if _track_phase_is_incomplete(_retry_results):
                            log_unified(
                                f"[POPULARITY] Album '{artist} - {album}' dropped-track "
                                "retry did not complete — retrying the album track phase"
                            )
                            _retry_incomplete = True
                            break
                        _track_results_ordered = _merge_retry_track_results(
                            _track_results_ordered,
                            _retry_results,
                            _dropped_indices,
                        )
                        if _should_stop_scan():
                            _track_wait_stopped = True
                            break

                    if _track_wait_stopped:
                        break
                    if _retry_incomplete:
                        continue
                    break

                if _track_wait_stopped:
                    return _abort_scan_for_stop(artist)

                try:
                    _deferred_payloads = _dedupe_track_payloads(_deferred_persist.drain())
                    if _deferred_payloads:
                        if _scan_log:
                            _scan_log.log_event(
                                "saving.started",
                                f"Saving results for '{album}' — "
                                f"{len(_deferred_payloads)} track(s)…",
                                count=len(_deferred_payloads),
                            )
                        # ⚠️ The return value is CHECKED. It was discarded, so a
                        # wholly refused batch (e.g. a JSONB genre column rejecting
                        # a CSV string) was indistinguishable from success — the
                        # scan carried on and the album simply had no rows.
                        if not upsert_tracks_bulk(_deferred_payloads):
                            logger.warning(
                                "Bulk track persist reported FAILURES — some rows were "
                                "refused by the database",
                                artist=artist, album=album, count=len(_deferred_payloads),
                            )
                            if _scan_log:
                                _scan_log.log_event(
                                    "saving.failed",
                                    f"Results NOT fully saved for {album} — database refused rows.",
                                    level="warn",
                                    count=len(_deferred_payloads),
                                )
                        else:
                            logger.debug("Bulk-persisted track(s)", count=len(_deferred_payloads), artist=artist, album=album)
                            if _scan_log:
                                _scan_log.log_event(
                                    "saving.completed",
                                    f"Results saved: {len(_deferred_payloads)} track(s) "
                                    f"for '{album}'",
                                    count=len(_deferred_payloads),
                                )
                except Exception as exc:
                    logger.warning("Bulk track persist failed", artist=artist, album=album, error=str(exc))
                    try:
                        if _scan_log:
                            _scan_log.log_event(
                                "saving.failed",
                                f"Results NOT saved for {album} — database error.",
                                level="warn",
                                error=str(exc),
                            )
                    except Exception:
                        pass
                    # ⚠️ A DATABASE OUTAGE MUST END THE ARTIST, NOT EACH ALBUM.
                    # Swallowing this made the scan walk every remaining album
                    # into a recovering database, logging the same failure and
                    # writing nothing. Re-raise so the artist pipeline can pause
                    # for the breaker (and abort after its configured wait).
                    _db_failure = False
                    try:
                        from db.engine import DatabaseUnavailable as _DbUnavailable

                        _db_failure = isinstance(exc, _DbUnavailable)
                    except Exception:
                        pass
                    _exc_text = str(exc).lower()
                    if _db_failure or "database unavailable" in _exc_text or "recovering from a restart" in _exc_text:
                        raise

                for _track_i, ((_prepared, _tc, _opts, _frozen), track_result) in enumerate(zip(_track_jobs, _track_results_ordered)):
                    if track_result is not None:
                        results.append(track_result)
                        if not options.get("metadata_only") and isinstance(track_result, dict):
                            _tt = _prepared.get("title", "Unknown Track")
                            _fs = track_result.get("popularity_score")
                            _lf = float(track_result.get('lastfm_score') or 0.0)
                            _lb = float(track_result.get('listenbrainz_score') or 0.0)
                            if _frozen:
                                _preserved_tracks += 1
                            try:
                                if _scan_log:
                                    _scan_log.track_checked(
                                        index=_track_i + 1,
                                        total=len(_track_jobs),
                                        title=_tt,
                                        preserved=bool(_frozen),
                                        score=float(_fs or 0.0),
                                        lastfm_score=_lf,
                                        listenbrainz_score=_lb,
                                        track_id=str(track_result.get("track_id") or ""),
                                    )
                            except Exception as _track_log_exc:
                                logger.debug("Track completion event failed", error=str(_track_log_exc))
                    else:
                        try:
                            if _scan_log:
                                _scan_log.log_event(
                                    "track.skipped",
                                    "Skipped "
                                    f"{_track_i + 1}/{len(_track_jobs)}: "
                                    f"{_prepared.get('title', 'Unknown Track')}",
                                )
                        except Exception:
                            pass
                    tracks_processed += 1
                    try:
                        if _scan_heartbeat:
                            _scan_heartbeat.touch()
                    except Exception:
                        pass

                    try:
                        _track_denom = max(1, len(_track_jobs) - 1)
                        _track_frac = (_track_i / _track_denom) if len(_track_jobs) > 1 else 1.0
                        _track_item = f"{current_item} — {_prepared.get('title', '?')}"
                        if callable(_progress_cb):
                            try:
                                _progress_cb(album_index, total_albums, _track_item, _track_frac)
                            except Exception:
                                pass
                        _track_progress = min(100, progress + int(_track_frac * (90 / max(1, total_albums))))
                        update(
                            stage="album",
                            progress=_track_progress,
                            message=f"Processing {_prepared.get('title', '?')}",
                            current_item=_track_item,
                            processed=album_index,
                            total_items=total_albums,
                        )
                    except Exception:
                        pass

                # -------------------------------------------------------------
                # Post-singles enrichment (covers, genres, artist metadata).
                # -------------------------------------------------------------
                # ⭐ CHEAP FAILURE-RATIO PRE-CHECK (alongside the budget bound).
                #
                # If most of this album's track workers returned ``None``, the
                # expensive enrichment and deep cover pass will spend the whole
                # budget re-confirming that the album could not be processed.
                # Skip them and move on; the budget still bounds a healthy but
                # slow album, so this replaces nothing — it is an early-out.
                _failed_track_jobs = sum(
                    1 for _r in (_track_results_ordered or []) if _r is None
                )
                _track_job_count = len(_track_results_ordered or [])
                _failure_ratio = _track_failure_ratio(_track_results_ordered)
                _skip_post_singles = (
                    _track_job_count > 0 and _failure_ratio >= 0.5
                )
                if _skip_post_singles:
                    log_unified(
                        f"[POPULARITY] Skipping post-singles enrichment for "
                        f"'{artist} - {album}': {_failed_track_jobs}/"
                        f"{_track_job_count} track workers failed"
                    )

                # Album-wide enrichment is skipped for a TRACK-scoped scan:
                # similar artists / artist bio / album extras are not part of
                # one track's score, and re-fetching them defeats the purpose.
                # Same rule as the pre-track enrichment: a scan-plan pass whose
                # due tracks have no metadata gap does not need this album-level
                # work (and its MusicBrainz wait).
                _scan_plan_skips_enrichment = bool(
                    _due_track_ids is not None and not _due_needs_metadata
                )
                if (
                    (_full_pass or _mode_meta)
                    and not _track_scoped
                    and not _provider_refresh_only
                    and not _scan_plan_skips_enrichment
                    and not _skip_post_singles
                ):
                    def _post_singles_enrichment_work() -> None:
                        try:
                            _extra_ctx, _extra_similar, _extra_meta = enrich_album_extras(
                                artist=artist,
                                album=album,
                                album_context=album_context,
                                album_tracks=tracks,
                                detected_type=str((album_result or {}).get("detected_album_type") or ""),
                                options=options,
                            )
                            if album_result is not None:
                                album_result.setdefault("album_context", {}).update(_extra_ctx)
                                album_result["similar_artists"] = _extra_similar
                                album_result["artist_metadata"] = _extra_meta
                        except Exception as exc:
                            logger.debug("Post-singles enrichment failed", artist=artist, album=album, error=str(exc))

                    log_scan_detail(f"[POPULARITY] Post-singles enrichment for '{artist} - {album}' (covers, genres, artist metadata)")
                    _post_wait_stopped = False
                    while True:
                        if not _wait_for_musicbrainz(
                            artist=artist,
                            album=album,
                            should_stop=_should_stop_scan,
                            options=options,
                        ):
                            _post_wait_stopped = True
                            break
                        _post_result = _bounded_album_phase(
                            _post_singles_enrichment_work,
                            section="post_singles_enrichment",
                            log_context={"artist": artist, "album": album},
                            seconds=_album_budget,
                        )
                        _post_abandoned, _post_reason = _album_phase_was_abandoned(
                            _post_result
                        )
                        if not _post_abandoned:
                            break
                        log_unified(
                            f"[POPULARITY] Album '{artist} - {album}' post-singles "
                            f"enrichment did not complete ({_post_reason}) — retrying the same album"
                        )
                        if _should_stop_scan():
                            _post_wait_stopped = True
                            break
                    if _post_wait_stopped:
                        return _abort_scan_for_stop(artist)

                # ------------------------------------------------------------------
                # Cover detection — given the artists the track stage RESOLVED.
                #
                # The raw rows in ``tracks`` still carry the album-level artist for
                # any track whose performer the identity pass resolved separately
                # ("Various Artists" -> P.O.D./Incubus/…), because the track stage
                # applies its result to a COPY. Publishing the resolved value here
                # lets ``_run_album_cover_detection`` overlay it, so the cover
                # heuristics compare the found original against the track's real
                # performer instead of the placeholder. Without it, a track's OWN
                # recording reads as "a different artist" and the false
                # "(X Cover)" title is written back — the reported reversion of a
                # metadata scan's cover fix by the following popularity scan.
                _resolved_artists: dict[str, str] = {}
                # Per-track recording/work MBIDs the track stage RESOLVED this
                # pass (from MusicBrainz). ``tracks`` here are the load-time raw
                # rows, so they do not yet carry what the stage just persisted.
                # Publishing them lets the deep cover pass skip its own per-track
                # MusicBrainz searches — the work id in particular feeds the
                # work-based cover fallback without re-resolving the recording.
                _resolved_mbids: dict[str, dict[str, str]] = {}
                # Track ids whose ``title`` the track stage PROMOTED this pass
                # (the release tracklist title applied to the DB column). Handed to
                # ``sync_album_file_tags`` so the file TITLE tag is REWRITTEN for
                # exactly these tracks — not merely filled if missing.
                _corrected_title_ids: set[str] = set()
                # Track ids whose FILE-TAG-relevant DB values changed this pass
                # (track_stage's ``tag_changed``) — the scope handed to
                # ``sync_album_file_tags`` so it does not re-open every audio file
                # with mutagen on every scan (~90-120s of reads per re-scanned
                # album). ``_corrected_title_ids`` are always included: their
                # TITLE tag must be rewritten even when the rest of the payload
                # matched. Collected HERE (not earlier) because this is the FIRST
                # place both sets are known.
                _album_changed_track_ids: set[str] = set()
                for _res in _track_results_ordered:
                    if not isinstance(_res, dict):
                        continue
                    _rid = str(_res.get("track_id") or "").strip()
                    _rartist = str(_res.get("artist") or "").strip()
                    if _rid and _rartist:
                        _resolved_artists[_rid] = _rartist
                    if _rid and bool(_res.get("title_corrected")):
                        _corrected_title_ids.add(_rid)
                    if _rid and bool(_res.get("tag_changed")):
                        _album_changed_track_ids.add(_rid)
                    _rmbid = str(_res.get("recording_mbid") or "").strip()
                    _wmbid = str(_res.get("work_mbid") or "").strip()
                    if _rid and (_rmbid or _wmbid):
                        _resolved_mbids[_rid] = {
                            "recording_mbid": _rmbid,
                            "work_mbid": _wmbid,
                        }
                if _resolved_artists:
                    options["resolved_track_artists"] = _resolved_artists
                if _resolved_mbids:
                    options["resolved_track_mbids"] = _resolved_mbids

                # Ids whose cover TITLE the deep pass wrote (new covers and
                # repaired "(X Cover)" suffixes) — fed to the tag sync below so
                # their files' TITLE tags are REWRITTEN, not fill-if-missing.
                if _track_scoped:
                    # Cover detection is an album-wide deep pass. A track scan
                    # leaves cover verdicts to the album/artist scan.
                    _cover_title_ids: set[str] = set()
                elif _missing_lb_only:
                    # A missing-ListenBrainz pass is not a cover pass — its
                    # only job is the ListenBrainz lookup for the due tracks.
                    _cover_title_ids: set[str] = set()
                elif _skip_post_singles:
                    log_unified(
                        f"[POPULARITY] Skipping cover detection for "
                        f"'{artist} - {album}': {_failed_track_jobs}/"
                        f"{_track_job_count} track workers failed"
                    )
                    _cover_title_ids: set[str] = set()
                else:
                    if not _wait_for_musicbrainz(
                        artist=artist,
                        album=album,
                        should_stop=_should_stop_scan,
                        options=options,
                    ):
                        return _abort_scan_for_stop(artist)
                    options["_scan_activity"] = (
                        _scan_heartbeat.touch if _scan_heartbeat is not None else None
                    )
                    _cover_title_ids = _run_album_cover_detection(
                        artist=artist, album=album, tracks=tracks, options=options,
                    ) or set()

                # --- OFFER WHATEVER WAS NOT APPLIED FOR REVIEW ---
                # Record what a metadata import would STILL change on this
                # album's tracks (``tracks.pending_mb_updates``) so the album and
                # artist pages can offer it with save/discard.
                #
                # This used to run ONLY when metadata updating was set to
                # "Recommend only". In APPLY mode a track the scan considered
                # fully resolved short-circuited before the title block, so a
                # release title that differed from the local one (for example a
                # local "Parasite (CORERADIO.RU)" against the release's
                # "Parasite") was neither applied nor offered — the album page
                # showed nothing until the user ran a manual "Lookup MBID".
                # Building the SAME proposal the manual lookup builds, against
                # the DB as it stands after the track jobs, leaves only the
                # changes the scan could not apply and offers them here. When the
                # scan applied everything the proposal is empty and the stash is
                # cleared, so nothing extra is prompted.
                #
                # Deliberately placed here — after the album stage resolved and
                # persisted the release MBID and after the per-track jobs ran —
                # and BEFORE the file-tag sync below, so it never re-writes what
                # the scan already applied.
                if (
                    not _track_scoped
                    and not _provider_refresh_only
                    and not options.get("popularity_only")
                    and not options.get("singles_detection_only")
                    and not _mode_finalise
                    and not _missing_lb_only
                ):
                    try:
                        _release_mbid = _select_album_release_mbid(
                            track_contexts,
                            artist,
                            album,
                            expected_track_count=len(track_contexts) or None,
                        )

                        # "Recommend only" stashes every difference, as it always
                        # has. In APPLY mode we only pay for a proposal (a
                        # rate-limited release read) when the album release
                        # actually names a track differently from the local
                        # title — the one gap a completed scan can leave behind,
                        # because a fully-resolved track short-circuits before
                        # the title block. Albums already in sync cost nothing.
                        _recommend_only = False
                        try:
                            from helpers.config_helpers import get_metadata_update_config as _get_mu
                            _recommend_only = not bool(
                                (_get_mu() or {}).get("apply_during_scan", True)
                            )
                        except Exception as exc:
                            # Fail OPEN: an unreadable config must not stop the
                            # scan from offering the changes it has always
                            # offered in recommend-only mode.
                            logger.debug("Could not read metadata_update config", error=str(exc))
                            _recommend_only = False

                        _mb_batch = options.get("mb_batch_metadata") or {}
                        # No batch identity at all: a title gap cannot be ruled
                        # out cheaply, so fall back to building the proposal.
                        _has_title_gap = not _mb_batch
                        if _release_mbid and not _recommend_only and not _has_title_gap:
                            for _ctx in track_contexts:
                                _row = _ctx.get("track") or {}
                                _local_title = str(_row.get("title") or "").strip()
                                if not _local_title:
                                    continue
                                _entry = _mb_batch.get(album_recording_batch_key(
                                    str(_row.get("artist") or "").strip(),
                                    _local_title,
                                    _row.get("disc_number"),
                                    _row.get("track_number"),
                                ))
                                _release_title = str((_entry or {}).get("title") or "").strip()
                                if not (
                                    _release_title
                                    and _release_title.casefold() != _local_title.casefold()
                                ):
                                    continue

                                # ⭐ A CONFIDENT RENAME IS APPLIED, NOT OFFERED.
                                #
                                # Reported: "the final genres don't match up" was
                                # one symptom of the same habit — the scan knew
                                # the right answer and still asked. A rename is
                                # safe only when the row is ALREADY proved to be
                                # this recording: same disc + track number, same
                                # length within tolerance, and a title similar
                                # enough to be the same song. Anything weaker
                                # stays a review item; renaming a mis-matched file
                                # would MASK that it is the wrong file.
                                try:
                                    from services.popularity.popularity_sources import (
                                        _title_rename_confidence,
                                    )

                                    _verdict = _title_rename_confidence(
                                        _local_title,
                                        _release_title,
                                        local_duration=_row.get("duration"),
                                        release_length_ms=(_entry or {}).get("length_ms"),
                                        local_disc=_row.get("disc_number"),
                                        local_position=_row.get("track_number"),
                                        release_disc=(_entry or {}).get("disc"),
                                        release_position=(_entry or {}).get("position"),
                                        file_path=str(_row.get("file_path") or ""),
                                    )
                                except Exception as _verdict_exc:
                                    logger.debug(
                                        "Title-rename confidence check failed",
                                        artist=artist, album=album,
                                        error=str(_verdict_exc),
                                    )
                                    _verdict = {"ok": False, "reason": "error"}

                                if _verdict.get("ok"):
                                    try:
                                        _rename_title(
                                            track_id=str(_row.get("id") or ""),
                                            old_title=_local_title,
                                            new_title=(
                                                preserve_title_performance_markers(
                                                    _local_title,
                                                    _release_title,
                                                    preserve_cover=bool(_row.get("is_cover")),
                                                )
                                            ),
                                        )
                                        logger.debug(
                                            "[METADATA_REVIEW] confident rename applied",
                                            artist=artist, album=album,
                                            track_id=_row.get("id"),
                                            old=_local_title, new=_release_title,
                                            similarity=round(
                                                float(_verdict.get("similarity") or 0), 3
                                            ),
                                            length_delta=_verdict.get("length_delta"),
                                        )
                                        # The row now matches the release, so it is
                                        # not a gap: nothing to offer for it.
                                        _row["title"] = _release_title
                                        continue
                                    except Exception as _rename_exc:
                                        logger.warning(
                                            "Confident rename failed — offering it instead",
                                            artist=artist, album=album,
                                            track_id=_row.get("id"),
                                            error=str(_rename_exc),
                                        )

                                logger.debug(
                                    "[METADATA_REVIEW] rename left for review",
                                    artist=artist, album=album,
                                    track_id=_row.get("id"),
                                    old=_local_title, new=_release_title,
                                    reason=_verdict.get("reason"),
                                )
                                _has_title_gap = True
                                break

                        # ⭐⭐ ALBUM-LEVEL FIELDS ARE APPLIED IN APPLY MODE,
                        # WHETHER OR NOT THERE IS A TITLE GAP.
                        #
                        # ``_has_title_gap`` is about TRACK TITLES only. Because
                        # the whole block below was gated on it, an album whose
                        # titles already matched never wrote its Release Country,
                        # Album Type, label, catalog number, barcode or media —
                        # they sat blank until the user ran "Lookup MBID" by hand:
                        #
                        #     "The changing of this field is not being updated
                        #      automatically during a scan and leaving it for
                        #      manual intervention."
                        #
                        # A title is the only field where a wrong write RENAMES a
                        # file, which is why titles are gated by confidence. An
                        # album-level value is shared by every track and is
                        # overwritten wholesale by the next scan, so it is safe to
                        # write whenever the release genuinely disagrees.
                        #
                        # ⚠️ IDENTITY COLUMNS ARE NEVER WRITTEN HERE — a release
                        # read must not silently re-point rows at another release
                        # or artist. ``apply_clean_proposal`` enforces that.
                        _album_apply_failed = False
                        _album_changes: list[dict[str, Any]] = []
                        if _release_mbid and not _recommend_only:
                            try:
                                from services.metadata.metadata_proposal_service import (
                                    propose_album_level_only,
                                )

                                # Album-level only: no track comparison, which is
                                # the expensive half and is not what this answers.
                                _album_changes = propose_album_level_only(
                                    artist, album, _release_mbid
                                ) or []
                            except Exception as _apply_exc:
                                logger.warning(
                                    "Could not compare album-level fields during the scan — offering them instead",
                                    artist=artist, album=album,
                                    error=str(_apply_exc),
                                )
                                _album_apply_failed = True

                        _run_full_proposal = bool(_release_mbid) and (
                            _recommend_only
                            or _has_title_gap
                            or bool(_album_changes)
                            or _album_apply_failed
                        )
                        if _run_full_proposal:
                            from services.metadata.metadata_proposal_service import (
                                limit_proposal_to_fields,
                                propose_album_metadata,
                            )
                            from services.metadata.pending_update_service import (
                                stash_album_recommendations,
                            )
                            from services.metadata.recheck_service import (
                                apply_clean_proposal,
                            )

                            try:
                                _proposal = propose_album_metadata(
                                    artist,
                                    album,
                                    _release_mbid,
                                    # In APPLY mode the scan clears a single-disc
                                    # position as part of the reviewed write. In
                                    # recommend-only mode it stays out of the review
                                    # so every single-disc album is not flagged.
                                    include_disc_clear=not _recommend_only,
                                )
                            except Exception as _proposal_exc:
                                _proposal = {
                                    "success": False,
                                    "error": str(_proposal_exc),
                                    "album_changes": [],
                                    "track_changes": [],
                                }

                            if _proposal.get("success"):
                                if _recommend_only or _album_apply_failed:
                                    # Recommend-only, or the album-level compare
                                    # failed: offer the WHOLE proposal for review.
                                    _review_proposal = _proposal
                                else:
                                    # ⭐ APPLY MODE. Write every change the scan
                                    # can write (album fields, track artist,
                                    # single-disc clear, recording and release-track
                                    # identities, composer, …) and leave ONLY the
                                    # unconfident title for review. Applying in ONE
                                    # batch keeps the album-artist key stable until
                                    # every row-level write has been found.
                                    apply_clean_proposal(
                                        artist,
                                        album,
                                        _proposal,
                                        exclude_fields=frozenset({"title"}),
                                    )
                                    _review_proposal = limit_proposal_to_fields(
                                        _proposal, {"title"}
                                    )
                                    if _album_changes:
                                        logger.debug(
                                            "[METADATA_REVIEW] album-level fields applied during the scan",
                                            artist=artist, album=album,
                                            fields=len(_album_changes),
                                        )

                                _stash = stash_album_recommendations(
                                    artist, album, _review_proposal
                                )
                                if _stash.get("stashed"):
                                    logger.debug(
                                        "[METADATA_REVIEW] stashed unapplied MusicBrainz changes for review",
                                        artist=artist, album=album, stashed=_stash.get("stashed"),
                                    )
                            else:
                                # The full proposal could not be built (release
                                # fetch/comparison failed). Fall back to the cheap
                                # album-level write so those fields still apply
                                # while the album key is unchanged.
                                if _album_changes and not _album_apply_failed:
                                    try:
                                        apply_clean_proposal(
                                            artist,
                                            album,
                                            {
                                                "success": True,
                                                "album_changes": _album_changes,
                                                "track_changes": [],
                                                "release_mbid": _release_mbid,
                                            },
                                        )
                                        logger.debug(
                                            "[METADATA_REVIEW] album-level fields applied during the scan (track comparison unavailable)",
                                            artist=artist, album=album,
                                            fields=len(_album_changes),
                                        )
                                    except Exception as _fallback_exc:
                                        logger.warning(
                                            "Could not apply album-level fields during the scan",
                                            artist=artist, album=album,
                                            error=str(_fallback_exc),
                                        )
                                logger.warning(
                                    "Could not build MusicBrainz proposal during the scan",
                                    artist=artist, album=album,
                                    error=str(_proposal.get("error") or ""),
                                )
                        elif not _recommend_only and _release_mbid:
                            # ⭐ APPLY MODE WITH NOTHING TO OFFER. A stash left by
                            # an earlier recommend-only scan must not keep the
                            # album "waiting for review" forever. Only clear when
                            # the scan actually resolved the release: an
                            # unreachable MusicBrainz must not erase a review it
                            # could not re-derive.
                            try:
                                from services.metadata.pending_update_service import (
                                    discard_album_recommendations,
                                )

                                discard_album_recommendations(artist, album)
                            except Exception as exc:
                                logger.debug(
                                    "Could not clear the album's stale review stash",
                                    artist=artist, album=album, error=str(exc),
                                )
                            logger.debug(
                                "[METADATA_REVIEW] release titles already applied — nothing to offer",
                                artist=artist, album=album,
                            )
                        else:
                            logger.debug(
                                "[METADATA_REVIEW] no release MBID resolved — nothing to recommend",
                                artist=artist, album=album,
                            )
                    except Exception as exc:
                        logger.warning(
                            "Could not stash MusicBrainz recommendations",
                            artist=artist, album=album, error=str(exc),
                        )

                # --- LIVE ALBUM TITLE REPAIR (AFTER METADATA LOOKUP) ---
                # The album stage tags live titles BEFORE the per-track
                # metadata lookup, which then overwrites them with
                # MusicBrainz release titles that often lack "(Live)". Re-apply
                # the suffix now that lookup + review-apply have settled the
                # final titles and album type, and feed the ids to tag-sync so
                # the files follow.
                if (
                    not _provider_refresh_only
                    and not options.get("popularity_only")
                    and not options.get("singles_detection_only")
                    and not _mode_finalise
                ):
                    try:
                        from services.popularity.stages.album_stage import (
                            repair_live_album_track_titles,
                        )

                        _live_title_updates = repair_live_album_track_titles(
                            artist,
                            album,
                            fallback_album_type=(
                                (album_result or {}).get("detected_album_type")
                                or (
                                    album_result or {}
                                ).get("musicbrainz_secondary_type_raw")
                            ),
                        )
                        if _live_title_updates:
                            _corrected_title_ids.update(_live_title_updates.keys())
                            for _ctx in track_contexts or []:
                                _row = (
                                    _ctx.get("track")
                                    if isinstance(_ctx, dict)
                                    else None
                                )
                                _tid = (
                                    str((_row or {}).get("id") or "")
                                    if isinstance(_row, dict)
                                    else ""
                                )
                                if _tid in _live_title_updates and isinstance(_row, dict):
                                    _row["title"] = _live_title_updates[_tid]
                            for _result_row in _track_results_ordered or []:
                                if not isinstance(_result_row, dict):
                                    continue
                                _rid = str(
                                    _result_row.get("track_id")
                                    or _result_row.get("id")
                                    or ""
                                )
                                if _rid in _live_title_updates:
                                    _result_row["title"] = _live_title_updates[_rid]
                    except Exception as _live_title_exc:
                        logger.debug(
                            "Live album title repair failed",
                            artist=artist, album=album, error=str(_live_title_exc),
                        )

                # --- FILE TAG SYNC ---
                _cover_pass_state = options.get("_last_cover_pass_state") or {}
                _cover_retry_block = bool(
                    _cover_pass_state.get("incomplete")
                    or int(_cover_pass_state.get("dropped_requests") or 0) > 0
                    or _cover_pass_state.get("retry_pending")
                )
                if not _cover_retry_block:
                    try:
                        from services.enrichment.cover_retry_queue import has_pending_for_album

                        _cover_retry_block = bool(has_pending_for_album(artist, album))
                    except Exception:
                        _cover_retry_block = False
                if _cover_retry_block:
                    log_unified(
                        f"[TAG_SYNC] Deferring file tag writes for '{album}': "
                        "cover lookups incomplete or queued for retry"
                    )
                if not options.get("popularity_only") and not options.get("singles_detection_only") and not _missing_lb_only and not _cover_retry_block:
                    try:
                        log_unified(f"[TAG_SYNC] Syncing cleaned metadata to audio files for '{album}'...")
                        # Scope the file pass to the tracks whose file-relevant
                        # values changed (plus corrected titles — the comment
                        # above says they are always included, but the code
                        # only ever added ``tag_changed`` ids). The tag sync
                        # also keeps never-synced tracks and any track whose
                        # genres moved against ``_previous_genres``.
                        #
                        # ⚠️ Passed as a SET, even when empty — ``None`` means
                        # "sync every track". The one exception: results from a
                        # track stage that predates ``tag_changed`` (no result
                        # carries the key) fall back to ``None``, because an
                        # empty set there would wrongly mean "nothing changed".
                        _tag_changed_known = any(
                            isinstance(_r, dict) and "tag_changed" in _r
                            for _r in (_track_results_ordered or [])
                        )
                        _title_rewrite_ids = _corrected_title_ids | _cover_title_ids
                        _tag_sync = sync_album_file_tags(
                            artist=artist,
                            album=album,
                            corrected_title_ids=_title_rewrite_ids or None,
                            changed_track_ids=(
                                (_album_changed_track_ids | _title_rewrite_ids)
                                if _tag_changed_known
                                else None
                            ),
                            previous_genres=_previous_genres,
                        )
                        if _tag_sync and _tag_sync.get("deferred"):
                            # ⭐ THE FILE WRITES WERE QUEUED. The DB genres are
                            # already stored (the playlists read them), so the
                            # scan does not wait on the per-file read-modify-
                            # write — that is what made a scan slow enough to
                            # block another scan from starting. The queue owns
                            # the rescan.
                            logger.debug(
                                "[ALBUM_TAG_SYNC] file tag writes queued in the background",
                                artist=artist,
                                album=album,
                                queued_tracks=_tag_sync.get("tracks", 0),
                            )
                        elif _tag_sync and (_tag_sync.get("files_updated") or _tag_sync.get("corrections_recorded")):
                            _album_report["metadata_corrections"] = int(_tag_sync.get("corrections_recorded") or 0)
                            try:
                                if _scan_log and int(_tag_sync.get("files_updated") or 0) > 0:
                                    _scan_log.log_event(
                                        "files.tags",
                                        "File tags updated: "
                                        f"{int(_tag_sync.get('files_updated') or 0)} changed "
                                        f"· {int(_tag_sync.get('corrections_recorded') or 0)} correction(s) "
                                        f"for {album}.",
                                        files_updated=int(_tag_sync.get("files_updated") or 0),
                                        corrections=int(_tag_sync.get("corrections_recorded") or 0),
                                    )
                            except Exception as _tag_log_exc:
                                logger.debug("File-tag event failed", error=str(_tag_log_exc))
                            # The per-album file-tag result is DETAIL; the section
                            # report's TAG SYNCHRONISATION block carries the totals.
                            logger.debug(
                                "[ALBUM_TAG_SYNC] album file tags written",
                                artist=artist,
                                album=album,
                                files_updated=_tag_sync.get("files_updated", 0),
                                corrections_recorded=_tag_sync.get("corrections_recorded", 0),
                                perfect_match=bool(_tag_sync.get("perfect_match")),
                            )
                    except Exception as exc:
                        logger.warning("Failed to sync file tags", artist=artist, album=album, error=str(exc))
                # ---------------------

                # --- MISSING-TRACK SNAPSHOT ---
                # The artist page's per-album "N tracks missing" badge reads
                # ``missing_album_tracks`` from the DATABASE (the endpoint no longer
                # recomputes), so the scan is what keeps that table current. This is
                # the same switch the file-tag sync above uses: metadata and combined
                # passes refresh it, a popularity-only or singles-only pass never
                # touches album identity.
                #
                # Cost note: by this point the album stage has resolved and
                # persisted the album's MusicBrainz release, so the release-metadata
                # fetch inside is normally a CACHE HIT. The previous arrangement paid
                # that cost per PAGE LOAD per owned album instead — and the release
                # SEARCH it falls back to when an album has no stored MBID was paid
                # one-per-album every time the artist page was opened.
                if (
                    not _track_scoped
                    and not _provider_refresh_only
                    and not options.get("popularity_only")
                    and not options.get("singles_detection_only")
                    and not _mode_finalise
                ):
                    # A "do not search album release" album is SKIPPED: its
                    # missing list comes from the user's CSV tracklist (or is
                    # simply absent), not from a MusicBrainz release — the MB
                    # refresh would either find nothing or resolve the WRONG
                    # release and DELETE the CSV-persisted rows ("not in the MB
                    # release").
                    try:
                        from services.metadata.album_lookup_skip_service import album_lookup_skip as _album_skip_lookup
                        _skip_missing_refresh = _album_skip_lookup(artist, album)
                    except Exception:
                        _skip_missing_refresh = False
                    if not _skip_missing_refresh:
                        try:
                            _missing = get_missing_tracks(artist=artist, album=album)
                            if _missing and _missing.get("missing_count"):
                                logger.debug(
                                    "[MISSING_TRACKS] album missing tracks refreshed",
                                    artist=artist,
                                    album=album,
                                    missing_count=_missing.get("missing_count"),
                                )
                        except Exception as exc:
                            logger.debug(
                                "Missing-track refresh failed",
                                artist=artist, album=album, error=str(exc),
                            )
                # ------------------------------

                # Deferred album rename detection.
                if not _mode_singles and not _track_scoped and not _provider_refresh_only:
                    try:
                        _new_name, _reason = resolve_album_name(artist=artist, album=album)
                        if _reason and _new_name and _new_name != album:
                            # Validate BEFORE queueing: reject a proposal that only
                            # repeats an annotation the album already carries (the
                            # "(tour edition) (tour edition)" defect), or that would
                            # drop the edition the library uses to keep pressings
                            # distinct. A partly-duplicated proposal is salvaged to
                            # its collapsed form.
                            _resolved, _verdict = safe_album_rename(album, _new_name)
                            if not _resolved:
                                logger.debug(
                                    "[ALBUM_NAME] Rename rejected",
                                    artist=artist, album=album,
                                    proposed=_new_name, reason=_verdict,
                                )
                                if "duplicat" in _verdict:
                                    log_scan_detail(
                                        f"[ALBUM_NAME] Rejected duplicate-annotation rename for "
                                        f"'{artist} - {album}' → '{_new_name}' ({_verdict})"
                                    )
                            else:
                                # Keyed on the casefolded source album so the same
                                # rename cannot be queued twice for one artist.
                                _rename_key = str(album).strip().casefold()
                                _rename_bucket = _deferred_album_renames.setdefault(artist, {})
                                if _rename_key not in _rename_bucket:
                                    _rename_bucket[_rename_key] = {
                                        "album": album,
                                        "new_name": _resolved,
                                        "reason": f"{_reason}; {_verdict}",
                                    }
                    except Exception as exc:
                        logger.debug("[ALBUM_NAME] Cleaning skipped", artist=artist, album=album, error=str(exc))

                if not _provider_refresh_only:
                    try:
                        record_scan(scan_type, "completed", message=f"{scan_type} scan: {artist} - {album}", artist=artist, album=album)
                    except Exception as exc:
                        logger.debug("record_scan(completed) failed", artist=artist, album=album, error=str(exc))

                _album_results_this = results[_album_start:]
                # Carry the RELEASE verdict with the rows. `_assign_stars`
                # otherwise cannot tell a dedicated SINGLE release from an
                # ordinary 1-track album, and both land on the "too few tracks
                # for an album z" 3★ ceiling.
                _album_release_type = _prefer_specific_release_type(
                    (album_result or {}).get("detected_album_type"),
                    album_context.get("primary_release_type"),
                )
                for _r in _album_results_this:
                    if isinstance(_r, dict) and _album_release_type:
                        _r["detected_album_type"] = _album_release_type
                _album_report["singles_detected"] = sum(
                    1 for _r in _album_results_this if isinstance(_r, dict) and bool(_r.get("is_single"))
                )

                # ── Track-scoped scans: stored siblings are CONTEXT ─────────
                # The rating pass must see the whole album's score distribution,
                # but only the processed target may be written. Siblings are
                # therefore appended as ``_context_only`` rows built from their
                # STORED values; every write path skips that marker.
                _rating_rows = _album_results_this
                _partial_album = _track_scoped or _due_track_ids is not None
                if _partial_album and _album_results_this:
                    _processed_ids = {
                        str(_r.get("track_id") or "").strip()
                        for _r in _album_results_this
                        if isinstance(_r, dict)
                    }
                    _context_rows: list[dict[str, Any]] = []
                    for _tc in track_contexts:
                        _ctx_row = _stored_context_result(_tc.get("track") or {})
                        if not _ctx_row or _ctx_row["track_id"] in _processed_ids:
                            continue
                        if _album_release_type:
                            _ctx_row["detected_album_type"] = _album_release_type
                        _context_rows.append(_ctx_row)
                    if _context_rows:
                        _rating_rows = _album_results_this + _context_rows
                        log_unified(
                            f"[POPULARITY] "
                            f"{'Track-scoped' if _track_scoped else 'Scan-plan'} "
                            f"rating context: {len(_context_rows)} stored album "
                            f"track(s) on '{album}'"
                        )

                if _album_results_this:
                    _artist_scan_results.setdefault(artist, []).extend(_album_results_this)
                    _artist_pending_albums.setdefault(artist, []).append({
                        "album_results": _rating_rows,
                        "is_compilation": bool(album_context.get("is_compilation")),
                        "is_va_compilation": bool(album_context.get("is_va_compilation")),
                        "album": album,
                        "previous_genres": _album_previous_genres,
                        # Report metadata for the closing ALBUM SUMMARY. Carried
                        # here because the star ratings this summary reports are
                        # only assigned when the artist's pending albums are
                        # flushed (``_flush_artist_star_ratings``), which happens
                        # after the album loop moves on.
                        "report": _album_report,
                    })

                    # ── PHASE 1: per-album PROVISIONAL rating ──────────────────
                    # Rate + persist THIS album's stars the moment it finishes, so
                    # an artist scan that is interrupted (crash, budget stop, hard
                    # error) still leaves every completed album RATED instead of
                    # scored-but-unrated. Written with ``stars_reconciled = False``
                    # because the artist context is still PARTIAL — the global 5★
                    # lock and the popularity-marking cutoffs need every album of
                    # the artist, so they are only correct at the boundary.
                    #
                    # Phase 2 (``_flush_artist_star_ratings``, at the artist
                    # boundary) RECONCILES with the complete catalogue and flips the
                    # flag to True; its unchanged-rating skip makes that a no-op for
                    # every album whose stars did not move. A track left at False
                    # (interrupted artist) makes the skip gate re-run its album on
                    # the next scan — see ``_album_needs_star_reconcile``.
                    try:
                        _post_album_stars(
                            artist,
                            _rating_rows,
                            is_compilation=bool(album_context.get("is_compilation")),
                            is_va_compilation=bool(album_context.get("is_va_compilation")),
                            reconciled=False,
                            provisional=True,
                            album=album,
                        )
                    except Exception as exc:
                        logger.debug("Per-album provisional star post failed", artist=artist, album=album, error=str(exc))

                _album_fully_scanned = True

            except _AlbumParkedForMusicBrainz:
                # The album is already in the durable retry queue. Persist any
                # completed track work, then move to the next album instead of
                # holding the runner on the open breaker.
                try:
                    _deferred_payloads = _dedupe_track_payloads(
                        _deferred_persist.drain()
                    )
                    if _deferred_payloads:
                        upsert_tracks_bulk(_deferred_payloads)
                except Exception as exc:
                    logger.warning(
                        "Deferred persist flush failed while parking album",
                        artist=artist,
                        album=album,
                        error=str(exc),
                    )
                skipped_albums += 1
                parked_albums += 1
                continue
            except _DatabaseUnavailable:
                # ⚠️ INFRASTRUCTURE, NOT THIS ALBUM. The per-album island below
                # logs and continues, which is right for a bad track or a
                # provider error but wrong for a database outage: it would keep
                # the scan walking every remaining album into a recovering
                # database. Let the artist pipeline pause/abort instead.
                raise
            except Exception as _album_exc:
                # Flush anything already buffered so a mid-album crash doesn't
                # discard completed track writes.
                try:
                    _deferred_payloads = _dedupe_track_payloads(_deferred_persist.drain())
                    if _deferred_payloads:
                        upsert_tracks_bulk(_deferred_payloads)
                except Exception as exc:
                    logger.warning("Deferred persist flush failed during album failure", artist=artist, album=album, error=str(exc))

                logger.warning("Album failed completely", artist=artist, album=album, error=str(_album_exc))
                try:
                    log_unified(f"[POPULARITY] Album '{artist} - {album}' failed ({_album_exc})")
                    record_scan(scan_type, "failed", message=f"Album failed: {_album_exc}", artist=artist, album=album)
                except Exception as exc:
                    logger.debug("Album failure reporting failed", artist=artist, album=album, error=str(exc))

            if (
                _album_fully_scanned
                and effective_stop_file
                and not album_filter
                and not _track_scoped
                and not _provider_refresh_only
                and artist
                and album
            ):
                try:
                    save_album_scan_checkpoint(artist, album, effective_stop_file)
                except Exception as exc:
                    logger.debug(
                        "Album scan checkpoint failed",
                        artist=artist, album=album, error=str(exc),
                    )

            albums_processed += 1

            _quarter = (albums_processed * 4) // total_albums
            if _quarter > _last_quarter:
                _last_quarter = _quarter
                log_unified(f"[POPULARITY] {_quarter * 25}% complete ({albums_processed}/{total_albums} albums processed)")

        else:
            _album_loop_exhausted = True

        if tracks_processed == 0:
            log_unified(
                _zero_track_summary(
                    abandoned_albums,
                    skipped_albums,
                    parked_albums=parked_albums,
                )
            )
            if parked_albums:
                logger.warning(
                    "Popularity scan processed 0 tracks — albums were parked for durable retry",
                    parked_albums=parked_albums,
                    skipped_albums=skipped_albums,
                    total_albums=total_albums,
                )
            if abandoned_albums:
                # Actionable, and loud: every album was cut short, so the operator
                # needs to know the budget (not the freshness check) is the cause.
                logger.warning(
                    "Popularity scan processed 0 tracks — albums were abandoned on budget",
                    abandoned_albums=abandoned_albums,
                    skipped_albums=skipped_albums,
                    total_albums=total_albums,
                )

    finally:
        # ── THE ARTIST BOUNDARY — runs on EVERY exit from the loop ─────────
        #
        # This close used to run only after the loop had completed, so
        # anything that ESCAPED the loop's per-album try islands skipped it
        # entirely: the loop-level `update()` (a progress write),
        # `log_unified` (structlog has raised UnicodeEncodeError here),
        # the pass-1 pre-scan, the singles-cache loads
        # (`_load_mb_single_titles` and friends, both DB-backed), or a
        # Ctrl-C. Only the two `return False` paths — stop and cancel —
        # closed for themselves.
        #
        # What that costs: the ratings are safe (phase 1 already persisted
        # them, and `_album_needs_star_reconcile` force-runs a provisional
        # album on the next scan) and the essential playlists re-derive
        # every run — but the DEFERRED ALBUM RENAMES do not. They live in
        # this function's in-memory `_deferred_album_renames` and are popped
        # here, so a skipped boundary lost them until the album was
        # resolved again by hand or by a forced scan.
        #
        # The in-loop stop/cancel paths keep their own close, which happens
        # BEFORE `finish()` reports the scan as stopped; a second call here
        # is a deliberate no-op (the flush and the rename batch both
        # `.pop()` their bucket, and the essential section is keyed by a
        # `done` set). The redundancy buys the ordering those two paths
        # need, and costs one dict lookup each.
        #
        # Guarded, because an exception raised in a `finally` REPLACES the
        # one in flight: a failure here would turn a diagnosable crash into
        # a confusing one. Log it and let the original propagate.
        try:
            _close_artist_section(_section_artist)
        except Exception as exc:
            logger.warning(
                "Artist boundary unwind failed",
                artist=_section_artist, error=str(exc),
            )

        try:
            for _cancel_artist, _cancel_token in _registered_cancel_tokens:
                _scan_cancellation.unregister_cancel_token(_cancel_artist, _cancel_token)
        except Exception as exc:
            logger.debug("Artist cancel-token unregister failed", error=str(exc))

        try:
            if _scan_heartbeat:
                _scan_heartbeat.stop()
        except Exception as exc:
            logger.debug("Scan heartbeat stop failed", error=str(exc))

    if _album_loop_exhausted and _album_cp_path:
        try:
            clear_album_scan_checkpoint(_album_cp_path)
        except Exception as exc:
            logger.debug("Album checkpoint clear failed", error=str(exc))

    update(stage="finalising", progress=98, message="Finalising popularity scan...", processed=total_albums, total_items=total_albums)

    try:
        from services.enrichment.single_detection_service import (
            flush_negative_single_verdict_cache,
        )

        flush_negative_single_verdict_cache(force=True)
    except Exception as _verdict_flush_exc:
        logger.debug(
            "Negative single verdict cache flush failed",
            error=str(_verdict_flush_exc),
        )

    if not options.get("metadata_only"):
        if _per_album_posted_keys:
            options["_per_album_posted"] = True
            options["_per_album_posted_keys"] = _per_album_posted_keys
        try:
            finalise_scan(results=results, options=options)
        except Exception as _finalise_exc:
            logger.warning("Finalise failed", error=str(_finalise_exc))
            log_unified(f"[POPULARITY] Finalise step failed ({_finalise_exc})")
    else:
        # A metadata-only pass changes no ratings, so there is no incremental
        # genre refresh to perform here. Genre/decade reconciliation still
        # belongs to the daily/manual global rebuild; the curated playlists
        # (covers, moods, …) are reconciled by the scan runner's end-of-scan
        # curated refresh.
        log_unified(
            "[FINALISE_STAGE] Genre-only scan — no rating changes to refresh; "
            "curated playlists are reconciled at scan end"
            if options.get("genres_only")
            else (
                "[FINALISE_STAGE] Metadata-only scan — no rating changes to refresh; "
                "curated playlists are reconciled at scan end"
            )
        )

    # ── Completion (one authoritative outcome) ─────────────────────────────
    _scan_outcome = "completed"
    if total_albums and abandoned_albums >= total_albums and tracks_processed == 0:
        _scan_outcome = "failed"
    elif abandoned_albums or parked_albums:
        _scan_outcome = "completed_with_errors"
    try:
        if _scan_heartbeat:
            _scan_heartbeat.stop()
        if _scan_log:
            _playlist_counts = _scan_log.emit_playlist_summary()
            _scan_log.SCAN_WARNINGS.emit_summary()
            _scan_log.set_playlist_batch(False)
            _scan_log.scan_completed(
                scope=(
                    locals().get("_scan_scope")
                    or _banner_artist
                    or "library"
                ),
                outcome=_scan_outcome,
                albums=albums_processed,
                tracks=tracks_processed,
                preserved=_preserved_tracks,
                failed=abandoned_albums,
                skipped=skipped_albums,
                duration_s=time.monotonic() - _scan_started_monotonic,
                playlists=_playlist_counts,
            )
    except Exception as _completion_exc:
        logger.debug("Scan completion event failed", error=str(_completion_exc))

    # ── MusicBrainz lookup accounting (one summary line per scan) ───────────
    try:
        from api_clients.musicbrainz_http import lookup_stats_snapshot

        _mb_stats = lookup_stats_snapshot(reset=True)
        _mb_outcomes = _mb_stats.get("by_outcome") or {}
        _mb_families = _mb_stats.get("by_endpoint") or {}
        _mb_top_families = ", ".join(
            f"{name}={count}"
            for name, count in sorted(
                _mb_families.items(), key=lambda kv: kv[1], reverse=True
            )[:6]
        )
        log_unified(
            "[SCAN] MusicBrainz lookups: "
            f"total={_mb_stats.get('total', 0)} "
            f"ok={_mb_outcomes.get('ok', 0)} "
            f"cache={_mb_outcomes.get('cache', 0) + _mb_outcomes.get('cache_304', 0) + _mb_outcomes.get('cache_breaker', 0)} "
            f"5xx={_mb_outcomes.get('http_5xx', 0)} "
            f"dropped={_mb_outcomes.get('dropped_breaker', 0) + _mb_outcomes.get('dropped_recent_failure', 0)} "
            f"breaker_opens={_mb_stats.get('breaker_opens', 0)} "
            f"endpoints=[{_mb_top_families}]"
        )
    except Exception as _mb_stats_exc:
        logger.debug("MusicBrainz lookup summary failed", error=str(_mb_stats_exc))

    _preserved_ratio = (
        round((_preserved_tracks / tracks_processed) * 100.0, 1)
        if tracks_processed
        else 0.0
    )
    log_unified(
        f"[POPULARITY] Preservation audit: {_preserved_tracks}/{tracks_processed} "
        f"processed track(s) preserved ({_preserved_ratio:.1f}%)"
    )
    update(stage="complete", progress=100, message="Popularity scan complete.", processed=total_albums, total_items=total_albums)
    finish(success=True)

    return {
        "success": True,
        "albums_processed": albums_processed,
        "albums_skipped": skipped_albums,
        # Additive: the subset of albums_skipped that blew their time budget.
        "abandoned_albums": abandoned_albums,
        # Additive: albums parked in the durable MusicBrainz retry queue.
        "parked_albums": parked_albums,
        "tracks_processed": tracks_processed,
        "tracks_preserved": _preserved_tracks,
        "preservation_rate": _preserved_ratio,
        "run_essentia": _essentia_enabled,
    }

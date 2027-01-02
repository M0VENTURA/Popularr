"""Popularity scan finalisation stage.

Handles:
- Star rating assignment (1-5★) using album/artist z-scores + z-score bands
- Live-album rating driven by ARTIST-z rather than album-z
- Navidrome rating sync via Subsonic API
- Essential Collection API sync (deduplicated 4★/5★ artist best-of)
- Summary logging

NOTE: All playlist creation/maintenance (Essential Collections, genre
playlists, New Music) is done entirely through the Subsonic/Navidrome API.
No .m3u or .nsp files are written to disk anywhere in this module.

Write-amplification controls:
- Playlist pushes are skipped when the resolved track list is byte-identical
  to the list already pushed for that playlist, so a repeated finalise pass
  no longer rewrites every playlist.
- NORMAL artist/album finalisation is INCREMENTAL: it refreshes only the genre
  playlists the changed albums can have touched (union of the genres loaded
  before the scan and the genres now stored), pushes the affected-genre filter
  into the row query, and never sweeps orphans.
- Library-wide reconciliation (genre, decade, New Music, curated, favourites,
  playlist index, orphan cleanup) is the separate global rebuild, run by the
  daily scheduler job, the manual "rebuild all" action, and the end of a
  completed full-library scan.
- The genre-playlist track fetch (a full-library query) is cached for a short
  TTL for the global rebuild; an affected-genre query is small and direct.
- Navidrome clients and the featured-track sweep are resolved once instead of
  once per artist.
- Playlist writers share a cross-process lock, so a scheduled global rebuild
  cannot race an incremental refresh into the same playlist destructively.

Live-album policy:
- Live releases are rated against the ARTIST's catalogue (artist-z), not
  against their own tracks. Album-relative z is self-referential and lets the
  best cut on a mediocre live record score like the best cut on a landmark
  studio album. Most live tracks sit at negative artist-z and fall naturally
  into the 1-3 bands; genuine singles rise on their own merit.
- Album-z acts only as a gate (blocking 4-5★ when a weak-catalogue artist's
  live album merely beats their own low median) and as a promotion path (a
  decisive standout within its own release that is also respectable
  catalogue-wide). It never lifts a rating on its own.
- Per-release slot caps (1x 5★, 2x 4★ by default) apply after banding.

Global 5-star catalogue-top pre-pass (scan_runner):
- Before an artist's albums are finalised, scan_runner flags a top-percentage
  of that artist's catalogue-top tracks as ``_global_5star_locked``.
- FIXED: ``_assign_stars`` previously treated this flag as sufficient on its
  own to award 5 stars, bypassing the album/artist z-score bounds entirely.
  That let a track with an album_z well below the configured 5★ threshold
  (e.g. +0.37 against a 5★ floor of ~0.44) still receive 5 stars purely from
  catalogue-top membership, and it starved the 4★ tier because every track
  the pre-pass selected got pulled straight to 5★ instead of landing on the
  band ladder. The lock is now a gate, not a verdict: it only grants 5★ when
  the track ALSO clears the normal album-z/artist-z 5★ bounds (matching the
  documented rule "album z AND artist z above these bounds AND a top-X%
  catalogue flag"). When it doesn't clear those bounds, the track is floored
  to 4★ instead, so a confirmed catalogue-top single still gets recognised
  without displacing genuine standouts from the 5★ tier or starving the 4★
  tier.

COMPILATION RATING FIX (this revision):
- A compilation ("Various Artists"-style) album groups many different
  CREDITED artists under one shared album/album_artist folder. The star
  rating for each compilation track must be computed against the CREDITED
  TRACK ARTIST's own catalogue -- not against the album/album_artist's
  catalogue, and not against the generic "Various Artists" pool.
- ``post_album_star_ratings`` now builds a per-credited-artist score
  distribution (``track_artist_score_map``) for compilation albums, keyed by
  the track's own ``artist`` field (the recording credit), and passes that
  distribution into ``_assign_stars`` as the catalogue reference for that
  track instead of the whole-album/whole-compilation ``artist_scores`` list.
- ``_assign_stars`` compilation branch is rewritten to rate a track primarily
  against its credited artist's catalogue z-score/percentile. Verified single
  status is corroborating evidence that can raise a track to a floor, not the
  primary ranking ladder. Absolute score/listener thresholds are now used only
  as a fallback when the credited artist's catalogue is too thin (<5 usable
  scores) to compute a robust z-score.
- The catalogue-top 5-star lock is no longer evaluated against the
  compilation's shared distribution; for compilation tracks it defers
  entirely to the compilation branch's own catalogue-relative decision.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import random
import re
import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict, defaultdict
from datetime import datetime
from statistics import mean, median, stdev
from typing import Any, Callable
from urllib.parse import urlsplit

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # pragma: no cover - platform dependent
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

import structlog
from sqlalchemy import bindparam, text

from db import engine as _db_engine


def db_session(*args, **kwargs):
    """Indirection so tests can patch ``db.engine.db_session``."""
    return _db_engine.db_session(*args, **kwargs)
from db.utils import row_get
from helpers.config_helpers import get_standout_config
from helpers.logging_config import log_unified, log_scan_detail
from helpers.normalization_service import normalize_unicode_punctuation
from services.catalog.album_classification_service import (
    is_christmas_genre as is_christmas_genre_token,
    is_christmas_track,
    is_instrumental_track_title,
    is_live_or_alternate_track_title,
    normalize_primary_release_type,
)
from services.popularity.popularity_math import (
    age_skew_multiplier,
    album_prominence_score,
    album_ratio_standout,
    apply_album_relative_popularity,
    calculate_robust_zscore,
    cross_album_track_score,
    effective_album_ratio,
    fmt_count as _fmt_count,
    is_live_album_context,
    live_album_star_from_artist_z,
    playlist_popularity_score,
    star_then_popularity_order_key,
)
from services.popularity.popularity_zscore import composite_listener_z
from services.enrichment.genre_aggregation_service import playlist_membership_genres
from services.playlists.playlist_taxonomy import GENRE as GENRE_PLAYLIST_TYPE

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Live star-rating / era-scaling config
# ---------------------------------------------------------------------------

_DEFAULT_ERA_RULES: dict[str, dict[str, float | int]] = {
    "peak": {"catalog_top_pct": 0.20, "album_top_n": 3, "max_5star_slots": 4},
    "solid": {"catalog_top_pct": 0.15, "album_top_n": 3, "max_5star_slots": 3},
    "minor": {"catalog_top_pct": 0.10, "album_top_n": 3, "max_5star_slots": 2},
}

#: Gates + caps for the ALBUM-level "minor era" penalty. An album's era (how
#: its median standing compares with the artist's peak album) only becomes a
#: penalty when the album is old enough for its plays to be meaningful AND the
#: catalogue is large enough for "weak for this artist" to mean anything. A new
#: release with no accumulated plays is never written off.
#:
#: The penalty has its OWN slot caps so it cannot be silently disabled by the
#: legacy per-era ``minor_max_5star_slots`` value (which controls the ordinary,
#: unpenalised allowance).
_DEFAULT_ALBUM_PENALTY_GATES: dict[str, float] = {
    "min_age_years": 2,
    "min_catalogue_albums": 3,
    "min_catalogue_tracks": 30,
    "minor_max_5star_slots": 1,
    "minor_max_4star_slots": 2,
}

#: Fallbacks for the album ratio-standout gate, mirroring
#: helpers/config_helpers._DEFAULT_ALBUM_RATIO_STANDOUT. Kept here as well so
#: the gate has sane values when it is reached without a config layer (tests,
#: direct calls).
_DEFAULT_ALBUM_RATIO_RULES: dict[str, float] = {
    "enabled": 1.0,
    "runner_up_min": 1.5,
    "median_min": 3.0,
    "floor_min": 10.0,
    "min_passed": 3.0,
    "live_runner_up_min": 1.5,
    "live_median_min": 2.0,
    "live_floor_min": 5.0,
    "live_min_passed": 2.0,
}


def _safe_float(value: Any, default: float) -> float:
    try:
        return float(value) if value is not None else float(default)
    except (TypeError, ValueError):
        return float(default)


def _live_star_thresholds() -> dict[str, float]:
    """Star-tier z boundaries + epsilon buffer, read live from config."""
    cfg = get_standout_config() or {}

    def _tier(key: str, field: str, default: float) -> float:
        block = cfg.get(key) or {}
        return _safe_float(block.get(field), default)

    return {
        "star5_album_z": _tier("star_5", "album_z", 1.0),
        "star5_artist_z": _tier("star_5", "artist_z", 1.2),
        "star4_album_z": _tier("star_4", "album_z", 0.5),
        "star4_artist_z": _tier("star_4", "artist_z", 1.0),
        "star3_album_z": _tier("star_3", "album_z", -0.5),
        "star2_album_z": _tier("star_2", "album_z", -1.2),
        "epsilon": _safe_float(cfg.get("star_epsilon_score_points"), 0.5),
        "listener_5star_z": _safe_float(cfg.get("listener_5star_z_threshold"), 1.0),
        "live_4star_requires_single": 1.0 if bool(cfg.get("live_4star_requires_single", True)) else 0.0,
    }


def _live_album_scaling() -> tuple[dict[str, dict[str, float | int]], float, float]:
    """Era rules + era-boundary ratios, read live from ``album_scaling``."""
    cfg = get_standout_config() or {}
    scaling = cfg.get("album_scaling") or {}
    if not isinstance(scaling, dict):
        scaling = {}

    rules: dict[str, dict[str, float | int]] = {}
    for era, defaults in _DEFAULT_ERA_RULES.items():
        rules[era] = {
            "catalog_top_pct": _safe_float(
                scaling.get(f"{era}_catalog_top_pct"), float(defaults["catalog_top_pct"])
            ),
            "album_top_n": int(_safe_float(
                scaling.get(f"{era}_album_top_n"), float(defaults["album_top_n"])
            )),
            "max_5star_slots": int(_safe_float(
                scaling.get(f"{era}_max_5star_slots"), float(defaults["max_5star_slots"])
            )),
        }

    peak_min = _safe_float(scaling.get("peak_era_min_ratio"), 0.75)
    solid_min = _safe_float(scaling.get("solid_era_min_ratio"), 0.40)
    return rules, peak_min, solid_min


def _album_penalty_gates() -> dict[str, float]:
    """Age + catalogue-size gates for the album-level era penalty."""
    cfg = get_standout_config() or {}
    scaling = cfg.get("album_scaling") or {}
    if not isinstance(scaling, dict):
        scaling = {}
    return {
        key: max(0.0, _safe_float(scaling.get(f"penalty_{key}"), float(default)))
        for key, default in _DEFAULT_ALBUM_PENALTY_GATES.items()
    }


def _album_penalty_applies(
    *,
    album_year: int | float | None,
    catalogue_albums: int,
    catalogue_tracks: int,
    current_year: int | None = None,
    gates: dict[str, float] | None = None,
) -> bool:
    """Should this album's era reduce its 4★/5★ allowance?

    The penalty is only honest when (a) the album is old enough for low plays
    to mean something and (b) the artist has enough catalogue for "low for this
    artist" to be measurable. An unknown year is treated as NOT mature — a
    missing tag must never write off a new album.
    """
    resolved = gates if gates is not None else _album_penalty_gates()
    try:
        year = int(album_year or 0)
    except (TypeError, ValueError):
        year = 0
    if year <= 0:
        return False
    try:
        now = int(current_year or datetime.now().year)
    except (TypeError, ValueError):
        now = datetime.now().year
    if (now - year) < float(resolved.get("min_age_years") or 0):
        return False
    if int(catalogue_albums or 0) < int(resolved.get("min_catalogue_albums") or 0):
        return False
    if int(catalogue_tracks or 0) < int(resolved.get("min_catalogue_tracks") or 0):
        return False
    return True


# ---------------------------------------------------------------------------
# Live-album rating config
# ---------------------------------------------------------------------------

_DEFAULT_LIVE_ALBUM_RULES: dict[str, Any] = {
    "enabled": 1,
    "mode": "artist_and_album",      # or "artist_z"
    "max_stars": 3,
    "artist_z_star5": 1.50,
    "artist_z_star4": 1.00,
    "artist_z_star3": -0.25,
    "artist_z_star2": -1.20,
    "album_z_gate": 2.00,
    "promote_artist_z_min": 0.50,
    "min_catalogue": 8,
    "max_5star_slots": 1,
    "max_4star_slots": 2,
    "track_fraction": 0.60,
}


def _live_album_rules() -> dict[str, Any]:
    """Live-album rules, read live from ``standout.live_album_scaling``."""
    cfg = get_standout_config() or {}
    block = cfg.get("live_album_scaling") or {}
    if not isinstance(block, dict):
        block = {}

    rules: dict[str, Any] = {}
    for key, default in _DEFAULT_LIVE_ALBUM_RULES.items():
        if key == "mode":
            rules[key] = str(block.get(key) or default).strip().casefold()
        else:
            rules[key] = _safe_float(block.get(key), float(default))
    return rules


def _live_album_scaling_configured() -> bool:
    try:
        cfg = get_standout_config() or {}
        block = cfg.get("live_album_scaling")
        return isinstance(block, dict) and bool(block)
    except Exception:
        return False


def _album_ratio_rules(*, live: bool = False) -> dict[str, float]:
    """Album ratio-standout thresholds, read live from config."""
    cfg = get_standout_config() or {}
    block = cfg.get("album_ratio_standout") or {}
    if not isinstance(block, dict):
        block = {}

    defaults = _DEFAULT_ALBUM_RATIO_RULES
    prefix = "live_" if live else ""
    return {
        "enabled": _safe_float(block.get("enabled"), float(defaults["enabled"])),
        "runner_up_min": _safe_float(
            block.get(f"{prefix}runner_up_min"), float(defaults[f"{prefix}runner_up_min"])
        ),
        "median_min": _safe_float(
            block.get(f"{prefix}median_min"), float(defaults[f"{prefix}median_min"])
        ),
        "floor_min": _safe_float(
            block.get(f"{prefix}floor_min"), float(defaults[f"{prefix}floor_min"])
        ),
        "min_passed": _safe_float(
            block.get(f"{prefix}min_passed"), float(defaults[f"{prefix}min_passed"])
        ),
    }


def _album_ratio_standout_ok(
    track: dict[str, Any],
    *,
    album_lf_listeners: list[float] | None,
    album_lb_listens: list[float] | None,
    live: bool = False,
) -> tuple[bool, str]:
    """Apply the ratio ("shape of popularity") test to a 5★ candidate.

    ONE PROVIDER, RAW COUNTS — both points are load-bearing:

    * **One provider.** The series must measure one thing. Last.fm listeners
      and ListenBrainz listens differ by orders of magnitude for the same
      recording, so pairing them per track (or concatenating them) would make
      the multipliers meaningless. Last.fm is preferred; ListenBrainz is the
      fallback when Last.fm has no usable series.

    * **Raw counts, never log-transformed.** A log compression is monotonic
      but massively shrinks large ratios. Taking the ratio AFTER compressing
      therefore destroys exactly the dynamic range this test exists to measure.

    Returns ``(ok, reason)``. ``ok`` is True when the test is DISABLED or the
    data is too thin to judge, so this gate only ever blocks a 5★ it can
    actually justify.
    """
    rules = _album_ratio_rules(live=live)
    if not bool(rules.get("enabled", 1)):
        return True, "ratio_gate_disabled"

    def _series(values: list[float] | None) -> list[float]:
        return [float(v or 0) for v in (values or []) if float(v or 0) > 0]

    lf_series = _series(album_lf_listeners)
    lb_series = _series(album_lb_listens)

    track_lf = float(track.get("lastfm_listeners") or 0)
    track_lb = float(track.get("listenbrainz_listens") or 0)

    if len(lf_series) >= 3 and track_lf > 0:
        counts, candidate, source = lf_series, track_lf, "lastfm"
    elif len(lb_series) >= 3 and track_lb > 0:
        counts, candidate, source = lb_series, track_lb, "listenbrainz"
    else:
        return True, "ratio_inconclusive(no_usable_series)"

    ok, reason, _ratios = album_ratio_standout(
        candidate,
        counts,
        runner_up_min=float(rules["runner_up_min"]),
        median_min=float(rules["median_min"]),
        floor_min=float(rules["floor_min"]),
        min_passed=int(rules["min_passed"]),
    )
    return ok, f"{reason}[{source}]"


def _detect_live_album(album_results: list[dict[str, Any]]) -> bool:
    """True when the RELEASE is a live album, not just a live track."""
    rules = _live_album_rules()
    if not bool(rules.get("enabled", 1)):
        return False

    album_type = ""
    if album_results:
        album_type = str(
            album_results[0].get("album_type")
            or album_results[0].get("detected_album_type")
            or album_results[0].get("live_album_type")
            or ""
        )
    return is_live_album_context(
        album_results,
        album_type=album_type,
        fraction=float(rules["track_fraction"]),
    )


# ---------------------------------------------------------------------------
# Standout detection helpers
# ---------------------------------------------------------------------------

def _compute_album_z(score: float, scores: list[float]) -> tuple[float, float]:
    """Robust album z (median + scaled-MAD) -- and the spread used."""
    return calculate_robust_zscore(score, scores, min_count=3)


#: Smallest same-fate cohort that may replace the album pool. Equals
#: ``_compute_album_z``'s ``min_count``: a smaller pool returns 0.0 anyway, so
#: falling back to the album is both safe and honest.
_LB_COHORT_MIN_TRACKS = 3


def _lb_unusable_cohort(
    album_rows: list[dict[str, Any]],
) -> tuple[set[str], list[float]]:
    """Track ids whose ListenBrainz source is unusable, and their scores.

    "Unusable" means zero listens, or the Log-MAD audit REJECTS them against
    this album's own LF/LB pairs — exactly the test ``track_stage`` applies
    when it zeroes the count, so a track classified here is treated the same
    way it was scored.
    """
    unusable: set[str] = set()
    scores: list[float] = []
    if not album_rows:
        return unusable, scores

    try:
        from services.popularity.popularity_config import get_log_ratio_config
        from services.popularity.popularity_math import evaluate_log_ratio_deviation

        cfg = get_log_ratio_config()
        threshold = float(cfg.get("divergence_threshold", 0.85))
        reject_lb_min_lf = int(cfg.get("reject_lb_min_lf", 100))
    except Exception as exc:
        logger.debug("LB cohort config unavailable", error=str(exc))
        threshold, reject_lb_min_lf = None, None

    pairs = [
        (int(r.get("lastfm_listeners") or 0), int(r.get("listenbrainz_listens") or 0))
        for r in album_rows
        if int(r.get("lastfm_listeners") or 0) > 0
        and int(r.get("listenbrainz_listens") or 0) > 0
    ]

    for row in album_rows:
        lb = int(row.get("listenbrainz_listens") or 0)
        if lb <= 0:
            bad = True
        elif pairs and threshold is not None:
            try:
                bad = evaluate_log_ratio_deviation(
                    lastfm_listeners=int(row.get("lastfm_listeners") or 0),
                    listenbrainz_listens=lb,
                    album_lf_lb_pairs=pairs,
                    divergence_threshold=threshold,
                    reject_lb_min_lf=reject_lb_min_lf,
                ) == "REJECT_LB"
            except Exception:
                bad = False
        else:
            bad = False

        if not bad:
            continue
        key = str(row.get("track_id") or row.get("id") or "").strip()
        if key:
            unusable.add(key)
        score = float(row.get("popularity_score") or row.get("final_score") or 0)
        if score > 0:
            scores.append(score)
    return unusable, scores


def _compute_artist_z(score: float, artist_scores: list[float]) -> tuple[float, float]:
    """Robust artist-catalogue z (median + scaled-MAD) -- and the spread used."""
    return calculate_robust_zscore(score, artist_scores, min_count=5)


def _star_epsilon_z(spread: float, epsilon: float | None = None) -> float:
    """Convert the score-point epsilon buffer into z-units for a spread."""
    if not spread or spread <= 0:
        return 0.0
    if epsilon is None:
        epsilon = _live_star_thresholds()["epsilon"]
    return epsilon / spread


def _resolve_navidrome_artist_id(artist: str) -> str | None:
    """Return the real Navidrome artist id for ``artist``, or None."""
    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT artist_id FROM artist_stats "
                    "WHERE LOWER(artist_name) = LOWER(:artist) "
                    "  AND LOWER(artist_id) <> LOWER(:artist) "
                    "LIMIT 1"
                ),
                {"artist": artist},
            ).fetchone()
            found = row_get(row, "artist_id") if row else None
            if found and str(found).strip() and str(found).casefold() != str(artist).casefold():
                return str(found).strip()
    except Exception as exc:
        logger.debug("artist_stats id lookup failed", artist=artist, error=str(exc))

    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT artist_id FROM tracks "
                    "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                    "  AND artist_id IS NOT NULL AND artist_id <> '' "
                    "  AND LOWER(artist_id) <> LOWER(:artist) "
                    "LIMIT 1"
                ),
                {"artist": artist},
            ).fetchone()
            found = row_get(row, "artist_id") if row else None
            if found and str(found).strip() and str(found).casefold() != str(artist).casefold():
                return str(found).strip()
    except Exception as exc:
        logger.debug("tracks id lookup failed", artist=artist, error=str(exc))

    return None


# ---------------------------------------------------------------------------
# Star rating assignment
# ---------------------------------------------------------------------------

def _has_z_standout_source(track: dict[str, Any]) -> bool:
    """Return True when the track's single_sources carry ``popularity_z_standout``."""
    if is_instrumental_track_title(str(track.get("title") or "")):
        return False
    try:
        raw = track.get("single_sources") or ""
        if isinstance(raw, str):
            sources = json.loads(raw) if raw.strip() else []
        else:
            sources = raw
        return any(
            isinstance(s, dict) and str(s.get("source") or "") == "popularity_z_standout"
            for s in (sources or [])
        )
    except Exception as exc:
        logger.debug("single_sources parse failed", title=track.get("title"), error=str(exc))
        return False


def _curve_metric(track: dict[str, Any], fallback: float = 0.0) -> float:
    """The value the album curve ranks on.

    ⚠️ This is deliberately NOT ``popularity_score``. On a regular album
    ``popularity`` and ``final_score`` both carry the per-artist re-map, which
    is NOT monotonic in audience. Measured on the collection report (1,786
    albums, 8+ tracks): ranking on the re-mapped score produced 13,390
    inversions against Last.fm listeners, i.e. a track with MORE listeners
    scoring BELOW one with fewer. Concretely, AC/DC "Back in Black" gave
    931,173 listeners -> 31.1 while 134,444 listeners -> 53.8.

    A curve whose input is non-monotonic assigns tiers by noise, so the curve
    ranks on the ABSOLUTE log score, which is monotonic by construction. Same
    test, ranking on this: 0 inversions.
    """
    try:
        listeners = float(track.get("lastfm_listeners") or 0)
    except (TypeError, ValueError):
        listeners = 0.0
    if listeners <= 0:
        return float(fallback or 0)
    try:
        from services.popularity.popularity_math import (
            calculate_lastfm_popularity_score,
        )

        return calculate_lastfm_popularity_score(int(listeners))
    except Exception:
        return float(fallback or 0)


def _album_curve_rules() -> dict[str, Any]:
    """Album star-curve config, or an empty dict when unavailable."""
    try:
        from helpers.config_helpers import get_album_star_curve_config
        return get_album_star_curve_config()
    except Exception as exc:
        logger.debug("Album star curve config read failed", error=str(exc))
        return {}


class _SortedPool(list):
    """A pool already filtered positive and sorted ascending.

    ⚠️ THIS IS THE WHOLE POINT OF THE TYPE. ``_rank_percentile`` and
    ``_below_percentile`` are called ONCE PER TRACK for the same album and the
    same artist catalogue, and both used to rebuild the list
    (``[float(v) for v in pool if v > 0]``) on every call — O(tracks x catalogue)
    allocations per album, twice over.

    Marking a prepared list lets the helpers skip that rebuild while still
    accepting a raw list from any other caller (tests, one-off calls). ``list``
    subclassing keeps it duck-compatible everywhere a plain list is used.
    """

    __slots__ = ()


def _valid_sorted_pool(pool: Any) -> list[float] | None:
    """*pool* as positive floats ascending, reusing a prepared ``_SortedPool``.

    Filtering and sorting are the expensive part; they must happen ONCE per
    album, not once per track. Returns ``None`` when nothing usable remains.
    """
    if isinstance(pool, _SortedPool):
        return pool
    if not pool:
        return None
    valid = sorted(float(v) for v in pool if float(v or 0) > 0)
    return _SortedPool(valid) if valid else None


def _rank_percentile(score: float, pool: list[float]) -> float | None:
    """Position in ``pool`` measured from the TOP (best = 1.0, worst = 0.0).

    Ties share the rank of the first of them, so equal scores get equal stars.

    ⚠️ ``pool`` IS ASSUMED ALREADY FILTERED AND SORTED ASCENDING when the caller
    passes a list built for repeated use (see ``_album_curve_star``). A raw list
    still works: it is filtered and sorted here.
    """
    valid = _valid_sorted_pool(pool)
    if not valid:
        return None
    if len(valid) == 1:
        return 1.0
    # Number of entries strictly GREATER than ``score``, via bisect: the list is
    # ascending, so everything after the rightmost ``<= score`` is greater.
    above = len(valid) - bisect_right(valid, score)
    rank = above + 1
    return 1.0 - (rank - 1) / (len(valid) - 1)


def _below_percentile(score: float, pool: list[float]) -> float | None:
    """Fraction of ``pool`` strictly below ``score`` (0.0-1.0)."""
    valid = _valid_sorted_pool(pool)
    if not valid:
        return None
    return bisect_left(valid, score) / len(valid)


def _album_curve_star(
    score: float,
    album_pool: list[float],
    artist_scores: list[float],
    raw_listeners: float,
    rules: dict[str, Any],
) -> int | None:
    """Star tier from the track's PERCENTILE inside its album.

    Returns ``None`` when the curve does not apply, so the caller keeps the
    banded z-score result. Two independent gates are applied on top of the
    within-album position:

    1. ``catalogue_cap_*`` — the tier must also sit that far up the ARTIST's
       whole catalogue. A weak album's best track is not a 5★ hit.
    2. ``five_star_min_listeners`` — an absolute reach floor. The catalogue
       percentile is scale-free, so without this a 10-listener track reaches
       5★ by being top-decile of a 10-listener artist.

    Both gates only demote; neither can raise a tier above the curve's.
    """
    if not rules or not rules.get("enabled"):
        return None
    if score <= 0:
        return None

    min_tracks = int(float(rules.get("min_album_tracks") or 3))
    # Prepared once by the caller where possible (see ``_SortedPool``); a raw
    # list is still accepted, just filtered and sorted here.
    valid_album = _valid_sorted_pool(album_pool)
    if not valid_album or len(valid_album) < min_tracks:
        return None

    pos = _rank_percentile(score, valid_album)
    if pos is None:
        return None

    star = 1
    for cut_key, tier in (
        ("curve_5star_percentile", 5),
        ("curve_4star_percentile", 4),
        ("curve_3star_percentile", 3),
        ("curve_2star_percentile", 2),
    ):
        try:
            cut = float(rules.get(cut_key) or 0.0)
        except (TypeError, ValueError):
            cut = 0.0
        if cut > 0 and pos >= cut:
            star = tier
            break

    # Catalogue cap — demotion only.
    catalogue_pos = _below_percentile(score, artist_scores)
    if catalogue_pos is not None:
        for cap_key, tier in (
            ("catalogue_cap_5star", 5),
            ("catalogue_cap_4star", 4),
            ("catalogue_cap_3star", 3),
            ("catalogue_cap_2star", 2),
        ):
            try:
                needed = float(rules.get(cap_key) or 0.0)
            except (TypeError, ValueError):
                needed = 0.0
            if needed <= 0 or star < tier:
                continue
            if catalogue_pos < needed:
                star = max(1, tier - 1)

    # Absolute reach floor for the top tier.
    if star >= 5:
        try:
            floor_listeners = float(rules.get("five_star_min_listeners") or 0.0)
        except (TypeError, ValueError):
            floor_listeners = 0.0
        if floor_listeners > 0 and float(raw_listeners or 0) < floor_listeners:
            star = 4

    return max(1, min(5, star))


#: A dedicated single release is a confirmed single, so its title track cannot
#: be demoted below this tier by the (meaningless) one-or-two-track album pool.
DEDICATED_SINGLE_MIN_STARS = 4


def _single_release_album_base(album_name: str) -> str:
    """Album title with an explicit ``[Single]``/``- Single`` marker removed."""
    text = str(album_name or "").strip()
    text = re.sub(r"[\[(]\s*single\s*[\])]", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*[-–—:]\s*single\s*$", " ", text, flags=re.IGNORECASE)
    return _normalise_essential_title(text)


def _is_title_track_of_single_release(track_title: str, album_name: str) -> bool:
    """True when the track is the named title track of a single release."""
    base = _single_release_album_base(album_name)
    title = _normalise_essential_title(str(track_title or ""))
    return bool(base and title and base == title)


def _dedicated_single_floor_stars(
    track: dict[str, Any],
    *,
    release_type: str,
    release_track_count: int = 0,
    is_compilation: bool = False,
    album_name: str = "",
) -> int:
    """The minimum stars a DEDICATED single release may receive, or 0.

    "Dedicated single" means the RELEASE itself is typed ``single`` (as opposed
    to an album track that was also issued as a single). A one/two-track
    release is confirmed by its release type; a three-track ``[Single]`` is
    confirmed only for the TITLE track, so its B-sides are not minted as 4★.
    """
    if is_compilation:
        return 0
    try:
        primary = normalize_primary_release_type(release_type)
    except Exception:
        primary = str(release_type or "").strip().casefold()
    if primary != "single":
        return 0

    try:
        count = int(release_track_count or 0)
    except (TypeError, ValueError):
        count = 0
    if count > 3:
        return 0
    if count == 3 and not _is_title_track_of_single_release(
        str(track.get("title") or ""), album_name
    ):
        return 0

    # A release type is a classification, not popularity evidence. With no
    # score and no source counts there is nothing to rate; keep the existing
    # "unknown" result rather than minting a 4★ row from metadata alone.
    try:
        _has_evidence = (
            float(track.get("popularity_score") or track.get("final_score") or 0) > 0
            or int(track.get("lastfm_listeners") or 0) > 0
            or int(track.get("listenbrainz_listens") or 0) > 0
        )
    except (TypeError, ValueError):
        _has_evidence = True
    if not _has_evidence:
        return 0

    confidence = str(track.get("single_confidence") or "low").strip().casefold()
    if count > 1 and is_instrumental_track_title(str(track.get("title") or "")):
        # An instrumental B-side does not become a 4★ single merely by
        # sharing the release with the vocal lead.
        return 0
    if count <= 1 or confidence in ("high", "medium", "user"):
        return DEDICATED_SINGLE_MIN_STARS
    return 0


def _album_z_band_star(
    score: float,
    album_scores: list[float],
    reference_scores: list[float] | None = None,
    artist_scores: list[float] | None = None,
    is_live: bool = False,
    single_confidence: str = "low",
    max_stars: int = 5,
    thresholds: dict[str, float] | None = None,
    precomputed_album_z: tuple[float, float] | None = None,
    precomputed_artist_z: tuple[float, float] | None = None,
    prefer_artist_band: bool = False,
) -> int:
    """Album-relative 1-4★ rating from the z-score bands."""
    if score <= 0:
        return 1

    th = thresholds if thresholds is not None else _live_star_thresholds()

    # A SINGLE release is referenced against the ARTIST catalogue even when it
    # happens to carry three or more tracks. Use the artist-z bands rather than
    # the album thresholds, so a merely-average single cannot borrow the
    # album's lower 4★ bar.
    if prefer_artist_band and artist_scores:
        valid_artist = [float(s) for s in artist_scores if float(s or 0) > 0]
        if len(valid_artist) >= 5:
            artist_z, artist_spread = (
                precomputed_artist_z
                if precomputed_artist_z is not None
                else _compute_artist_z(score, valid_artist)
            )
            epsilon = _star_epsilon_z(artist_spread, th["epsilon"])
            if artist_z >= th["star4_artist_z"] - epsilon:
                _requires_single = bool(th.get("live_4star_requires_single", 1.0))
                if (
                    is_live
                    and _requires_single
                    and str(single_confidence or "low").strip().casefold()
                    not in ("high", "medium", "user")
                ):
                    return min(3, int(max_stars))
                return min(4, int(max_stars))
            if artist_z >= th["star3_album_z"] - epsilon:
                return min(3, int(max_stars))
            if artist_z >= th["star2_album_z"] - epsilon:
                return min(2, int(max_stars))
            return 1

    valid = [
        float(s) for s in
        (reference_scores if reference_scores is not None else album_scores or [])
        if float(s or 0) > 0
    ]
    if len(valid) < 3:
        # A SINGLE/EP RELEASE (1-2 track album) has no album distribution; the
        # album z is 0.0 by construction. Rate the base band against the
        # artist's catalogue when it is large enough to be one.
        if artist_scores:
            valid_artist = [
                float(s) for s in artist_scores if float(s or 0) > 0
            ]
            if len(valid_artist) >= 5:
                artist_z, artist_spread = (
                    precomputed_artist_z
                    if precomputed_artist_z is not None
                    else _compute_artist_z(score, valid_artist)
                )
                epsilon = _star_epsilon_z(artist_spread, th["epsilon"])
                if artist_z >= th["star4_artist_z"] - epsilon:
                    return min(4, int(max_stars))
                if artist_z >= th["star3_album_z"] - epsilon:
                    return min(3, int(max_stars))
                if artist_z >= th["star2_album_z"] - epsilon:
                    return min(2, int(max_stars))
                return 1
        return min(3, int(max_stars))

    album_z, spread = (
        precomputed_album_z
        if precomputed_album_z is not None
        else _compute_album_z(score, valid)
    )
    epsilon = _star_epsilon_z(spread, th["epsilon"])

    artist_eligible_4star = True
    if artist_scores:
        valid_artist = [float(s) for s in artist_scores if float(s or 0) > 0]
        if len(valid_artist) >= 5 and len(valid_artist) > len(valid):
            artist_z, artist_spread = (
                precomputed_artist_z
                if precomputed_artist_z is not None
                else _compute_artist_z(score, valid_artist)
            )
            artist_eligible_4star = artist_z >= th["star4_artist_z"] - _star_epsilon_z(artist_spread, th["epsilon"])

    if is_live and album_z >= th["star4_album_z"] - epsilon:
        _requires_single = bool(th.get("live_4star_requires_single", 1.0))
        if _requires_single and str(single_confidence or "low").strip().casefold() not in ("high", "medium", "user"):
            return min(3, int(max_stars))

    if album_z >= th["star4_album_z"] - epsilon and artist_eligible_4star:
        return min(4, int(max_stars))
    if album_z >= th["star3_album_z"] - epsilon:
        return min(3, int(max_stars))
    if album_z >= th["star2_album_z"] - epsilon:
        return min(2, int(max_stars))
    return 1


def _live_album_stars(
    track: dict[str, Any],
    score: float,
    album_scores: list[float],
    artist_scores: list[float],
    single_confidence: str,
    organic: bool,
    album_lf_listeners: list[float] | None = None,
    album_lb_listens: list[float] | None = None,
    thresholds: dict[str, float] | None = None,
    precomputed_album_z: tuple[float, float] | None = None,
    precomputed_artist_z: tuple[float, float] | None = None,
) -> tuple[int, str]:
    """Star rating for a track on a LIVE album, driven by artist-z."""
    rules = _live_album_rules()
    max_stars = int(rules["max_stars"])
    th = thresholds if thresholds is not None else _live_star_thresholds()

    valid_artist = [float(s) for s in (artist_scores or []) if float(s or 0) > 0]
    if len(valid_artist) < int(rules["min_catalogue"]):
        band = _album_z_band_star(
            score,
            album_scores,
            reference_scores=album_scores,
            artist_scores=artist_scores,
            is_live=True,
            single_confidence=single_confidence,
            max_stars=max_stars,
            thresholds=th,
            precomputed_album_z=precomputed_album_z,
            precomputed_artist_z=precomputed_artist_z,
        )
        return min(band, max_stars), f"thin_catalogue(n={len(valid_artist)})"

    artist_z, artist_spread = (
        precomputed_artist_z
        if precomputed_artist_z is not None
        else _compute_artist_z(score, valid_artist)
    )
    album_z, _album_spread = (
        precomputed_album_z
        if precomputed_album_z is not None
        else _compute_album_z(score, album_scores)
    )

    epsilon_z = _star_epsilon_z(artist_spread, th["epsilon"])

    stars, reason = live_album_star_from_artist_z(
        artist_z,
        album_z,
        mode=str(rules["mode"]),
        single_confidence=single_confidence,
        organic=organic,
        star5_z=float(rules["artist_z_star5"]),
        star4_z=float(rules["artist_z_star4"]),
        star3_z=float(rules["artist_z_star3"]),
        star2_z=float(rules["artist_z_star2"]),
        album_z_gate=float(rules["album_z_gate"]),
        promote_artist_z_min=float(rules["promote_artist_z_min"]),
        default_max=max_stars,
        epsilon_z=epsilon_z,
    )

    if stars >= 5 and str(single_confidence or "").strip().casefold() != "user":
        _ratio_ok, _ratio_reason = _album_ratio_standout_ok(
            track,
            album_lf_listeners=album_lf_listeners,
            album_lb_listens=album_lb_listens,
            live=True,
        )
        track["_ratio_5star_reason"] = _ratio_reason
        if not _ratio_ok:
            stars = 4
            reason = f"{reason}+ratio_gate_failed"

    return stars, reason


def _album_top_genres(
    album_tracks: list[dict[str, Any]] | None,
    *,
    max_genres: int = 3,
) -> list[str]:
    """Aggregates all genres for an album, prioritizing accurate tags."""
    if not album_tracks:
        return []

    from services.enrichment.genre_aggregation_service import (
        _parse_genre_input,
        aggregate_genres,
        is_propagatable_genre,
    )

    album_source_map: dict[str, list[str]] = {}
    from services.enrichment.genre_sources import GENRE_EVIDENCE_SOURCES

    _source_cols = list(GENRE_EVIDENCE_SOURCES)

    for _at in album_tracks:
        if not isinstance(_at, dict):
            continue
        for _src, _col in _source_cols:
            raw = _at.get(_col)
            if not raw:
                continue
            _parsed_list = _parse_genre_input(raw)
            if not isinstance(_parsed_list, list):
                continue
            for _g in _parsed_list:
                if isinstance(_g, dict):
                    _g = _g.get("name") or ""
                _name = str(_g or "").strip()
                if _name:
                    album_source_map.setdefault(_src, []).append(_name)

    if not album_source_map:
        return []

    try:
        top = aggregate_genres(album_source_map, max_genres=max_genres)
        return [g for g in top if is_propagatable_genre(g)]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Compilation track-artist catalogue helpers
# ---------------------------------------------------------------------------

def _compilation_track_artist(track: dict[str, Any]) -> str:
    """Return the CREDITED recording artist for a compilation track."""
    return str(track.get("artist") or track.get("album_artist") or "").strip()


#: Album-artist values that mean "this folder is a compilation", independent
#: of any type tag or title keyword.
_VA_ALBUM_ARTIST_NAMES = frozenset({
    "various artists", "various", "va", "v/a",
    "compilation", "soundtrack", "soundtracks",
})

#: Credited "artists" that name no real performer and therefore cannot have
#: an online chart: the VA placeholders above plus generic unknowns. Bracket
#: credits like ``[dialogue]`` are handled by shape, not by name.
_UNRATABLE_TRACK_ARTISTS = _VA_ALBUM_ARTIST_NAMES | frozenset({
    "unknown artist", "unknown", "none", "n/a", "not available",
})

_MULTI_ARTIST_CREDIT_RE = re.compile(
    r"[,&/]|\s+(?:and|with|feat\.?|ft\.?|featuring)\s+",
    re.IGNORECASE,
)


def _is_online_rankable_artist(name: str) -> bool:
    """True when ``name`` could plausibly be a real, chartable artist."""
    text_val = str(name or "").strip()
    if not text_val:
        return False
    if text_val.startswith("[") and text_val.endswith("]"):
        return False
    return text_val.casefold() not in _UNRATABLE_TRACK_ARTISTS


def _online_catalogue_stars(
    *,
    credited_artist: str,
    track_title: str,
    rules: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Rate a compilation track by its RANK in the artist's ONLINE catalogue."""
    detail: dict[str, Any] = {"source": "none"}
    if not bool(rules.get("enabled", 1)):
        return 0, detail

    if not _is_online_rankable_artist(credited_artist):
        return 0, {"source": "pseudo_artist"}

    candidates: list[str] = []
    _seen_candidates: set[str] = set()

    def _add_candidate(value: str) -> None:
        text_value = str(value or "").strip()
        key = text_value.casefold()
        if text_value and key not in _seen_candidates:
            _seen_candidates.add(key)
            candidates.append(text_value)

    _add_candidate(credited_artist)
    try:
        if _MULTI_ARTIST_CREDIT_RE.search(credited_artist):
            from services.popularity.popularity_matching import (
                get_artist_lookup_candidates,
                get_primary_artist_preserve_case,
            )

            for candidate in get_artist_lookup_candidates(credited_artist):
                _add_candidate(candidate)
            _add_candidate(get_primary_artist_preserve_case(credited_artist))
            for part in _MULTI_ARTIST_CREDIT_RE.split(credited_artist):
                _add_candidate(part)
    except Exception as exc:
        logger.debug("Artist candidate expansion failed", artist=credited_artist, error=str(exc))

    try:
        from services.popularity.popularity_sources import get_online_artist_track_rank

        rank_info: dict[str, Any] = {}
        matched_candidate = ""
        _min_catalogue = int(rules.get("min_catalogue_size", 5))
        for candidate in candidates:
            try:
                _info = get_online_artist_track_rank(candidate, track_title) or {}
            except Exception as exc:
                logger.debug(
                    "Online catalogue rank lookup failed",
                    artist=candidate, title=track_title, error=str(exc),
                )
                continue
            if int(_info.get("rank") or 0) > 0 and int(_info.get("total") or 0) >= _min_catalogue:
                rank_info = _info
                matched_candidate = candidate
                break
            if not rank_info:
                rank_info = _info
        if not rank_info:
            rank_info = {"source": "none"}
        if matched_candidate and matched_candidate != credited_artist:
            logger.info(
                "Online catalogue resolved via a credited artist within the credit",
                credited_artist=credited_artist,
                matched_artist=matched_candidate,
                title=track_title,
            )
    except Exception as exc:
        logger.debug(
            "Online catalogue rank lookup failed",
            artist=credited_artist, title=track_title, error=str(exc),
        )
        return 0, detail

    total = int(rank_info.get("total") or 0)
    rank = int(rank_info.get("rank") or 0)
    detail = dict(rank_info)

    if rank <= 0 or total < int(rules.get("min_catalogue_size", 5)):
        return 0, detail

    percentile = float(rank_info.get("percentile") or 1.0)

    if rank == 1 or percentile <= float(rules.get("rank_percentile_5star", 0.02)):
        stars = 5
    elif percentile <= float(rules.get("rank_percentile_4star", 0.10)):
        stars = 4
    elif percentile <= float(rules.get("rank_percentile_3star", 0.35)):
        stars = 3
    elif percentile <= float(rules.get("rank_percentile_2star", 0.65)):
        stars = 2
    else:
        stars = 1

    detail["stars"] = stars
    return stars, detail


def _resolve_compilation_flags(
    *,
    album_results: list[dict[str, Any]],
    artist: str,
    album: str,
) -> tuple[bool, bool]:
    """Best-effort ``(is_compilation, is_va_compilation)`` from local data.

    ⚠️ The STORED ``is_compilation`` column is read FIRST. This function only
    re-derives the verdict when no row carries the flag, because everything it
    re-derives from — the type tag, a generic album-artist name, the title —
    was already consulted once when the column was written. Re-deriving from
    scratch meant a compilation recorded as one could come back from the
    resolution as a STUDIO album: the star pass then applied the era 5★ slot
    cap (peak 4 / solid 3 / minor 2), so such an album could never hold more
    than a handful of 5★ tracks, which is precisely what compilations are
    exempt from. Most visible on the Star Rating Resync, whose rows carry the
    column but no way to re-read the album type.
    """
    row = album_results[0] if album_results else {}
    from services.catalog.album_classification_service import (
        classify_compilation_category,
        joined_album_type,
    )

    type_text = joined_album_type(row)
    album_artist = str(row.get("album_artist") or artist or "").strip()
    generic_artist = album_artist.casefold() in _VA_ALBUM_ARTIST_NAMES

    try:
        category = classify_compilation_category(
            artist=artist,
            album=album,
            tracks=album_results,
            album_artist=album_artist,
            type_text=type_text,
        ) or ""
    except Exception as exc:
        logger.debug(
            "Compilation classification failed",
            artist=artist, album=album, error=str(exc),
        )
        category = ""

    if category:
        return True, category == "va"
    if generic_artist:
        return True, True

    # ── The stored verdict ────────────────────────────────────────────────
    # ``album_stage`` sets this column for every release whose matched type
    # carries ``+compilation`` / ``+soundtrack``, and the scan runner passes
    # the same verdict down. A row that says it is a compilation outranks a
    # heuristic that comes back empty. Checked AFTER the VA and type paths so
    # the VA subtype is still recovered where the evidence exists.
    if any(int(r.get("is_compilation") or 0) for r in album_results):
        return True, False

    # ⚠️ NO TITLE FALLBACK FOR COMPILATION.
    #
    # This read: if there is no type text at all AND the title looks like a
    # greatest-hits record, treat it as a single-artist compilation. Removed on
    # request — the same token match promoted real studio albums ("Best of Both
    # Worlds", "Collection", Alien Ant Farm's "ANThology") onto the
    # artist-catalogue rating ladder:
    #
    #     "I'm happy to remove the manual lookup and ignore compilation with no
    #      musicbrainz data."
    #
    # An album with no type evidence is rated as the studio album it most likely
    # is. ``classify_compilation_category`` above still returns a real verdict
    # whenever a type tag exists, which is the case that matters.
    return False, False


def compute_track_artist_scores(
    track_artist: str,
    scan_results: list[dict[str, Any]],
    *,
    exclude_album: str | None = None,
) -> list[float]:
    """Build the credited track artist's catalogue score distribution."""
    artist_key = str(track_artist or "").strip().casefold()
    if not artist_key:
        return []

    exclude_key = str(exclude_album or "").strip().casefold()

    scanned_keys: set[tuple[str, str]] = set()
    scores: list[float] = []

    for result in scan_results:
        result_artist = str(result.get("artist") or "").strip().casefold()
        if result_artist != artist_key:
            continue

        score = float(result.get("popularity_score") or result.get("final_score") or 0)
        if score <= 0 or bool(result.get("exclude_from_stats")):
            continue

        result_album = str(result.get("album") or "").strip().casefold()
        scanned_keys.add(
            (
                result_album,
                _normalise_essential_title(str(result.get("title") or "")),
            )
        )
        if exclude_key and result_album == exclude_key:
            continue

        scores.append(score)

    db_rows: list[tuple[str, float]] = []
    try:
        from services.catalog.album_classification_service import is_bonus_track_title

        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT title, album, COALESCE(NULLIF(raw_score, 0), final_score) AS final_score FROM tracks "
                    "WHERE LOWER(TRIM(artist)) = LOWER(TRIM(:artist)) "
                    "AND COALESCE(NULLIF(raw_score, 0), final_score) > 0"
                ),
                {"artist": track_artist},
            ).fetchall() or []

        for row in rows:
            title = str(row_get(row, "title") or "").strip()
            album = str(row_get(row, "album") or "").strip()
            score = float(row_get(row, "raw_score") or row_get(row, "final_score") or 0)

            if score <= 0 or is_bonus_track_title(title):
                continue

            if exclude_key and album.casefold() == exclude_key:
                continue

            key = (album.casefold(), _normalise_essential_title(title))
            if key in scanned_keys:
                continue

            db_rows.append((album, score))
    except Exception as exc:
        logger.debug("Track-artist catalogue fetch failed", artist=track_artist, error=str(exc))

    try:
        from services.popularity.popularity_math import reanchor_scores_to_album_relative
        scores.extend(reanchor_scores_to_album_relative(db_rows))
    except Exception as exc:
        logger.debug("Track-artist catalogue re-anchor failed", artist=track_artist, error=str(exc))
        scores.extend(score for _album, score in db_rows)

    return [float(s) for s in scores if float(s or 0) > 0]


def _build_compilation_track_artist_scores(
    album_results: list[dict[str, Any]],
    *,
    exclude_album: str | None = None,
) -> dict[str, list[float]]:
    """Build one score distribution per credited artist on a compilation."""
    credited_artists = {
        _compilation_track_artist(track)
        for track in album_results
        if _compilation_track_artist(track)
    }

    score_map: dict[str, list[float]] = {}
    for credited_artist in credited_artists:
        score_map[credited_artist.casefold()] = compute_track_artist_scores(
            credited_artist,
            album_results,
            exclude_album=exclude_album,
        )
    return score_map


def _compilation_absolute_ladder_stars(
    score: float,
    raw_lf: float,
    is_verified_single: bool,
    rules: dict[str, Any] | None = None,
) -> int:
    """The ABSOLUTE star ladder for a compilation track, with no rank input.

    ⭐⭐ This is the "how popular is this song in absolute terms" answer, as
    opposed to the artist-catalogue percentile's "how popular is it for this
    artist". It is used two ways:

    * as the fallback when no catalogue/online rank is available at all;
    * as the destination when a scale-free rank is DEMOTED by an evidence bar
      (see the 4★ guard in ``_assign_stars``), so a track with no popularity
      evidence lands on the tier its evidence actually supports rather than
      on "one below the rank it was given".
    * as the CAP when ``catalogue_is_cap_only`` is set, so a rank alone can
      never grant a tier the absolute evidence does not support.

    Extracted so those paths cannot drift apart, and configuration-driven so
    the rungs can be re-spaced without editing code (see the measured spacing
    defect in ``get_compilation_ladder_config``).
    """
    if is_verified_single:
        if score >= 55.0 or raw_lf >= 1_000_000:
            return 5
        if score >= 45.0 or raw_lf >= 250_000:
            return 4
        if score >= 30.0 or raw_lf >= 50_000:
            return 3
        if score >= 15.0 or raw_lf >= 10_000:
            return 2
        return 1

    # Configured rungs take over only when the ladder is explicitly enabled;
    # otherwise the shipped thresholds keep the current rating.
    if rules and rules.get("enabled"):
        for tier, key in (
            (5, "five_star_listeners"),
            (4, "four_star_listeners"),
            (3, "three_star_listeners"),
            (2, "two_star_listeners"),
        ):
            try:
                need = float(rules.get(key) or 0.0)
            except (TypeError, ValueError):
                need = 0.0
            if need > 0 and raw_lf >= need:
                return tier
        return 1

    if score >= 95.0 or raw_lf >= 1_500_000:
        return 5
    if score >= 85.0 or raw_lf >= 500_000:
        return 4
    if score >= 70.0 or raw_lf >= 75_000:
        return 3
    if score >= 35.0 or raw_lf >= 10_000:
        return 2
    return 1


def _assign_stars_uncapped(
    track: dict[str, Any],
    album_scores: list[float],
    artist_scores: list[float],
    album_lf_listeners: list[float] | None = None,
    album_lb_listens: list[float] | None = None,
    popularity_only: bool = False,
    album_model: dict[str, Any] | None = None,
    is_compilation: bool = False,
    artist_listen_distribution: list[float] | None = None,
    is_va_compilation: bool = False,
    is_live_album: bool = False,
    source_unusable: bool = False,
    cohort_scores: list[float] | None = None,
    compilation_raw_scores: list[float] | None = None,
    *,
    thresholds: dict[str, float] | None = None,
    organic_floor: tuple[float, float] | None = None,
    force_star_percentiles: tuple[float, float] | None = None,
    compilation_online_rules: dict[str, Any] | None = None,
    album_curve_rules: dict[str, Any] | None = None,
    album_curve_pool: list[float] | None = None,
    # ⚠️ The ARTIST-catalogue reference for the album curve, in curve-metric
    # space, precomputed once per album by the caller.
    #
    # ``_album_curve_star`` only consumes this list through an ordinal
    # percentile, and the transformation is a pure function of ``artist_scores``
    # — which is CONSTANT for every track of a non-compilation album. Rebuilding
    # it per track meant ``tracks x catalogue`` calls to ``_curve_metric`` (each
    # with its own lazy import) for an identical answer.
    #
    # ``None`` keeps the inline path for direct callers and tests.
    album_curve_artist_pool: list[float] | None = None,
    compilation_ladder_rules: dict[str, Any] | None = None,
    release_type: str = "",
    release_track_count: int = 0,
) -> int:
    """Assign 1-5 star rating to a single track."""
    score = float(track.get("popularity_score") or track.get("final_score") or 0)
    single_confidence = str(track.get("single_confidence") or "low").strip().casefold()

    _release_type = str(
        release_type
        or track.get("detected_album_type")
        or track.get("album_type")
        or track.get("musicbrainz_albumtype")
        or track.get("spotify_album_type")
        or ""
    )
    try:
        _is_single_release = normalize_primary_release_type(_release_type) == "single"
    except Exception:
        _is_single_release = "single" in _release_type.casefold()
    _dedicated_single_min = _dedicated_single_floor_stars(
        track,
        release_type=_release_type,
        release_track_count=release_track_count,
        is_compilation=is_compilation,
        album_name=str(track.get("album") or track.get("album_name") or ""),
    )

    track.pop("_era_5star", None)
    track.pop("_force_floor", None)
    track.pop("_dedicated_single_floor", None)
    track.pop("_live_reason", None)
    track.pop("_ratio_5star_reason", None)
    track.pop("_computed_album_z", None)
    track.pop("_computed_artist_z", None)
    # The pre-pass flag ``_global_5star_locked`` is INPUT and is never
    # mutated here, so a re-rate (provisional -> reconciled) sees the same
    # lock. Whether the lock was actually HONOURED is recorded separately in
    # ``_lock_honoured``, which is what the slot/short-track caps read.
    track.pop("_lock_honoured", None)
    for _stale_key in [k for k in track if str(k).startswith("_compilation_")]:
        track.pop(_stale_key, None)

    is_live = (
        bool(track.get("is_live"))
        or bool(track.get("album_context_live"))
        or is_live_or_alternate_track_title(track.get("title"))
    )

    th = thresholds if thresholds is not None else _live_star_thresholds()

    if organic_floor is not None:
        _org_score, _org_listeners = organic_floor
    else:
        try:
            from services.popularity.popularity_config import get_single_organic_floor
            _org_score, _org_listeners = get_single_organic_floor()
        except Exception as exc:
            logger.debug("Organic floor config read failed, using defaults", error=str(exc))
            _org_score, _org_listeners = 45.0, 1000.0

    organic = score >= _org_score or int(track.get("lastfm_listeners") or 0) >= _org_listeners

    _cohort_pool = list(cohort_scores or [])
    _use_lb_cohort = (
        bool(source_unusable)
        and not is_compilation
        and len(_cohort_pool) >= _LB_COHORT_MIN_TRACKS
    )
    _album_pool = _cohort_pool if _use_lb_cohort else album_scores

    _small_album_pool = (
        len([s for s in _album_pool if float(s or 0) > 0])
        < _LB_COHORT_MIN_TRACKS
    )
    if is_compilation or _small_album_pool or _is_single_release:
        album_z, album_spread = _compute_artist_z(score, artist_scores)
        artist_z, artist_spread = album_z, album_spread
    else:
        album_z, album_spread = _compute_album_z(score, _album_pool)
        artist_z, artist_spread = _compute_artist_z(score, artist_scores)

    # Cache the exact z-scores that rated this track so downstream sorting
    # and logging in post_album_star_ratings do not recompute or drift.
    track["_computed_album_z"] = album_z
    track["_computed_artist_z"] = artist_z

    if single_confidence == "user":
        track["_lock_honoured"] = True
        return 5

    popularity_marked = bool(track.get("popularity_marked"))
    if is_instrumental_track_title(str(track.get("title") or "")):
        popularity_marked = False

    if is_live_album and not is_compilation:
        live_stars, live_reason = _live_album_stars(
            track,
            score,
            _album_pool,
            artist_scores,
            single_confidence,
            organic,
            album_lf_listeners=album_lf_listeners,
            album_lb_listens=album_lb_listens,
            thresholds=th,
            precomputed_album_z=(album_z, album_spread),
            precomputed_artist_z=(artist_z, artist_spread),
        )
        track["_live_reason"] = live_reason
        if _dedicated_single_min and live_stars < _dedicated_single_min:
            logger.debug(
                "Dedicated single release floor applied",
                title=track.get("title"), release_type=_release_type,
                stars=f"{live_stars}★ → {_dedicated_single_min}★",
            )
            live_stars = _dedicated_single_min
            track["_dedicated_single_floor"] = True
            track["_force_floor"] = max(
                int(track.get("_force_floor") or 0), _dedicated_single_min
            )
        if live_stars >= 5:
            track["_era_5star"] = True
        return live_stars

    # ⚠️ `popularity_only` EXCLUDES this branch, and that is a pinned contract
    # (tests/test_locked_five_star_not_revoked.py
    # ::test_popularity_only_still_skips_the_lock_branch).
    #
    # The consequence is severe and worth knowing: because the same mode also
    # blocks `is_standout` and the forced-percentile floor, and
    # ``_album_z_band_star`` caps at 4★, a POPULARITY-ONLY scan cannot produce a
    # 5★ for a studio-album track at all. Probed: locked+normal → 5★,
    # locked+popularity_only → 4★, nothing else reached 5★.
    #
    # So a popularity-only scan rates the whole library with a 4★ ceiling on
    # regular albums. The artist pre-pass still sets and logs
    # ``GLOBAL 5★ LOCKED`` in that mode, so the log and the stored rating
    # disagree by design — ``scan_stage_runner`` now says so in the log line.
    if track.get("_global_5star_locked") and not popularity_only and not is_compilation:
        if not is_live and organic:
            _epsilon_alb = _star_epsilon_z(album_spread, th["epsilon"])
            _epsilon_art = _star_epsilon_z(artist_spread, th["epsilon"])
            _clears_5star_bounds = (
                album_z >= th["star5_album_z"] - _epsilon_alb
                and artist_z >= th["star5_artist_z"] - _epsilon_art
            )
            if _clears_5star_bounds:
                track["_lock_honoured"] = True
                track["_ratio_5star_reason"] = "lock_bypasses_album_shape_gate"
                return 5
            track["_force_floor"] = 4
            return 4

    z_standout_source = _has_z_standout_source(track)
    if z_standout_source:
        _verify_z = 0.0
        if album_lf_listeners is not None and album_lb_listens is not None:
            _verify_z = composite_listener_z(
                float(track.get("lastfm_listeners") or 0),
                float(track.get("listenbrainz_listens") or 0),
                artist=track.get("artist"),
                album=track.get("album"),
                album_lf_listeners=album_lf_listeners,
                album_lb_listens=album_lb_listens,
            )
        if _verify_z and _verify_z < th["listener_5star_z"]:
            z_standout_source = False

    is_standout = (
        album_z >= th["star5_album_z"] - _star_epsilon_z(album_spread, th["epsilon"])
        and artist_z >= th["star5_artist_z"] - _star_epsilon_z(artist_spread, th["epsilon"])
        and (popularity_marked or z_standout_source)
    )

    _force_stars: int | None = None
    if (
        not is_live
        and not is_compilation
        and not is_instrumental_track_title(str(track.get("title") or ""))
        and artist_listen_distribution
        and not popularity_only
    ):
        try:
            if force_star_percentiles is not None:
                _force5_pct, _force4_pct = force_star_percentiles
            else:
                from services.popularity.popularity_config import get_artist_force_star_percentiles
                _force5_pct, _force4_pct = get_artist_force_star_percentiles()
            _track_listens = float(track.get("lastfm_listeners") or 0)
            if _track_listens > 0 and (_force5_pct > 0 or _force4_pct > 0):
                _valid = [float(v) for v in artist_listen_distribution if float(v or 0) > 0]
                if len(_valid) >= 5:
                    _rank = sum(1 for v in _valid if v > _track_listens) + 1
                    _pct = _rank / len(_valid)
                    if _force5_pct > 0 and _pct <= _force5_pct:
                        _force_stars = 5
                    elif _force4_pct > 0 and _pct <= _force4_pct:
                        _force_stars = 4
        except Exception as exc:
            logger.debug("Force-star percentile check failed", title=track.get("title"), error=str(exc))
            _force_stars = None

    if _force_stars is not None:
        track["_force_floor"] = _force_stars
        return _force_stars

    if is_compilation:
        raw_lf = float(track.get("lastfm_listeners") or 0)
        raw_lb = float(track.get("listenbrainz_listens") or 0)
        # Absolute-reach evidence. Last.fm is preferred when it has a count;
        # with Last.fm disabled (or genuinely missing) ListenBrainz is the only
        # absolute evidence available, and treating it as zero silently demoted
        # well-supported compilation tracks (the "LB is present, LF is off"
        # report). The score bar is still applied independently.
        if raw_lf > 0:
            raw_absolute, absolute_source = raw_lf, "lastfm"
        elif raw_lb > 0:
            raw_absolute, absolute_source = raw_lb, "listenbrainz"
        else:
            raw_absolute, absolute_source = 0.0, "none"
        is_verified_single = single_confidence in ("high", "medium", "user")

        valid_catalogue_scores = [
            float(v) for v in (artist_scores or []) if float(v or 0) > 0
        ]

        if compilation_online_rules is not None:
            _online_rules = compilation_online_rules
        else:
            try:
                from helpers.config_helpers import get_compilation_online_catalogue_config
                _online_rules = get_compilation_online_catalogue_config()
            except Exception as exc:
                logger.debug("Compilation online config read failed", error=str(exc))
                _online_rules = {}

        # The ABSOLUTE rungs and whether the artist-catalogue rank may grant or
        # only cap a tier. Read once per track; the caller may pre-resolve it.
        if compilation_ladder_rules is not None:
            _ladder_rules = compilation_ladder_rules
        else:
            try:
                from helpers.config_helpers import get_compilation_ladder_config
                _ladder_rules = get_compilation_ladder_config()
            except Exception as exc:
                logger.debug("Compilation ladder config read failed", error=str(exc))
                _ladder_rules = {}

        try:
            _min_local = int(float(_online_rules.get("min_local_catalogue") or 5.0))
        except (TypeError, ValueError):
            _min_local = 5

        has_usable_catalogue = (
            not is_va_compilation and len(valid_catalogue_scores) >= _min_local
        )

        if has_usable_catalogue:
            catalogue_z = artist_z
            _epsilon_z = _star_epsilon_z(artist_spread, th["epsilon"])

            if catalogue_z >= th["star5_artist_z"] - _epsilon_z:
                comp_stars = 5
            elif catalogue_z >= th["star4_artist_z"] - _epsilon_z:
                comp_stars = 4
            elif catalogue_z >= 0.0 - _epsilon_z:
                comp_stars = 3
            elif catalogue_z >= th["star2_album_z"] - _epsilon_z:
                comp_stars = 2
            else:
                comp_stars = 1

            if is_verified_single and organic and not popularity_only:
                comp_stars = max(comp_stars, 3)

            track["_compilation_rating_mode"] = "track_artist_catalogue"
            track["_compilation_artist_z"] = catalogue_z
        else:
            _online_stars = 0
            _online_detail: dict[str, Any] = {"source": "none"}
            try:
                _online_stars, _online_detail = _online_catalogue_stars(
                    credited_artist=_compilation_track_artist(track),
                    track_title=str(track.get("title") or ""),
                    rules=_online_rules,
                )
            except Exception as exc:
                logger.debug(
                    "Online catalogue rating failed",
                    artist=_compilation_track_artist(track),
                    title=track.get("title"), error=str(exc),
                )

            if _online_stars > 0:
                comp_stars = _online_stars
                if is_verified_single and organic and not popularity_only:
                    comp_stars = max(comp_stars, 3)

                # ⭐⭐ THE RANK MAY CAP, NOT GRANT.
                #
                # `_online_catalogue_stars` ranks the track inside its OWN
                # artist's catalogue, so "#1 of 9 songs" reached 5★. Measured
                # on the collection: stored 5★ tracks exist at 26 and 60
                # Last.fm listeners. Being the biggest song of a tiny artist
                # is not a hit.
                #
                # With `catalogue_is_cap_only` the rank can still DEMOTE ("this
                # is not even 60th percentile for this artist") but can never
                # promote past what absolute reach supports.
                if (
                    _ladder_rules
                    and _ladder_rules.get("enabled")
                    and _ladder_rules.get("catalogue_is_cap_only")
                ):
                    _absolute_cap = _compilation_absolute_ladder_stars(
                        score, raw_absolute,
                        is_verified_single=bool(is_verified_single and organic and not popularity_only),
                        rules=_ladder_rules,
                    )
                    if _absolute_cap < comp_stars:
                        logger.info(
                            "Compilation rank capped by absolute reach",
                            title=track.get("title"),
                            artist=_compilation_track_artist(track),
                            rank_stars=comp_stars,
                            absolute_cap=_absolute_cap,
                            absolute_reach=int(raw_absolute),
                            reach_source=absolute_source,
                            lastfm_listeners=int(raw_lf),
                            listenbrainz_listens=int(raw_lb),
                        )
                        track["_compilation_rank_capped"] = _absolute_cap
                        comp_stars = _absolute_cap

                track["_compilation_rating_mode"] = "track_artist_online_catalogue"
                track["_compilation_artist_z"] = None
                track["_compilation_online_rank"] = int(_online_detail.get("rank") or 0)
                track["_compilation_online_total"] = int(_online_detail.get("total") or 0)
                track["_compilation_online_percentile"] = float(
                    _online_detail.get("percentile") or 0.0
                )
                track["_compilation_online_source"] = str(_online_detail.get("source") or "")
                logger.debug(
                    "Compilation track rated on artist's online catalogue",
                    title=track.get("title"),
                    artist=_compilation_track_artist(track),
                    rank=int(_online_detail.get("rank") or 0),
                    total=int(_online_detail.get("total") or 0),
                    percentile=round(float(_online_detail.get("percentile") or 0.0), 4),
                    stars=comp_stars,
                )
            elif is_verified_single and not popularity_only:
                comp_stars = _compilation_absolute_ladder_stars(
                    score, raw_absolute, is_verified_single=True, rules=_ladder_rules,
                )
            else:
                comp_stars = _compilation_absolute_ladder_stars(
                    score, raw_absolute, is_verified_single=False, rules=_ladder_rules,
                )

            if _online_stars <= 0:
                track["_compilation_rating_mode"] = "absolute_thin_catalogue_fallback"
                track["_compilation_artist_z"] = None

        track["_compilation_catalogue_size"] = len(valid_catalogue_scores)

        # Two absolute guards on the compilation tier (re-using _online_rules)
        try:
            _min_score = float(_online_rules.get("top_tier_min_score") or 0.0)
            _min_listeners = float(_online_rules.get("top_tier_min_listeners") or 0.0)
        except (TypeError, ValueError):
            _min_score, _min_listeners = 0.0, 0.0

        # ⚠️ VA COMPILATIONS ONLY.
        #
        # These absolute bars exist because a VA compilation's rank is a
        # percentile inside the CREDITED artist's ONLINE chart — scale-free
        # evidence that "#1 of 9 songs" satisfies. A single-artist compilation
        # (greatest hits / covers record) is rated on the artist's OWN
        # catalogue bands (CAT-Z), the model that lets a best-of produce a
        # normal spread; the listener floor belongs to the online model.
        #
        # Applying it here demoted every 5★ candidate on Feuerschwanz
        # "Todsünden" (a single-artist covers album): the CAT-Z top five all
        # cleared the score bar, but their own Last.fm reach is 7.6k-25.3k, so
        # the album could not produce a single 5★. "The compilation guard is
        # only meant to be for Various Artist compilations, not artist
        # compilations."
        if (
            is_va_compilation
            and comp_stars >= 5
            and (_min_score > 0 or _min_listeners > 0)
        ):
            # ⚠️⚠️ CONJUNCTION, NOT DISJUNCTION — a documented reversal.
            #
            # This was an ``or``: "clear EITHER the score bar OR the listener
            # bar". That reads as two alternative ways to be a hit, but only one
            # of them is an ABSOLUTE measurement:
            #
            #   * ``raw_lf`` (lastfm_listeners) is absolute reach;
            #   * ``score`` here is ``popularity_score``, which on a compilation
            #     has already been through the per-track-artist remap and is
            #     therefore SCALE-FREE — it says "popular for THIS artist", not
            #     "popular".
            #
            # Because a scale-free score almost always clears 55, the ``or``
            # made the listener bar unreachable. Measured on "Triple J's
            # Hottest 100 (1996)": Pearl Jam's "Leaving Here" (19,396 Last.fm
            # listeners) held 5★ on score 70.27, and 26 of the 100 tracks were
            # 5★. The guard only ever fired for tracks that failed BOTH bars —
            # e.g. "Waiting for a Star to Fall" (175,111 listeners, score 49.5).
            #
            # Requiring BOTH is the honest reading of "a top-tier track": a hit
            # for its artist AND a hit in absolute terms. Each bar is still
            # independently disableable by setting it to 0, so a deployment that
            # wants the old looser behaviour sets ONE of them to 0 rather than
            # the guard silently short-circuiting.
            _clears_absolute = all((
                _min_score <= 0 or score >= _min_score,
                _min_listeners <= 0 or raw_absolute >= _min_listeners,
            ))
            if not _clears_absolute:
                comp_stars = 4
                track["_compilation_top_tier_gated"] = True
                logger.info(
                    "Compilation 5★ gated — absolute popularity below the bar",
                    title=track.get("title"),
                    artist=_compilation_track_artist(track),
                    score=round(float(score or 0), 1),
                    absolute_reach=int(raw_absolute),
                    reach_source=absolute_source,
                    lastfm_listeners=int(raw_lf),
                    listenbrainz_listens=int(raw_lb),
                    min_score=_min_score,
                    min_listeners=int(_min_listeners),
                    failed_score_bar=bool(_min_score > 0 and score < _min_score),
                    failed_listener_bar=bool(_min_listeners > 0 and raw_absolute < _min_listeners),
                )

        # ⭐⭐ THE SAME GUARD ONE TIER DOWN — "no evidence" must not earn 4★.
        #
        # Demoting a 5★ to a flat 4★ on the bar above is only half the job: the
        # SCORE that got the track to 5★ was a scale-free "#1 of N" rank, and a
        # track with no popularity evidence at all still ends up one tier below
        # its rank. Measured on "Triple J's Hottest 100 (1996)": Allen Ginsberg's
        # "Ballad of the Skeletons" — final_score 0.0, 26 Last.fm listeners, 0
        # ListenBrainz listens, not a single — was rated 4★, because the online
        # rank put it at 5★ and the gate shaved exactly one tier off.
        #
        # So 4★ needs its own evidence: a track that clears NEITHER 4★ bar lands
        # on the ABSOLUTE ladder, which is the tier its evidence supports (1★ for
        # that row) rather than an arithmetic decrement of a rank it never earned.
        try:
            _hi_score = float(_online_rules.get("high_tier_min_score") or 0.0)
            _hi_listeners = float(_online_rules.get("high_tier_min_listeners") or 0.0)
        except (TypeError, ValueError):
            _hi_score, _hi_listeners = 0.0, 0.0

        # Same VA scope as the top-tier gate above: a single-artist
        # compilation's CAT-Z tier is the rating model, so it needs no
        # absolute-reach evidence check.
        if (
            is_va_compilation
            and comp_stars >= 4
            and (_hi_score > 0 or _hi_listeners > 0)
        ):
            _clears_high_evidence = all((
                _hi_score <= 0 or score >= _hi_score,
                _hi_listeners <= 0 or raw_absolute >= _hi_listeners,
            ))
            if not _clears_high_evidence:
                _ladder = _compilation_absolute_ladder_stars(
                    score, raw_absolute, is_verified_single=is_verified_single,
                    rules=_ladder_rules,
                )
                # Never RAISE a tier here: this guard only removes evidence it
                # could not justify. ``min`` with the current value does that.
                _demoted = max(1, min(3, min(comp_stars, _ladder)))
                track["_compilation_high_tier_gated"] = True
                logger.info(
                    "Compilation 4★/5★ demoted — no absolute evidence",
                    title=track.get("title"),
                    artist=_compilation_track_artist(track),
                    stars=f"{comp_stars}★ → {_demoted}★",
                    score=round(float(score or 0), 1),
                    absolute_reach=int(raw_absolute),
                    reach_source=absolute_source,
                    lastfm_listeners=int(raw_lf),
                    listenbrainz_listens=int(raw_lb),
                    min_score=_hi_score,
                    min_listeners=int(_hi_listeners),
                )
                comp_stars = _demoted

        try:
            _floor_pct = float(_online_rules.get("standout_floor_percentile") or 0.0)
            _floor_stars = int(_online_rules.get("standout_floor_stars") or 0)
        except (TypeError, ValueError):
            _floor_pct, _floor_stars = 0.0, 0

        if (
            _floor_pct > 0
            and 1 <= _floor_stars <= 5
            and comp_stars < _floor_stars
            and compilation_raw_scores
        ):
            _valid_raw = [float(v) for v in compilation_raw_scores if float(v or 0) > 0]
            if len(_valid_raw) >= 5:
                _track_raw = float(track.get("_raw_combined") or 0) or float(score or 0)
                if _track_raw > 0:
                    _above = sum(1 for v in _valid_raw if v > _track_raw)
                    _rank_pct = (_above + 1) / len(_valid_raw)
                    if _rank_pct <= _floor_pct:
                        _previous_stars = comp_stars
                        comp_stars = _floor_stars
                        track["_compilation_standout_floor"] = _floor_stars
                        logger.info(
                            "Compilation standout floored — top of the compilation, buried in the artist catalogue",
                            title=track.get("title"),
                            artist=_compilation_track_artist(track),
                            raw=round(_track_raw, 1),
                            rank_pct=round(_rank_pct, 4),
                            stars=f"{_previous_stars}★ → {_floor_stars}★",
                        )

        if is_live:
            comp_stars = max(1, comp_stars - 1)
        if comp_stars == 5:
            track["_era_5star"] = True
        return comp_stars

    _band_pool = artist_scores if _is_single_release else _album_pool
    base_stars = _album_z_band_star(
        score=score,
        album_scores=_band_pool,
        reference_scores=_band_pool,
        artist_scores=artist_scores,
        is_live=is_live,
        single_confidence=single_confidence,
        thresholds=th,
        precomputed_album_z=(album_z, album_spread),
        precomputed_artist_z=(artist_z, artist_spread),
        prefer_artist_band=_is_single_release,
    )

    # ⭐⭐ ALBUM STAR CURVE — shape the whole release across 1-5 tiers.
    #
    # Replaces the banded z-score base ONLY where the curve applies (a regular
    # album with enough scored tracks). Compilations, live albums, singles and
    # EPs keep their existing paths. The curve never overrides a user lock, a
    # forced percentile, or the standout/era logic below — it only supplies a
    # better BASE, so every downstream cap and floor still applies.
    if not is_compilation and not is_live and not popularity_only and not _is_single_release:
        _curve_rules = album_curve_rules if album_curve_rules is not None else _album_curve_rules()
        if _curve_rules and _curve_rules.get("enabled"):
            # ⚠️ PREPARED POOLS. ``_album_curve_star`` filters and sorts both
            # pools and then only takes an ordinal percentile of each, so doing
            # that per track made this O(tracks x catalogue) twice over. A
            # ``_SortedPool`` is passed through untouched; ``_curve_metric`` on
            # the artist catalogue is likewise precomputed by the caller.
            _curve_pool = _valid_sorted_pool(
                album_curve_pool if album_curve_pool is not None else _album_pool
            ) or _SortedPool()
            _curve_star = _album_curve_star(
                score=_curve_metric(track, fallback=score),
                album_pool=_curve_pool,
                artist_scores=(
                    album_curve_artist_pool
                    if album_curve_artist_pool is not None
                    else [
                        _curve_metric({"lastfm_listeners": v}, fallback=v)
                        for v in (artist_scores or [])
                    ]
                ),
                raw_listeners=float(track.get("lastfm_listeners") or 0),
                rules=_curve_rules,
            )
            if _curve_star is not None:
                track["_album_curve_stars"] = _curve_star
                if _curve_star != base_stars:
                    logger.debug(
                        "Album curve adjusted the base tier",
                        title=track.get("title"),
                        banded=base_stars, curve=_curve_star,
                    )
                base_stars = _curve_star

    if (
        is_standout
        and organic
        and not is_live
        and not popularity_only
    ):
        five_star_eligible = True
        if album_model and album_model.get("has_benchmark"):
            catalog_cutoff = album_model.get("catalog_cutoff")
            album_top_n = max(1, int(album_model.get("album_top_n") or 1))
            if catalog_cutoff is not None and score < float(catalog_cutoff):
                five_star_eligible = False
            if _album_rank(score, _album_pool) > album_top_n:
                five_star_eligible = False

        if five_star_eligible:
            current_yr = datetime.now().year
            try:
                track_yr_raw = track.get("year") or track.get("release_year")
                track_yr = int(str(track_yr_raw)[:4]) if track_yr_raw else current_yr
            except (ValueError, TypeError):
                track_yr = current_yr

            album_age = current_yr - track_yr
            album_era = album_model.get("era", "peak") if album_model else "peak"

            if album_age > 2 and album_era == "minor":
                _ratio_ok, _ratio_reason = _album_ratio_standout_ok(
                    track,
                    album_lf_listeners=album_lf_listeners,
                    album_lb_listens=album_lb_listens,
                    live=is_live,
                )
            else:
                _ratio_ok = True
                _ratio_reason = f"bypassed_by_context(age={album_age}, era={album_era})"

            track["_ratio_5star_reason"] = _ratio_reason
            if not _ratio_ok:
                five_star_eligible = False

        if five_star_eligible:
            track["_era_5star"] = True
            return 5

    if _dedicated_single_min and base_stars < _dedicated_single_min:
        logger.debug(
            "Dedicated single release floor applied",
            title=track.get("title"), release_type=_release_type,
            stars=f"{base_stars}★ → {_dedicated_single_min}★",
        )
        base_stars = _dedicated_single_min
        track["_dedicated_single_floor"] = True
        track["_force_floor"] = max(
            int(track.get("_force_floor") or 0), _dedicated_single_min
        )

    return base_stars


def _assign_stars(*args: Any, **kwargs: Any) -> int:
    """Every rating path applies the medium-single ceiling.

    A MEDIUM MusicBrainz/Discogs match may RAISE a track to 4★ but must never
    produce 5★ from single evidence alone. The old provisional path could
    return 5 and rely on V2 to correct it later, which made the track log
    misleading and left a wrong value if finalisation failed.
    """
    stars = _assign_stars_uncapped(*args, **kwargs)
    track = args[0] if args else kwargs.get("track") or {}
    confidence = str(track.get("single_confidence") or "low").strip().casefold()
    if confidence == "medium":
        return min(int(stars or 0), 4)
    return stars


def star_rating_reason(track: dict[str, Any]) -> str:
    """One human-readable line explaining the tier this track ended at.

    The rules already write their verdict onto the track (``_force_floor``,
    ``_album_curve_stars``, ``_live_reason``, ``_ratio_5star_reason``,
    ``_era_5star``, ``_lock_honoured``, ``_dedicated_single_floor``) but only for
    the log. This reads those SAME fields — it never re-derives a rating — so a
    Preview can show why a change happened instead of a bare 4★ → 3★.

    Order matches the documented rule order, so the first clause is the step that
    actually decided the tier.
    """
    stars = int(track.get("stars") or 0)
    parts: list[str] = []

    confidence = str(track.get("single_confidence") or "").strip().casefold()
    if confidence == "user":
        return "5★ · user rating wins (never capped)"
    if track.get("_lock_honoured"):
        parts.append("catalogue-top lock honoured")
    if int(track.get("_force_floor") or 0) == 5:
        parts.append("forced 5★ (artist top % by raw listeners)")
    elif int(track.get("_force_floor") or 0) == 4:
        parts.append("floored at 4★ (artist top % by raw listeners)")
    if track.get("_live_reason"):
        parts.append(f"live album: {track['_live_reason']}")
    if track.get("_album_curve_stars") is not None:
        parts.append(f"album curve put it at {int(track['_album_curve_stars'])}★")
    if track.get("_ratio_5star_reason"):
        parts.append(f"album-shape gate: {track['_ratio_5star_reason']}")
    if track.get("_dedicated_single_floor"):
        parts.append("dedicated single floor 4★")
    if confidence in ("high", "medium"):
        parts.append(f"{confidence}-confidence single")
    if track.get("_era_5star"):
        parts.append("era-slot 5★ candidate")

    album_z = track.get("_computed_album_z")
    artist_z = track.get("_computed_artist_z")
    if album_z is not None and artist_z is not None:
        parts.append(f"album_z={float(album_z):.2f}, artist_z={float(artist_z):.2f}")

    detail = "; ".join(parts) if parts else "z-band base tier"
    return f"{stars}★ · {detail}"


# ---------------------------------------------------------------------------
# 3-step scaling model helpers
# ---------------------------------------------------------------------------

def _percentile_cutoff(scores: list[float], top_pct: float) -> float | None:
    valid = sorted((float(s) for s in (scores or []) if float(s or 0) > 0), reverse=True)
    if not valid:
        return None
    n = max(1, math.ceil(len(valid) * top_pct))
    return valid[min(n - 1, len(valid) - 1)]


def _album_rank(score: float, album_scores: list[float]) -> int:
    if score <= 0:
        return len([s for s in (album_scores or []) if float(s or 0) > 0]) + 1
    higher = sum(1 for s in (album_scores or []) if float(s or 0) > score)
    return higher + 1


def _album_era_for_ratio(reff: float) -> str:
    _rules, peak_min, solid_min = _live_album_scaling()
    if reff >= peak_min:
        return "peak"
    if reff >= solid_min:
        return "solid"
    return "minor"


def _load_artist_catalogue_rows(artist: str) -> list[dict[str, Any]]:
    """All scored tracks for one artist, in the shape ``_build_album_model`` reads.

    Extracted so a resync can load this ONCE per artist instead of once per
    album. The query is artist-wide, so running it for every album of the
    artist made a full-library preview O(albums x catalogue) and was the
    dominant reason the request outlived the Gunicorn timeout.
    """
    with db_session() as session:
        rows = session.execute(
            text(
                "SELECT title, album, COALESCE(NULLIF(raw_score, 0), final_score) AS final_score, year, "
                "COALESCE(lastfm_listeners, 0) AS lastfm_listeners, "
                "COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens "
                "FROM tracks "
                "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                "AND COALESCE(NULLIF(raw_score, 0), final_score) > 0"
            ),
            {"artist": artist},
        ).fetchall() or []
    out: list[dict[str, Any]] = []
    for row in rows:
        mapping = getattr(row, "_mapping", None)
        out.append(dict(mapping) if mapping is not None else dict(row))
    return out


def _build_album_model(
    artist: str,
    album_results: list[dict[str, Any]],
    artist_scores: list[float],
    catalogue_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """3-step scaling model context for ONE album.

    ``catalogue_rows`` lets a caller that already loaded the artist's scored
    tracks (the star resync) reuse them for every album instead of re-querying
    the artist-wide catalogue per album.
    """
    try:
        from services.popularity.popularity_math import (
            album_prominence_score,
        )

        current_album = str(album_results[0].get("album") or "")
        scanned_keys = {
            (
                str(r.get("album") or "").strip().casefold(),
                _normalise_essential_title(str(r.get("title") or "")),
            )
            for r in album_results
        }
        rows = (
            _load_artist_catalogue_rows(artist)
            if catalogue_rows is None
            else catalogue_rows
        )

        by_album: dict[str, list[float]] = {}
        album_years: dict[str, int] = {}
        prominence_by_album: dict[str, list[float]] = {}

        for row in rows:
            _t_title = str(row_get(row, "title") or "").strip()
            _t_album = str(row_get(row, "album") or "")
            r_key = (_t_album.strip().casefold(), _normalise_essential_title(_t_title))
            if r_key in scanned_keys:
                continue

            _score = float(row_get(row, "raw_score") or row_get(row, "final_score") or 0)
            if _score > 0:
                by_album.setdefault(_t_album, []).append(_score)

            _lf = int(row_get(row, "lastfm_listeners") or 0)
            _lb = int(row_get(row, "listenbrainz_listens") or 0)
            if _lf > 0 or _lb > 0:
                prominence_by_album.setdefault(_t_album, []).append(
                    album_prominence_score(_lf, _lb)
                )

            _year = int(row_get(row, "year") or 0)
            if _year > 0:
                album_years.setdefault(_t_album, _year)

        for r in album_results:
            _score = float(
                r.get("_raw_combined")
                or r.get("raw_score")
                or r.get("popularity_score")
                or r.get("final_score")
                or 0
            )
            if _score > 0 and not bool(r.get("exclude_from_stats")):
                by_album.setdefault(current_album, []).append(_score)

            _lf = int(r.get("lastfm_listeners") or 0)
            _lb = int(r.get("listenbrainz_listens") or 0)
            if _lf > 0 or _lb > 0:
                prominence_by_album.setdefault(current_album, []).append(
                    album_prominence_score(_lf, _lb)
                )

            _year = int(r.get("year") or r.get("release_year") or 0)
            if _year > 0:
                album_years.setdefault(current_album, _year)

        prominence_medians: dict[str, float] = {}
        for _album, _scores in prominence_by_album.items():
            # ``prominence_by_album`` holds per-track prominence SCORES, not
            # track rows. Passing them to ``album_prominence_median`` (which
            # expects rows with listener keys) returned 0 for every album, so
            # the prominence benchmark never activated and every album fell
            # back to the log-compressed score medians — where the 0.40 minor
            # threshold is practically unreachable.
            _valid = [float(s) for s in _scores if float(s or 0) > 0]
            if _valid:
                prominence_medians[_album] = median(_valid)

        use_prominence = len(prominence_medians) >= 2
        prominence_power = 2.0

        if use_prominence:
            m_peak = max(prominence_medians.values())
            current_median = prominence_medians.get(current_album) or m_peak
            peak_album = max(prominence_medians, key=prominence_medians.get)
        else:
            medians: dict[str, float] = {}
            for _album, _scores in by_album.items():
                if not _scores:
                    continue
                medians[_album] = median(_scores)
            if not medians:
                return {}
            m_peak = max(medians.values())
            if m_peak <= 0:
                return {}
            current_median = medians.get(current_album) or m_peak
            peak_album = max(medians, key=medians.get)

        peak_year = album_years.get(peak_album, 0)
        album_year = album_years.get(current_album, 0)
        a_skew = age_skew_multiplier(album_year, datetime.now().year, peak_year)

        if use_prominence:
            raw_ratio = min(1.0, max(0.0, float(current_median) / float(m_peak)))
            reff = min(1.0, max(0.0, raw_ratio ** float(prominence_power)))
        else:
            reff = effective_album_ratio(current_median * a_skew, m_peak)

        era = _album_era_for_ratio(reff)
        _rules, _, _ = _live_album_scaling()
        rules = _rules.get(era, _rules["peak"])

        if use_prominence:
            catalogue_albums = max(len(prominence_medians), len(by_album))
        else:
            catalogue_albums = len(by_album)
        catalogue_tracks = len([s for s in (artist_scores or []) if float(s or 0) > 0])

        gates = _album_penalty_gates()
        penalty_applies = _album_penalty_applies(
            album_year=album_year,
            catalogue_albums=catalogue_albums,
            catalogue_tracks=catalogue_tracks,
            gates=gates,
        )

        # The ordinary era allowance, then the minor-era penalty on top.
        max_5star_slots = int(rules["max_5star_slots"])
        max_4star_slots: int | None = None
        if era == "minor" and penalty_applies:
            max_5star_slots = int(gates["minor_max_5star_slots"])
            max_4star_slots = int(gates["minor_max_4star_slots"])

        return {
            "has_benchmark": True,
            "m_peak": m_peak,
            "album_median": current_median,
            "a_skew": a_skew,
            "reff": reff,
            "era": era,
            "album_year": album_year,
            "album_age_years": (datetime.now().year - album_year) if album_year else 0,
            "catalogue_albums": catalogue_albums,
            "catalogue_tracks": catalogue_tracks,
            "penalty_applies": penalty_applies,
            "benchmark_source": "prominence" if use_prominence else "scores",
            "catalog_cutoff": _percentile_cutoff(
                artist_scores, float(rules["catalog_top_pct"])
            ),
            "album_top_n": int(rules["album_top_n"]),
            "max_5star_slots": max_5star_slots,
            "max_4star_slots": max_4star_slots,
        }
    except Exception as exc:
        logger.debug("Album benchmark failed", artist=artist, error=str(exc))
        return {}


#: How a genre playlist's rotation bands tracks by popularity.
#:
#: A genre Top Tracks list is ranked by listener reach, and that ranking is the
#: playlist's contract. Rotating the WHOLE list (the old behaviour) threw it away
#: — the pushed order stopped being "most popular first" the moment the week
#: rolled over.
#:
#: ⚠️ A FIXED BLOCK SIZE WOULD NOT FIX THAT. Blocks of N let the 1st track trade
#: places with the Nth purely because they landed in the same block. Bands are
#: formed from the VALUE instead: a track's reach rounded to one significant
#: figure, so 9_000_000 and 8_200_000 band to 9e6 and 8e6 (they may not swap)
#: while two tracks both in the 8e6 band may. Two tracks may only swap if a
#: listener could not tell them apart.
def _genre_shuffle_band(row: Any) -> float:
    """The popularity BAND a row belongs to, as a rounded reach figure.

    One significant figure: 8_100_000 and 8_400_000 both band to 8e6 and may swap;
    9_000_000 and 900_000 do not. Rows with no reach at all share band 0.0, so
    unreachable tracks stay free to rotate among themselves without moving
    anything that has a real number.
    """
    if isinstance(row, dict):
        reach = _essential_reach(row)
    else:
        try:
            reach = float(row or 0)
        except (TypeError, ValueError):
            reach = 0.0
    if reach <= 0:
        return 0.0
    try:
        return float(f"{reach:.1g}")
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return reach


def _resolve_playlist_order_mode(value: Any) -> str:
    """Normalise ``playlists.playlist_order_mode`` to a supported mode.

    Modes:
      * ``stars_v2``    — star tier first, then the age-adjusted catalogue score
        Rating V2 computed (``v2_adjusted_score``, with the catalogue percentile
        as its tie-break). THIS IS THE DEFAULT: a generated playlist belongs to
        the V2 engine, so its order must come from V2 evidence, not the retired
        V1 blended ``final_score``.
      * ``final_score`` — the V1 stored final score. Kept only for configs that
        still name it.
      * ``popularity``  — raw Last.fm / ListenBrainz listener counts.
      * ``stored``      — the album/artist-relative ``popularity_score``.

    ⚠️ ``prominence`` was the value of the previous default ("Global
    popularity"). It maps to ``final_score`` rather than to ``popularity``: a
    config written while that was the default must follow the default it was
    written against, and anyone who deliberately wants the old listener-based
    ordering now selects "Global popularity", which persists ``popularity``.
    """
    mode = str(value or "stars_v2").strip().lower()
    if mode == "prominence":
        return "final_score"
    return (
        mode
        if mode in ("stars_v2", "final_score", "popularity", "stored")
        else "stars_v2"
    )


def _effective_order_score(
    row: dict[str, Any],
    mode: str,
) -> float:
    """The score a PLAYLIST sorts on."""
    if mode == "stars_v2":
        # ⭐ THE SCORE THE RATING FORMULA ACTUALLY COMPUTED. ``v2_adjusted_score``
        # is written by the V2 apply; it falls back to the V2 catalogue percentile
        # for a row the apply did not touch, and only then to the V1 value — in
        # that order, because a playlist ordered by V2 evidence must not silently
        # revert to the retired blended score just because one row is missing.
        adjusted = row.get("v2_adjusted_score")
        if adjusted is not None and float(adjusted or 0) > 0:
            return float(adjusted)
        percentile = row.get("v2_catalogue_percentile")
        if percentile is not None and float(percentile or 0) > 0:
            return float(percentile)
        return float(
            row.get("final_score")
            or row.get("popularity_score")
            or row.get("score")
            or 0
        )
    if mode == "final_score":
        return float(
            row.get("final_score")
            or row.get("popularity_score")
            or row.get("score")
            or 0
        )
    if mode in ("prominence", "popularity"):
        prominence = playlist_popularity_score(
            int(row.get("lastfm_listeners") or 0),
            int(row.get("listenbrainz_listens") or 0),
        )
        if prominence > 0:
            return prominence
    return float(row.get("popularity_score") or row.get("score") or row.get("final_score") or 0)


def _playlist_order_key(
    row: dict[str, Any],
    mode: str = "stars_v2",
) -> tuple:
    """Full sort key for a generated playlist, most preferred first.

    ``artist_global`` is the artist-page Top 20 contract: star tier first,
    then the cross-album artist-global popularity score (max of the two log
    listener scales). ``popularity_score`` is the Essential Collection
    contract: star tier first, then the stored Popularity Score shown on the
    artist page.

    ⭐⭐ THE LAST KEY IS ALWAYS THE TRACK ID, AND THAT IS WHAT MAKES THE FILE
    STABLE.

    Every key before it can TIE: a compilation credits the same songs, so many
    rows share a star tier and both scores panel-beat each other, and the title
    is not unique either ("Intro", "Interlude" — and the SAME song on two
    albums). Python's sort is stable, so a tie silently kept whatever order the
    DATABASE returned, and a different row order between two runs reordered the
    playlist. That is the reported "Soundtrack +120 / −113: almost the whole
    playlist changes", with Electronic, Pop and Hip-hop doing the same.

    A track id is unique and stable, so two runs over unchanged data now
    produce the identical list — which is also what lets the sync's
    "unchanged?" check skip a needless write.

    ⭐ ``artist_catalogue_percentile`` LEADS THE SCORE KEYS.

    The stored ``final_score`` is ALBUM-relative: every track was normalised
    against its own record's mean. That ranks "which track carried this album"
    correctly and ranks "which of this act's songs are the hits" badly — a deep
    cut on a famous album beats a lead single from an obscure one. The
    percentile places the track in the act's WHOLE catalogue, which is the
    question a Top Tracks playlist asks, and the album-relative score then
    breaks ties inside a percentile band.

    ⚠️ The percentile is 0.0 when the cohort is empty ("no measurement"), so it
    must not be used as a score of zero — the -1.0 negation below only ever runs
    when a cohort exists. Callers that cannot supply one keep the old profile.

    ``None`` (a row with no id) sorts last rather than raising.
    """
    _id_key = str(row.get("id") or "")
    if mode == "artist_global":
        return (*star_then_popularity_order_key(row), _id_key)
    if mode == "popularity_score":
        # Artist-specific Essential Collection contract: stars first, then the
        # stored Popularity Score shown on the artist page. Listener-based
        # cross-album prominence is deliberately NOT used here.
        return (
            -int(row.get("stars") or 0),
            -float(
                row.get("popularity_score")
                or row.get("popularity")
                or row.get("final_score")
                or 0
            ),
            -float(row.get("final_score") or row.get("popularity_score") or 0),
            str(row.get("title") or "").casefold(),
            _id_key,
        )
    return (
        -int(row.get("stars") or 0),
        # ⭐ Artist-wide percentile first: a track that is merely the best of a
        # weak album must not outrank a genuine hit.
        -float(row.get("artist_catalogue_percentile") or 0),
        -float(_effective_order_score(row, mode)),
        -float(row.get("popularity_score") or row.get("score") or 0),
        str(row.get("title") or "").casefold(),
        _id_key,
    )


def _apply_artist_cap(
    ordered: list[dict[str, Any]],
    max_per_artist: int | None,
) -> list[dict[str, Any]]:
    """Limit how many tracks ONE credited artist may contribute."""
    if not max_per_artist or max_per_artist <= 0:
        return ordered

    counts: dict[str, int] = {}
    kept: list[dict[str, Any]] = []
    for row in ordered:
        key = _cap_artist_key(row)
        if counts.get(key, 0) < max_per_artist:
            counts[key] = counts.get(key, 0) + 1
            kept.append(row)
    return kept


def _interleave_artists(ordered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Spread a ranked list so consecutive tracks rarely share an artist."""
    buckets: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
    artist_order: list[str] = []
    for rank, row in enumerate(ordered):
        key = _cap_artist_key(row)
        if key not in buckets:
            artist_order.append(key)
        buckets[key].append((rank, row))

    if len(artist_order) <= 1:
        return list(ordered)

    positions: dict[str, int] = {key: 0 for key in artist_order}
    out: list[dict[str, Any]] = []
    last_key: str | None = None

    for _ in range(len(ordered)):
        pick_key: str | None = None
        pick_rank: int | None = None

        for key in artist_order:
            pos = positions[key]
            bucket = buckets[key]
            if pos >= len(bucket) or key == last_key:
                continue
            rank = bucket[pos][0]
            if pick_rank is None or rank < pick_rank:
                pick_rank, pick_key = rank, key

        if pick_key is None:
            for key in artist_order:
                pos = positions[key]
                bucket = buckets[key]
                if pos >= len(bucket):
                    continue
                rank = bucket[pos][0]
                if pick_rank is None or rank < pick_rank:
                    pick_rank, pick_key = rank, key

        if pick_key is None:
            break

        pos = positions[pick_key]
        out.append(buckets[pick_key][pos][1])
        positions[pick_key] = pos + 1
        last_key = pick_key

    return out


#: Credit suffixes that name a GUEST or a REINTERPRETATION of the same act, and
#: so must not buy a second allowance from the per-artist cap.
#:
#: ``strip_guest_credit`` handles ``feat.``/``ft.``/``featuring`` — the forms
#: the rest of the app already normalises on. These are the remaining spellings
#: the report found being counted as separate artists:
#:
#:     Papa Roach feat. Maria Brink             -> Papa Roach
#:     Linkin Park reinterpreted by Mike Shinoda -> Linkin Park
#:     Bloodywood feat. BABYMETAL               -> Bloodywood
#:     Exilia feat. CJ Pierce                   -> Exilia
#:
#: ⚠️ ``&`` IS DELIBERATELY *NOT* STRIPPED, even though the report lists it
#: among the credits escaping the cap.
#:
#: "Simon & Garfunkel" is genuinely two artists sharing one credit, and
#: collapsing it onto "Simon" would let one half of a duo consume the other's
#: allowance — the exact failure ``strip_guest_credit`` was built to avoid. The
#: ``&`` cases in the report are all of the form "<act> & <guest>" where the
#: ALBUM artist already names the act, and ``_cap_artist_key`` prefers the album
#: artist, so those spend the act's allowance without any stripping here. A
#: standalone duo keeps its own key, which is correct: it is its own act.
_CAP_CREDIT_SUFFIX_RE = re.compile(
    r"""
    \s+
    (?:
        (?:re-?interpreted|reinterpreted|re-?imagined|reimagined)\s+by\s+.*
      | (?:feat\.?|ft\.?|featuring|with)\s+.*
    )
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: Album artists that name a RECORD, not an act, and so must not be capped as one.
#: ``_cap_artist_key`` falls back to the track artist for these.
_VARIOS_ARTIST_RE = re.compile(
    r"^(?:various(?:\s+artists)?|v\.?a\.?|verschiedene(?:\s+interpreten)?|divers)$",
    re.IGNORECASE,
)

#: The same CONJUNCTION written three different ways, folded to one for the KEY.
#:
#: ⭐⭐ ONE ACT WAS GETTING THE QUOTA TWICE. Measured on the reviewed collection,
#: 17 acts are stored under more than one spelling that differs only in how the
#: conjunction is written:
#:
#:     "Nick Cave & the Bad Seeds"           -> nick cave & the bad seeds
#:     "Nick Cave and the Bad Seeds"         -> nick cave and the bad seeds
#:     "Nick Cave featuring the Bad Seeds"   -> nick cave        (feat. IS stripped)
#:
#: so "1980s - Top Tracks" held seven Nick Cave tracks against a cap of five.
#: "Animals As Leaders"/"Animals as Leaders" and "Beast In Black"/"Beast in
#: Black" are the same shape.
#:
#: ⚠️ THIS FOLDS THE CONJUNCTION, IT DOES NOT SPLIT THE NAME. "Simon &
#: Garfunkel" and "Simon and Garfunkel" become ONE key (they are one duo), while
#: "Simon" stays a DIFFERENT key — which is the distinction
#: ``_CAP_CREDIT_SUFFIX_RE`` deliberately preserves. Folding "&" to "and" cannot
#: let half a duo spend the other half's allowance, because it never removes
#: either half.
_CONJUNCTION_RE = re.compile(r"\s*(?:&|\+|\u00d7|\u00d7)\s*", re.IGNORECASE)


def _fold_conjunctions(key: str) -> str:
    """``&`` / ``+`` / ``×`` written as ``and`` so one act has one key."""
    return re.sub(r"\s+", " ", _CONJUNCTION_RE.sub(" and ", key)).strip()


def _cap_artist_key(row: dict[str, Any]) -> str:
    """The artist a row is CAPPED against.

    ⭐ THE ALBUM ARTIST WINS, because a cap is a quota on the ACT whose album
    this is — a guest credit must not spend someone else's allowance. Only when
    there is no album artist does the track artist stand in.

    The suffix is then stripped, so every guest/reinterpretation spelling the
    report listed resolves to the same key.

    ⚠️⚠️ "VARIOUS ARTISTS" IS NOT AN ACT, AND MUST FALL BACK TO THE PERFORMER.

    A compilation's album artist is the literal string "Various Artists", so
    keying on it gave EVERY track on EVERY compilation the same quota. Measured
    on the reviewed collection: 5,390 VA tracks covering 2,919 different
    performers collapsed into ONE cap key, so a genre playlist could contain at
    most five VA tracks no matter how many belonged — 521 of 526 eligible punk
    tracks were discarded by a quota meant to stop one act dominating.

    A VA row therefore caps on its own track artist. Within one compilation each
    performer is a separate act, which is what the cap is actually asking about,
    and 5,390 tracks no longer share five slots.

    ⚠️ THE CONJUNCTION IS FOLDED LAST, so one act has one key however its name
    is joined ("Nick Cave & …" / "Nick Cave and …"). See
    :data:`_CONJUNCTION_RE` — this normalises the spelling, it does not split the
    name, so a duo is still distinct from either of its members.
    """
    raw = str(row.get("album_artist") or row.get("artist") or "").strip()
    if not raw:
        raw = str(row.get("artist") or "").strip()
    if _VARIOS_ARTIST_RE.match(raw):
        performer = str(row.get("artist") or "").strip()
        if performer:
            raw = performer

    # ⭐ AN ALIAS THE USER REGISTERED WINS OVER THE HEURISTIC BELOW.
    #
    # The suffix strip and the conjunction fold are guesses about how a credit
    # is WRITTEN. They cannot tell a genuine band name from a guest list:
    #
    #     Nick Cave & the Bad Seeds          -> nick cave and the bad seeds
    #     Nick Cave featuring the Bad Seeds  -> nick cave        <- WRONG
    #
    # The second is the same act, but "featuring …" is a guest-credit form, so
    # the strip leaves the front man alone — and his solo catalogue then shares
    # one allowance with the band's. No regex can resolve that: "featuring" really
    # does introduce a guest in the general case ("Bloodywood feat. BABYMETAL").
    #
    # ``artist_aliases`` is where the user states the answer. ⚠️ IT IS LOOKED UP
    # ON THE **RAW** NAME, before the strip — the alias the user registers is the
    # spelling they SEE, which is the full credit, not the remainder after our
    # own heuristic has removed half of it. Unregistered names are untouched, so
    # a library that never uses the feature behaves exactly as before.
    try:
        from services.metadata.artist_alias_service import resolve_artist_alias

        canonical = resolve_artist_alias(raw)
        if canonical and canonical != raw:
            return _fold_conjunctions(_normalise_artist_key(canonical))
    except Exception:
        # A missing alias table (pre-bootstrap) must not break a playlist build.
        pass

    cleaned = _CAP_CREDIT_SUFFIX_RE.sub("", raw).strip()
    # Never let the strip empty the name (see ``strip_guest_credit``).
    return _fold_conjunctions(_normalise_artist_key(cleaned or raw))


def _ordered_playlist_rows(
    winners: list[dict[str, Any]],
    *,
    order_mode: str,
    max_per_artist: int | None = None,
    interleave: bool = False,
) -> list[dict[str, Any]]:
    """Apply the full ordering pipeline to a playlist's winning tracks."""
    ordered = sorted(winners, key=lambda r: _playlist_order_key(r, order_mode))
    ordered = _apply_artist_cap(ordered, max_per_artist)
    if interleave:
        ordered = _interleave_artists(ordered)
    return ordered


def _rotation_week(when: datetime | None = None) -> str:
    """The ISO year-week that seeds a week's rotation, e.g. ``2026-W44``."""
    moment = when or datetime.utcnow()
    iso = moment.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _weekly_shuffle(
    rows: list[dict[str, Any]],
    *,
    playlist_key: str,
    scope: str | None = None,
    enabled: bool | None = None,
    when: datetime | None = None,
    tier_key: Callable[[Any], Any] | None = None,
) -> list[dict[str, Any]]:
    """Reorder a finished playlist ONCE PER WEEK, deterministically.

    ⭐⭐ THE SAME TRACKS, A DIFFERENT SEQUENCE — never a different selection.

    This runs AFTER ranking, the per-artist quota, interleaving and the
    ``max_tracks`` slice, so membership is already settled. That is what makes
    the rotation safe:

    * the playlist's CONTENT only changes when the library does, so the
      zero-request sync still skips an unchanged week;
    * the rotation changes exactly once per ISO week, so it costs one rewrite a
      week rather than one per scan.

    Shuffling BEFORE the cap would be a bug: the shuffled tail is what gets
    sliced away, so genuinely top tracks would be dropped at random.

    The seed is ``<iso-week>::<playlist name>``. It is passed as a STRING to
    ``random.Random``, which derives the state from a SHA-512 of the text — so
    the order is identical in every process and after every restart, and two
    playlists never share an order by accident.

    ⭐ ``scope`` names the playlist FAMILY, and it exists because rotation means
    opposite things to the two families. A Top Tracks chart is a *shopping
    list*: it should not always read in the same sequence. An Essential
    Collection is a *ranked best-of*: "track 1 is their strongest" is the whole
    information it carries, so rotating it destroys its meaning. Callers pass
    the family and the per-family config decides; a caller that passes no scope
    is gated by the master switch alone, which is what the rotation's own unit
    tests exercise.

    Precedence: an explicit ``enabled=`` wins (that is how a test or a caller
    forces the decision), otherwise the master switch AND the family switch
    must BOTH allow it.
    """
    if not rows or len(rows) < 2:
        return rows

    if enabled is None:
        try:
            from helpers.config_helpers import get_playlist_shuffle_config

            shuffle_cfg = get_playlist_shuffle_config()
            enabled = bool(shuffle_cfg.get("enabled", True))
            if enabled and scope:
                scopes = shuffle_cfg.get("scopes") or {}
                enabled = bool(scopes.get(str(scope), True))
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("Playlist shuffle config unreadable — rotation off", error=str(exc))
            enabled = False

    if not enabled:
        return rows

    seed = f"{_rotation_week(when)}::{str(playlist_key or '').casefold()}"
    rng = random.Random(seed)

    # ⭐ ROTATE WITHIN POPULARITY TIERS, never across them.
    #
    # A whole-list shuffle destroyed the ranking the selection had just computed:
    # "rank by popularity, highest first" was true of the slice and then untrue of
    # what got pushed, because this ran afterwards.
    #
    # ⚠️ A FIXED TIER SIZE IS NOT A POPULARITY TIER. Slicing the list into blocks
    # of N and shuffling each block lets the 1st track trade places with the Nth
    # purely because they landed in the same block — the ranking is still wrong,
    # just less visibly. ``tier_key`` therefore bands on the ACTUAL popularity
    # value: two tracks may swap only if they rank equally.
    #
    # Omitted ``tier_key`` keeps the OLD whole-list behaviour for callers that
    # really do want a random order.
    if tier_key is not None:
        out: list[Any] = []
        start = 0
        while start < len(rows):
            band = tier_key(rows[start])
            end = start + 1
            while end < len(rows) and tier_key(rows[end]) == band:
                end += 1
            tier = list(rows[start:end])
            rng.shuffle(tier)
            out.extend(tier)
            start = end
        return out

    shuffled = list(rows)
    rng.shuffle(shuffled)
    return shuffled


def _resolve_max_per_artist(
    cfg: dict[str, Any], default: int = 4,
) -> int | None:
    """Per-artist track cap for a generated playlist.

    ``default`` is CALLER-SPECIFIC because the cap answers different questions:

    * a CURATED list (New Music, Covers, Essential) is a selection — the
      collection's "five-star songs first, cap 3 or 4" rule belongs here, so the
      default is 4;
    * a GENRE Top Tracks list is a CHART across the whole genre. Reusing the
      curated default capped every act at four songs, which is why a genre with
      800+ eligible four-star tracks shipped ~96 tracks (roughly 4 × the number
      of artists). The genre builder therefore defaults to UNLIMITED and relies
      on ``genre_playlists_max_tracks`` for the length; an explicit config value
      still wins everywhere.

    ``0`` means unlimited.
    """
    raw = cfg.get("genre_playlists_max_per_artist", default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default if default > 0 else None
    return None if value <= 0 else value


# ---------------------------------------------------------------------------
# Navidrome sync
# ---------------------------------------------------------------------------

def _sync_rating_to_navidrome(
    track_id: str, stars: int, clients: list[Any] | None = None
) -> str:
    """Push one rating and return ``ok`` / ``not_found`` / ``failed``.

    ``not_found`` (Subsonic code 70) is a STALE song id, not an outage — the
    caller must skip that track without tripping the consecutive-failure
    breaker (which used to abort the whole artist after three stale ids and
    blame credentials).
    """
    try:
        from services.navidrome.rating_sync_service import (
            get_rating_sync_clients,
            rating_status_for_track,
        )

        if clients is None:
            clients = get_rating_sync_clients()
        return rating_status_for_track(list(clients or []), track_id, stars)
    except Exception as exc:
        logger.debug("Navidrome rating sync call failed", track_id=track_id, error=str(exc))
        return "failed"


def _build_rating_sync_clients() -> list[Any]:
    try:
        from services.navidrome.rating_sync_service import get_rating_sync_clients
        return list(get_rating_sync_clients() or [])
    except Exception as exc:
        logger.warning("Navidrome rating client creation failed", error=str(exc))
        return []


# ---------------------------------------------------------------------------
# Essential Collection playlist helpers (Subsonic/Navidrome API only)
# ---------------------------------------------------------------------------

_ESSENTIAL_EXCLUDED_ARTISTS = frozenset({
    "various artists", "various", "va", "v/a",
    "soundtrack", "soundtracks", "unknown artist", "unknown",
})
_ESSENTIAL_MIN_TRACKS = 12
_ESSENTIAL_TITLE_NOISE_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_ESSENTIAL_FEAT_RE = re.compile(
    r"(?:\s+|\(\s*)(?:feat\.?|featuring|ft\.?)\s+",
    re.IGNORECASE,
)
_ESSENTIAL_FEAT_SPLIT_RE = re.compile(r"\s*(?:&|,|/|\+|\bx\b|\bvs\.?\b)\s*", re.IGNORECASE)

#: What may follow the artist's name for the credit to still count as THEIRS.
#: A feature marker ("feat.", "ft.", "featuring", "with"), a credit joiner, or
#: nothing. Deliberately NOT "any word": "Papa Roach Tribute Band" is a
#: different act whose name merely begins with this artist's.
_ESSENTIAL_CREDIT_BOUNDARY_RE = re.compile(
    r"^(?:\s*(?:feat\.?|ft\.?|featuring|with|&|,|/|\+|x|vs\.?)\b|\s*$)",
    re.IGNORECASE,
)


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so artist names containing % or _ match literally."""
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


# ── Essential Collection selection helpers ────────────────────────────────────
#
# The spec for one artist X:
#
#   1. pool      — X as PRIMARY credit (the credit STARTS with X, so
#                  "X feat. Y" counts) or X as a FEATURED credit on someone
#                  else's track.
#   2. filter    — drop live/remix/acoustic/demo unless high-confidence single;
#                  merge duplicates by normalised title + primary artist.
#   3. include   — 4★+ AND (high-confidence single OR reach >= X's p80).
#                  The percentile is computed from PRIMARY tracks only.
#   4. reach     — Last.fm listeners, falling back to ListenBrainz listens.
#   5. order     — reach descending, one list (no features section).
#
# Each piece below is one line of that spec, named so the two cannot drift.

def _essential_reach(row: dict[str, Any]) -> float:
    """STEP 4 — Last.fm listeners, falling back to ListenBrainz listens.

    Not ``popularity``/``final_score``: those are ALBUM-relative (a remap inside
    the release), so they are not comparable across an artist's catalogue. Reach
    is the only cross-album number available.
    """
    try:
        lastfm = float(row.get("lastfm_listeners") or 0)
    except (TypeError, ValueError):
        lastfm = 0.0
    if lastfm > 0:
        return lastfm
    try:
        return float(row.get("listenbrainz_listens") or 0)
    except (TypeError, ValueError):
        return 0.0


def _essential_is_primary_credit(row: dict[str, Any], artist_lower: str) -> bool:
    """STEP 1a — the credit STARTS with the artist, as a whole name.

    ``"Papa Roach"`` and ``"Papa Roach feat. Maria Brink"`` are both primary;
    ``"Korn feat. Papa Roach"`` is NOT (that one is 1b), and neither is
    ``"Papa Roach Tribute Band"`` — a bare ``startswith`` accepted that, because
    the artist happens to be a prefix of a DIFFERENT name. The credit must be
    followed by a separator or a feature marker, never by another word.
    """
    if not artist_lower:
        return False
    for field in ("artist", "album_artist"):
        text = re.sub(r"\s+", " ", str(row.get(field) or "")).strip().casefold()
        if not text:
            continue
        if text == artist_lower:
            return True
        if not text.startswith(artist_lower):
            continue
        rest = text[len(artist_lower):]
        if _ESSENTIAL_CREDIT_BOUNDARY_RE.match(rest):
            return True
    return False


def _essential_is_high_confidence_single(row: dict[str, Any]) -> bool:
    """STEP 3a — ``single_confidence == high`` on ANY version.

    ``user`` is included because it is a manual lock: the user said this IS the
    single, which outranks the detector's own certainty.
    """
    return (
        str(row.get("single_confidence") or "").strip().casefold()
        in ("high", "user")
    )


def _essential_version_ok(row: dict[str, Any]) -> bool:
    """STEP 2a — drop live/remix/acoustic/demo unless it is a single.

    Reuses ``_track_is_playlist_eligible`` — the SAME gate the genre playlists
    use — so the two builders cannot disagree about what a "version" is. The
    exemption is the spec's: a high-confidence single survives whatever its
    title says, because a live single IS the artist's single.
    """
    if _essential_is_high_confidence_single(row):
        return True
    try:
        return bool(_track_is_playlist_eligible(row))
    except Exception:
        return True


def _essential_percentile(values: list[float], fraction: float) -> float | None:
    """The value at *fraction* of the way up *values*, or None when unusable.

    ``None`` (rather than 0.0) so a caller can tell "no data" from "the bottom of
    the catalogue" — an artist with no listener figures must not silently get an
    EMPTY collection because every track failed a threshold of zero.

    ⚠️ LINEAR INTERPOLATION, NOT NEAREST-RANK. Nearest-rank lands the threshold
    ON a data point, and a ``>=`` comparison then keeps that point plus everything
    above it — so a "50th percentile" floor kept n/2 + 1 rows and, with ties, as
    many as the data happened to share. Interpolating puts the median BETWEEN the
    middle two values, which is what "the 50th percentile of all tracks in G"
    means and makes the floor cut the intended half.
    """
    usable = sorted(float(v) for v in (values or []) if float(v or 0) > 0)
    if not usable:
        return None
    if len(usable) == 1:
        return usable[0]
    position = max(0.0, min(1.0, float(fraction))) * (len(usable) - 1)
    lower = int(math.floor(position))
    upper = min(len(usable) - 1, lower + 1)
    if lower == upper:
        return usable[lower]
    weight = position - lower
    return usable[lower] + (usable[upper] - usable[lower]) * weight


def _essential_playlist_name_key(name: str) -> str:
    """Identity of an Essential (or Vocalist) playlist name.

    Matches the two spellings of an act (leading The / inverted sort form),
    Unicode hyphen/apostrophe variants, and case differences. Used by the
    Navidrome sync so an existing playlist under a legacy name is updated and
    renamed instead of a second one being created.
    """
    try:
        from helpers.normalization_service import (
            essential_artist_key,
            normalize_unicode_punctuation,
        )
    except Exception:  # pragma: no cover - defensive
        essential_artist_key = lambda v: str(v or "").strip().casefold()  # noqa: E731
        normalize_unicode_punctuation = lambda v: str(v or "")  # noqa: E731

    text = re.sub(r"\s+", " ", normalize_unicode_punctuation(str(name or "")).strip())
    for suffix, family in (
        (" - Essential Vocalist Collection", "essential_vocalist"),
        (" - Essential Collection", "essential"),
    ):
        if text.casefold().endswith(suffix.casefold()):
            stem = text[: -len(suffix)].strip()
            return f"{family}|{essential_artist_key(stem)}"
    return f"raw|{text.casefold()}"


def _essential_playlist_name(artist: str) -> str:
    """The USER-FACING name of an artist's Essential Collection.

    ⚠️ THE DISPLAY NAME, NOT THE SORT NAME. This used to call
    ``normalize_the_prefix``, so "The Anix" became
    ``Anix, The - Essential Collection`` while the library, Navidrome and the
    artist page all say "The Anix". Reported as:

        "Anix, The", "Cardigans, The", "Pretty Reckless, The"
        versus "The Superjesus"

    A playlist named with the sort form cannot be found by the artist it belongs
    to, and the two spellings let one act end up with two collections.
    """
    try:
        from helpers.config_helpers import get_config
        template = str(
            (get_config().get("playlists") or {}).get("essential_name_template")
            or "{artist} - Essential Collection"
        )
    except Exception:
        template = "{artist} - Essential Collection"

    try:
        from helpers.normalization_service import essential_display_artist_name
        artist_display = essential_display_artist_name(artist)
    except Exception:
        artist_display = artist

    name = str(template).replace("{artist}", artist_display).strip()
    return name or f"{artist_display} - Essential Collection"


def _normalise_essential_title(title: str) -> str:
    """Key used to decide whether two rows are the SAME track."""
    t = normalize_unicode_punctuation(str(title or "")).strip().lower()
    t = _ESSENTIAL_TITLE_NOISE_RE.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


def _normalise_artist_key(artist: Any) -> str:
    """Key used to decide whether two rows share a credited ARTIST.

    ⚠️ A GUEST CREDIT MUST NOT BUY A SECOND ALLOWANCE.

    The key used to be the whole credit, so "Linkin Park" and "Linkin Park
    feat. Jay-Z" hashed to different keys and EACH got the full per-artist cap —
    the reported 10-track Linkin Park leak in a playlist that had been set to
    "maximum 4 per normalized primary artist".

    ``strip_guest_credit`` removes ONLY a trailing feat./ft./featuring, which is
    the one form that names the same act plus a guest. It deliberately leaves
    "&"/"and" alone: "Simon & Garfunkel" is genuinely two artists, and collapsing
    it onto "Simon" would let one half of a duo consume the other's allowance.
    """
    from helpers.normalization_service import strip_guest_credit

    credit = strip_guest_credit(str(artist or ""))
    return normalize_unicode_punctuation(credit).strip().casefold()


def _group_duplicate_tracks(
    rows: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group rows that are the SAME TRACK, checking BOTH artist fields.

    ⭐ A track's identity is its normalised title together with its artist.
    BOTH the track artist (``artist``) and the album artist
    (``album_artist``) take part, because a compilation copy of a song carries
    the performer in one field and "Various Artists" (or the album's artist) in
    the other. A key built from only one of them lets the other copy through —
    that is exactly how a duplicated track kept appearing in a playlist.

    Rows are merged when their titles match AND **either** artist field
    matches, and whenever they share a track id. Two genuinely different songs
    that merely share a title still stay apart, since neither artist field
    agrees.

    Grouping is transitive (union-find): A↔B by album artist and B↔C by track
    artist puts A, B and C in one group.
    """
    if not rows:
        return []

    parent = list(range(len(rows)))

    def _find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def _union(left: int, right: int) -> None:
        left_root, right_root = _find(left), _find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    seen: dict[tuple[str, str, str], int] = {}
    for index, row in enumerate(rows):
        title = _normalise_essential_title(str(row.get("title") or ""))
        # Guest credits are stripped from the TRACK artist so "Band feat. Guest"
        # and "Band" resolve to the same identity for the same recording.
        track_artist = _normalise_artist_key(
            _essential_strip_guest_credit(
                str(row.get("artist") or row.get("track_artist") or "")
            )
        )
        album_artist = _normalise_artist_key(row.get("album_artist") or "")
        track_id = str(row.get("id") or "").strip()

        keys: list[tuple[str, str, str]] = []
        if track_id:
            keys.append(("id", track_id, ""))
        canonical_song = str(row.get("canonical_song_id") or "").strip()
        if canonical_song:
            # SPEC §24: canonical-song identity is the primary dedupe key.
            keys.append(("canonical", canonical_song, ""))
        if title:
            has_artist_key = False
            if track_artist:
                keys.append(("track", title, track_artist))
                has_artist_key = True
            # ⚠️ A placeholder album artist ("Various Artists", "Soundtrack", …)
            # does not identify a track: every row of a compilation shares it,
            # so keying on it would merge unrelated songs that merely share a
            # title. The track artist key above still catches the compilation
            # copy of a real track.
            if album_artist and album_artist not in _ESSENTIAL_EXCLUDED_ARTISTS:
                keys.append(("album", title, album_artist))
                has_artist_key = True
            if not has_artist_key:
                keys.append(("title", title, ""))
        if not keys:
            # A row with neither a usable title nor an id must never merge into
            # another such row just because both are empty.
            keys.append(("row", str(index), ""))

        for key in keys:
            other = seen.get(key)
            if other is None:
                seen[key] = index
            else:
                _union(other, index)

    grouped: dict[int, list[dict[str, Any]]] = {}
    for index, row in enumerate(rows):
        grouped.setdefault(_find(index), []).append(row)
    return list(grouped.values())


def _row_artist_is_excluded(
    row: dict[str, Any],
    excluded: set[str],
) -> bool:
    """True when EITHER the track artist or the album artist is excluded.

    Checking only the album artist is what let compilation tracks through:
    those rows carry "Various Artists" in ``album_artist`` while the artist the
    operator excluded is in ``artist``.
    """
    if not excluded:
        return False
    for field in ("artist", "track_artist", "album_artist"):
        raw = str(row.get(field) or "").strip()
        if not raw:
            continue
        candidates = {raw.casefold(), _essential_strip_guest_credit(raw).casefold()}
        # ⚠️ A featured credit is a credit: "Band feat. Excluded" still plays
        # the excluded act, so each guest name is checked as well.
        match = _ESSENTIAL_FEAT_RE.search(raw)
        if match:
            candidates.update(
                guest.strip().casefold()
                for guest in _ESSENTIAL_FEAT_SPLIT_RE.split(raw[match.end():])
                if guest and guest.strip()
            )
        if any(who and who in excluded for who in candidates):
            return True
    return False


def _is_excluded_essential_artist(artist: str) -> bool:
    """True when an artist must not get an Essential Collection."""
    if str(artist or "").strip().casefold() in _ESSENTIAL_EXCLUDED_ARTISTS:
        return True
    try:
        from helpers.config_helpers import is_artist_excluded_from_playlists

        return is_artist_excluded_from_playlists(artist)
    except Exception as exc:
        logger.debug("Excluded-artist config read failed", error=str(exc))
        return False


def _essential_strip_guest_credit(artist: str) -> str:
    match = _ESSENTIAL_FEAT_RE.search(str(artist or ""))
    if not match:
        return str(artist or "").strip()
    return str(artist or "")[: match.start()].strip()


def _refresh_all_essential_collections() -> int:
    try:
        from helpers import scan_log as _scan_log

        _scan_log.reset_playlist_outcomes()
        _scan_log.set_playlist_batch(True)
    except Exception:
        pass
    artists: list[str] = []
    _essential_min_stars = 4
    try:
        from helpers.config_helpers import get_rating_v2_config

        _v2_ess = get_rating_v2_config()
        if _v2_ess.get("enabled"):
            _essential_min_stars = max(
                1, min(5, int((_v2_ess.get("essential") or {}).get("min_stars") or 4))
            )
    except Exception:
        _essential_min_stars = 4
    # ⭐ An artist who only ever appears as the TRACK artist still earns a
    # collection. The track-artist branch carries the builder's own 12-track
    # minimum, so a one-off guest credit cannot spawn a playlist.
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT DISTINCT TRIM(COALESCE(NULLIF(album_artist, ''), artist)) AS artist
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= :min_stars
                      AND TRIM(COALESCE(NULLIF(album_artist, ''), artist)) <> ''

                    UNION

                    SELECT TRIM(artist) AS artist
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= :min_stars
                      AND TRIM(artist) <> ''
                    GROUP BY TRIM(artist)
                    HAVING COUNT(*) >= :min_tracks
                """),
                {
                    "min_tracks": _ESSENTIAL_MIN_TRACKS,
                    "min_stars": _essential_min_stars,
                },
            )
            artists = [str(r[0]) for r in result.fetchall() or [] if r and r[0]]
    except Exception as exc:
        logger.debug("Essential collection artist scan failed", error=str(exc))
        return 0

    # ⚠️ DEDUPE ON THE ARTIST'S IDENTITY, NOT ON THE RAW STRING.
    #
    # The library stores one act under several spellings — "The Anix" and
    # "Anix, The" both occur. ``casefold`` alone treats those as two artists, so
    # the same act got two Essential Collections (one under each name) and the
    # coverage report counted it twice.
    #
    # The winner is the spelling that is NOT the sort form, because that is the
    # one the library and Navidrome actually display.
    try:
        from helpers.normalization_service import essential_artist_key

        def _identity(value: str) -> str:
            return essential_artist_key(value) or value.casefold()

        def _is_sort_form(value: str) -> bool:
            return bool(
                re.fullmatch(r".+?,\s*the", str(value or "").strip(), re.IGNORECASE)
            )
    except Exception:  # pragma: no cover - defensive
        def _identity(value: str) -> str:
            return value.casefold()

        def _is_sort_form(value: str) -> bool:
            return False

    # Display form first, so a sort-form duplicate never wins the slot. When
    # both "The Offspring" and "Offspring" appear, prefer the leading-"The"
    # spelling because it is the one the library/artist pages actually display.
    ordered = sorted(
        artists,
        key=lambda a: (
            _is_sort_form(a),
            0 if str(a).casefold().startswith("the ") else 1,
            str(a).casefold(),
        ),
    )
    seen: set[str] = set()
    unique_artists: list[str] = []
    for artist in ordered:
        primary = _essential_strip_guest_credit(artist) or artist
        key = _identity(primary)
        if not key or key in seen:
            continue
        seen.add(key)
        unique_artists.append(primary)

    featured_rows: list[dict[str, Any]] = []
    if _essential_include_featured_enabled():
        featured_rows = _fetch_essential_featured_rows()

    refreshed = 0
    for artist in unique_artists:
        if _is_excluded_essential_artist(artist):
            continue
        try:
            if _sync_essential_playlist(artist, featured_rows=featured_rows):
                refreshed += 1
        except Exception as exc:
            logger.debug("Essential collection refresh failed", artist=artist, error=str(exc))
    # Cross-project vocalist collections are reconciled in the same pass. A
    # failure here must not abort the per-artist collections already synced.
    try:
        _refresh_all_essential_vocalist_collections()
    except Exception as exc:
        logger.debug("Essential vocalist collection refresh failed", error=str(exc))
    try:
        from helpers import scan_log as _scan_log

        _scan_log.set_playlist_batch(False)
        _scan_log.emit_playlist_summary()
    except Exception as exc:
        logger.debug("Playlist summary emit failed", error=str(exc))
    return refreshed


def _essential_playlists_enabled(options: dict[str, Any]) -> bool:
    flag = options.get("create_playlists")
    if flag is not None:
        return bool(flag)
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("essential_playlists_enabled", True))
    except Exception:
        return True


_NEW_MUSIC_MIN_TRACKS = 25
_NEW_MUSIC_MAX_TRACKS = 100


def _new_music_playlist_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("new_music_playlist_enabled", True))
    except Exception:
        return True


def _playlist_sync_succeeded(result: dict[str, Any] | None) -> bool:
    if not result:
        return False
    return bool(
        result.get("created")
        or result.get("updated")
        or result.get("unchanged")
        or result.get("skipped")
    )


# ---------------------------------------------------------------------------
# Seasonal (holiday) exclusion policy
# ---------------------------------------------------------------------------

#: The catch-all Christmas pool key and display.
#:
#: ⚠️ ONE LIST, NOT TWO. There used to be a separate "Holiday" pool alongside
#: the "Christmas" one, so a seasonal track whose GENRE was "Christmas" landed in
#: "Holiday - Top Tracks" while one identified only by its title landed in
#: "Christmas - Top Tracks" — two lists for one job, and a user could not tell
#: why a song was in one and not the other.
#:
#: The display keeps the word "Christmas" because the exclusion policy
#: (``_playlist_allows_christmas``) matches the marker as a SUBSTRING of the
#: playlist name — a bare "Holiday" name would no longer be recognised as
#: seasonal, and the policy would keep the list out of nothing.
_CHRISTMAS_POOL_KEY = "christmas holiday"
_CHRISTMAS_POOL_DISPLAY = "Christmas"


def _christmas_exclusion_enabled() -> bool:
    """True when Christmas music must be kept out of ordinary playlists."""
    try:
        from helpers.config_helpers import get_playlists_config
        return bool(get_playlists_config().get("exclude_christmas_from_playlists", True))
    except Exception:
        return True


def _christmas_playlist_marker() -> str:
    """The name fragment that marks a playlist as Christmas-eligible."""
    try:
        from helpers.config_helpers import get_playlists_config
        return str(
            get_playlists_config().get("christmas_playlist_marker") or "christmas"
        ).strip().lower() or "christmas"
    except Exception:
        return "christmas"


def _playlist_allows_christmas(playlist_name: str) -> bool:
    """True when ``playlist_name`` is allowed to contain Christmas tracks."""
    marker = _christmas_playlist_marker()
    return marker in str(playlist_name or "").casefold()


def _filter_christmas_rows(
    rows: list[dict[str, Any]],
    playlist_name: str,
) -> list[dict[str, Any]]:
    """Drop Christmas tracks unless ``playlist_name`` is a Christmas playlist."""
    if not _christmas_exclusion_enabled():
        return rows
    if _playlist_allows_christmas(playlist_name):
        return rows

    kept: list[dict[str, Any]] = []
    removed = 0
    for row in rows:
        if is_christmas_track(
            title=str(row.get("title") or ""),
            album=str(row.get("album") or ""),
            genres=row.get("genres"),
        ):
            removed += 1
            continue
        kept.append(row)

    if removed:
        # Per-playlist exclusion counts are routine, not scan events. There can
        # be one line per vocalist/artist collection (dozens per rebuild), so
        # this belongs in DEBUG only.
        logger.debug(
            "Excluded Christmas tracks from playlist",
            playlist=playlist_name,
            excluded=removed,
            kept=len(kept),
        )
    return kept


#: The New Music playlist's name. ONE source of truth: it is used by the
#: Christmas filter, the delete path, the sync call and the weekly-rotation
#: seed, and a literal typed in four places is how they drift apart.
_NEW_MUSIC_PLAYLIST_NAME = "New Music"


def _create_new_music_playlist() -> int:
    rows: list[dict[str, Any]] = []
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT id, title, album, file_path, duration,
                           artist AS track_artist, album_artist,
                           COALESCE(NULLIF(album_artist, ''), artist) AS artist,
                           COALESCE(stars, star_rating) AS stars,
                           COALESCE(is_live, 0) AS is_live,
                           COALESCE(is_compilation, 0) AS is_compilation,
                           COALESCE(popularity, final_score, 0) AS popularity_score,
                           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
                           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
                           genres,
                           COALESCE(navidrome_added_at, updated_at) AS added_at,
                           updated_at
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= 4
                      AND file_path IS NOT NULL AND TRIM(file_path) <> ''
                    ORDER BY COALESCE(navidrome_added_at, updated_at) DESC NULLS LAST
                    LIMIT :max_rows
                """),
                {"max_rows": _NEW_MUSIC_MAX_TRACKS * 5},
            )
            rows = [dict(r._mapping) for r in result.fetchall() or []]
    except Exception as exc:
        logger.debug("New Music fetch failed", error=str(exc))
        return 0

    try:
        from helpers.config_helpers import get_excluded_playlist_artists, get_playlists_config
        excluded_artists = get_excluded_playlist_artists()
        pl_cfg = get_playlists_config()
    except Exception:
        excluded_artists = set()
        pl_cfg = {}

    if excluded_artists:
        rows = [
            r for r in rows
            if not _row_artist_is_excluded(r, excluded_artists)
        ]

    rows = _filter_christmas_rows(rows, _NEW_MUSIC_PLAYLIST_NAME)
    # A ``dlimport-<uuid>`` row has no Navidrome song id yet; pushing it would be
    # dropped by Navidrome. Exclude it until a Navidrome import adopts it.
    rows = [
        r for r in rows
        if not str(r.get("id") or "").startswith("dlimport-")
    ]

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (
            _normalise_artist_key(row.get("artist")),
            _normalise_essential_title(str(row.get("title") or "")),
        )
        if not key[1]:
            continue
        grouped.setdefault(key, []).append(row)

    winners: list[dict[str, Any]] = []
    for group in grouped.values():
        group.sort(
            key=lambda r: (
                int(r.get("is_live") or 0),
                int(r.get("is_compilation") or 0),
                -int(r.get("stars") or 0),
                -float(r.get("popularity_score") or 0.0),
            )
        )
        winners.append(group[0])

    max_per_artist = _resolve_max_per_artist(pl_cfg)
    winners = _apply_artist_cap(winners, max_per_artist)
    if pl_cfg.get("playlist_interleave_artists", True):
        winners = _interleave_artists(winners)

    if len(winners) < _NEW_MUSIC_MIN_TRACKS:
        _delete_playlist_from_navidrome(_NEW_MUSIC_PLAYLIST_NAME)
        return 0

    winners = winners[:_NEW_MUSIC_MAX_TRACKS]

    # Rotation after the slice: the SAME tracks in a different sequence, once
    # per ISO week. See ``_weekly_shuffle`` for why the order matters.
    #
    # ⚠️ ``playlist_key`` must be the playlist's OWN name. This line once read
    # ``playlist_name`` — a name that exists in the sibling builders but NOT in
    # this function — so every New Music run raised NameError at this point and
    # the playlist silently stopped being generated. The function's own name is
    # now the constant above, so the two cannot disagree.
    winners = _weekly_shuffle(
        winners, playlist_key=_NEW_MUSIC_PLAYLIST_NAME, scope="new_music"
    )

    _song_ids = [str(r.get("id") or "").strip() for r in winners if str(r.get("id") or "").strip()]
    if not _song_ids:
        return 0

    try:
        sync_res = _sync_playlist_to_navidrome(_NEW_MUSIC_PLAYLIST_NAME, _song_ids, rows=winners)
        if not _playlist_sync_succeeded(sync_res):
            return 0
        if not sync_res.get("skipped"):
            log_scan_detail(
                f"[PLAYLIST] Synced '{_NEW_MUSIC_PLAYLIST_NAME}' to Navidrome "
                f"({len(_song_ids)} tracks)"
            )
        return len(_song_ids)
    except Exception as exc:
        logger.warning("New Music playlist sync failed", error=str(exc))
        return 0


def _essential_include_featured_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("essential_include_featured", True))
    except Exception:
        return True


#: The guest-credit separators the Essential Collection pre-filter looks for.
#:
#: ⚠️ A SINGLE ``LIKE`` BEATS EIGHTEEN ``ILIKE``s, AND THE PYTHON CHECK IS
#: STILL THE AUTHORITY. The featured-rows query used to run eight distinct
#: leading-wildcard ``ILIKE``s over three columns (``artist``, ``album_artist``,
#: ``title``). No index can serve a ``%x%`` pattern, so every call was a
#: sequential scan, and eight separate comparisons per column are much more work
#: than one.
#:
#: ``%feat%`` covers "feat", "feat." and "featuring"; ``%ft%`` covers " ft " and
#: "ft.". That is broader than the old list, which is SAFE here because every row
#: this returns is re-validated in Python by ``_track_has_featured_artist`` — a
#: false positive costs one comparison, while a false negative would silently
#: drop a guest track from its artist's Essential Collection.
#:
#: ``LOWER(col) LIKE`` rather than PostgreSQL's ``~*`` so the predicate is
#: portable to the SQLite test engine.
_ESSENTIAL_FEAT_SQL_TERMS: tuple[str, ...] = ("%feat%", "%ft%")


def _track_has_featured_artist(
    artist_field: str,
    target_artist: str,
    *,
    title_field: str = "",
    album_artist_field: str = "",
) -> bool:
    """True when *target_artist* is a guest credit in ANY track field.

    Navidrome/metadata correction can leave the guest credit in ``artist``
    (``Lead feat. Guest``), ``album_artist``, or the ``title``
    (``Song (feat. Guest)``). The old check inspected only ``artist`` and
    required whitespace before ``feat.``, so title/parenthesised credits never
    reached the guest artist's Essential Collection.
    """
    if not target_artist:
        return False
    target_key = re.sub(r"\s+", " ", target_artist).strip().casefold()
    for source in (artist_field, album_artist_field, title_field):
        text = str(source or "")
        if not text:
            continue
        for match in _ESSENTIAL_FEAT_RE.finditer(text):
            tail = text[match.end():]
            # Stop at the closing bracket of "(feat. Guest)" so the guest name
            # does not keep the ")" / "] [Live]" suffix.
            tail = re.split(r"[\)\]]", tail, maxsplit=1)[0]
            guests = _ESSENTIAL_FEAT_SPLIT_RE.split(tail)
            for guest in guests:
                guest_key = re.sub(
                    r"^(?:and|with)\s+", "", str(guest or "").strip(), flags=re.IGNORECASE
                )
                guest_key = re.sub(r"\s+", " ", guest_key).strip().casefold()
                if guest_key == target_key:
                    return True
    return False


def _fetch_essential_featured_rows() -> list[dict[str, Any]]:
    """4★+ rows that might carry a guest credit, for the Essential Collection.

    ⚠️ THE SQL IS A CHEAP PRE-FILTER; ``_track_has_featured_artist`` IS THE
    AUTHORITY.

    It used to run EIGHTEEN leading-wildcard ``ILIKE``s over three columns
    (``artist``, ``album_artist``, ``title``) — no index can serve a ``%x%``
    pattern, so every call was a sequential scan of ``tracks``. It is called once
    per scan, so this was a fixed cost rather than an N+1, but it was still the
    single most expensive query in finalise.

    The eight distinct patterns are now folded into ONE regex test per column,
    which PostgreSQL evaluates far more cheaply than eight separate ``ILIKE``
    comparisons, and — more importantly — the result set no longer has to be
    right: anything this returns is re-checked in Python by
    ``_track_has_featured_artist``, and a guest credit can only exist if SOME
    separator word is present. Widening the pre-filter is therefore safe (it can
    only add rows for Python to reject), while narrowing it would silently drop
    guest tracks.
    """
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT id, title, album, file_path, duration,
                           COALESCE(stars, star_rating) AS stars,
                           COALESCE(is_live, 0) AS is_live,
                           COALESCE(is_compilation, 0) AS is_compilation,
                           COALESCE(final_score, popularity, 0) AS final_score,
                           COALESCE(popularity, final_score, 0) AS popularity_score,
                           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
                           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
                          COALESCE(single_confidence, 'low') AS single_confidence,
                          COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats,
                           year, release_year, artist, album_artist, genres
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= 4
                      AND COALESCE(exclude_from_stats, FALSE) = FALSE
                      AND tracks.final_score IS NOT NULL
                      AND (
                          LOWER(artist) LIKE :feat_term
                          OR LOWER(artist) LIKE :ft_term
                          OR LOWER(album_artist) LIKE :feat_term
                          OR LOWER(album_artist) LIKE :ft_term
                          OR LOWER(title) LIKE :feat_term
                          OR LOWER(title) LIKE :ft_term
                      )
                """),
                # Six portable comparisons replace eighteen ILIKEs. Everything
                # this lets through is re-checked by
                # ``_track_has_featured_artist``.
                {"feat_term": "%feat%", "ft_term": "%ft%"},
            )
            return [dict(r._mapping) for r in (result.fetchall() or [])]
    except Exception as exc:
        logger.debug("Featured-track fetch failed", error=str(exc))
        return []


def _sync_essential_playlist(
    artist: str,
    artist_scores: list[float] | None = None,
    featured_rows: list[dict[str, Any]] | None = None,
    *,
    dry_run: bool = False,
) -> bool:
    """Build ONE artist's Essential Collection and sync it to Navidrome via the API.

    ``dry_run=True`` performs the FULL calculation — every filter, the percentile
    gate, the version filter, dedupe and ordering — and returns whether the
    collection WOULD be written, without creating, updating or deleting anything.
    It exists so the coverage report can say why an artist has no collection
    instead of only that it has none.
    """
    if _is_excluded_essential_artist(artist):
        return False
    artist = _essential_strip_guest_credit(artist) or artist
    if _is_excluded_essential_artist(artist):
        return False

    playlist_name = _essential_playlist_name(artist)

    _v2_cfg: dict[str, Any] = {}
    _v2_enabled = False
    try:
        from helpers.config_helpers import get_config, get_rating_v2_config

        cfg = (get_config() or {}).get("playlists") or {}
        max_tracks = max(1, int(cfg.get("essential_max_tracks", 50) or 50))
        _v2_cfg = get_rating_v2_config()
        _v2_enabled = bool(_v2_cfg.get("enabled"))
        if _v2_enabled:
            _v2_essential = _v2_cfg.get("essential") or {}
            max_tracks = max(
                1, int(_v2_essential.get("max_tracks") or max_tracks)
            )
            min_stars = max(1, min(5, int(_v2_essential.get("min_stars") or 4)))
        else:
            min_stars = 4
    except Exception:
        max_tracks = 50
        min_stars = 4

    # ⭐ Ordering is LISTENER REACH for this playlist (see STEP 5 below), not the
    # library-wide ``playlists.playlist_order_mode`` — that switch belongs to the
    # cross-artist builders, where a shared ordering is meaningful.

    if artist_scores is None:
        try:
            with db_session() as session:
                res = session.execute(
                    text(
                        "SELECT COALESCE(NULLIF(raw_score, 0), final_score) FROM tracks "
                        "WHERE LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))) "
                        "      = LOWER(TRIM(:artist)) "
                        "  AND COALESCE(NULLIF(raw_score, 0), final_score, 0) > 0"
                    ),
                    {"artist": artist},
                )
                artist_scores = [float(r[0]) for r in res.fetchall() or [] if r and r[0]]
        except Exception as exc:
            logger.debug("Essential artist score fetch failed", artist=artist, error=str(exc))
            artist_scores = []

    rows: list[dict[str, Any]] = []
    #: Whether the artist's rows were read at all. Gates the DELETE below: a
    #: fetch that raised is indistinguishable from "dropped below the minimum"
    #: once the rows have been filtered, and deleting on that evidence destroys
    #: a healthy playlist. Set False only when the query itself failed.
    _essential_fetch_was_complete = False
    # ⭐ BOTH credit fields establish membership. The album artist owns the
    # release; the track artist owns the performance. A track the target
    # performs on but does not own the album of (a compilation, a split,
    # another act's album) still belongs in their Essential Collection.
    # Previously only the album-artist side was fetched, so those rows never
    # even reached the membership filter below.
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT id, title, album, file_path, duration,
                           COALESCE(stars, star_rating) AS stars,
                           COALESCE(is_live, 0) AS is_live,
                           COALESCE(is_compilation, 0) AS is_compilation,
                           COALESCE(popularity, final_score, 0) AS popularity_score,
                           COALESCE(final_score, popularity, 0) AS final_score,
                           final_score AS raw_final_score,
                           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
                           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
                           COALESCE(listenbrainz_users, 0) AS listenbrainz_users,
                           v2_catalogue_percentile,
                           v2_album_percentile,
                           v2_adjusted_score,
                           -- ⭐ The high-confidence-single exemption below needs
                           -- this; it was never selected, so a live/remix take
                           -- could not be distinguished from a studio one.
                           COALESCE(single_confidence, 'low') AS single_confidence,
                           canonical_song_id, version_class,
                           COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats,
                           year, release_year, artist, album_artist, genres
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= :min_stars
                      AND COALESCE(exclude_from_stats, FALSE) = FALSE
                      AND tracks.final_score IS NOT NULL
                      AND (
                          LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))) = LOWER(TRIM(:artist))
                          OR LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))) LIKE :artist_prefix ESCAPE '\\'
                          OR LOWER(TRIM(artist)) = LOWER(TRIM(:artist))
                          OR LOWER(TRIM(artist)) LIKE :artist_prefix ESCAPE '\\'
                      )
                """),
                {
                    "artist": artist,
                    "artist_prefix": _escape_like(str(artist).strip().lower()) + " %",
                    "min_stars": min_stars,
                },
            )
            rows = [dict(r._mapping) for r in result.fetchall() or []]
            # The query completed, so a shortfall downstream is the library's
            # state rather than a failure to read it.
            _essential_fetch_was_complete = True
    except Exception as exc:
        logger.debug("Essential collection fetch failed", artist=artist, error=str(exc))

    _artist_lower = str(artist or "").strip().casefold()

    def _credit_is_the_artist(value: Any) -> bool:
        """True when ONE credit field names *artist* (exactly or as its lead).

        A guest credit (``Target feat. Guest``) belongs to ``Target``. The
        album artist owns the release and the track artist owns the
        performance, so EITHER field may establish membership — checking only
        ``album_artist or artist`` dropped every track the target performs on
        another act's album.
        """
        text = str(value or "").strip()
        if not text:
            return False
        if text.casefold() == _artist_lower:
            return True
        return bool(
            _ESSENTIAL_FEAT_RE.search(text)
            and _essential_strip_guest_credit(text).casefold() == _artist_lower
        )

    rows = [
        row
        for row in rows
        if _credit_is_the_artist(row.get("album_artist"))
        or _credit_is_the_artist(row.get("artist"))
    ]

    if _essential_include_featured_enabled():
        try:
            _feat_rows = featured_rows if featured_rows is not None else _fetch_essential_featured_rows()
            _matched_feat = 0
            for row in _feat_rows:
                if _track_has_featured_artist(
                    row.get("artist") or "",
                    artist,
                    title_field=row.get("title") or "",
                    album_artist_field=row.get("album_artist") or "",
                ):
                    rows.append(row)
                    _matched_feat += 1
            if _feat_rows:
                logger.debug(
                    "Essential featured merge",
                    artist=artist,
                    fetched=len(_feat_rows),
                    matched=_matched_feat,
                )
        except Exception as exc:
            logger.debug("Featured-track merge failed", artist=artist, error=str(exc))

    rows = _filter_christmas_rows(rows, playlist_name)

    # Hard membership floor: an Essential Collection is 4★/5★ only, and a row
    # the user excluded from statistics (or one the scan never scored) is not a
    # candidate. The SQL already filters, but featured rows and any future merge
    # path must not be able to reintroduce one — the audit found excluded and
    # scoreless memberships in Essentials.
    rows = [
        row for row in rows
        if int(row.get("stars") or 0) >= 4
        and not bool(row.get("exclude_from_stats"))
        and (
            "raw_final_score" not in row
            or row.get("raw_final_score") is not None
        )
    ]

    # A track whose FINAL genres hold only performance/seasonal markers (Cover,
    # Live, Christmas, …) has no musical genre. Keep it out of a best-of rather
    # than letting a marker-only tag fill a slot.
    try:
        from services.enrichment.genre_aggregation_service import (
            playlist_pool_genres,
        )

        rows = [
            row for row in rows
            if not str(row.get("genres") or "").strip()
            or playlist_pool_genres(row.get("genres"))
        ]
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Essential marker filter unavailable", error=str(exc))

    # ⭐ STEP 2 — DROP LIVE / REMIX / ACOUSTIC / DEMO TAKES, unless the take is a
    # HIGH-CONFIDENCE SINGLE.
    #
    # This path had NO version filter at all: ``_track_is_playlist_eligible``
    # exists and is used by the genre builders, but the Essential builder never
    # called it, so a live take survived whenever it happened to be the only copy
    # and could even rank high on its own score. The spec asks for the exclusion
    # with one exemption, which is what ``_essential_version_ok`` encodes.
    _before_version_filter = len(rows)
    rows = [row for row in rows if _essential_version_ok(row)]
    if len(rows) != _before_version_filter:
        logger.debug(
            "Essential: dropped alternate versions",
            artist=artist, dropped=_before_version_filter - len(rows),
        )

    # ⚠️ Check the TRACK artist as well as the album artist. A compilation row
    # stores "Various Artists" (or the album's artist) in ``album_artist`` while
    # the excluded act is in ``artist``, so an album-artist-only check let those
    # tracks through.
    try:
        from helpers.config_helpers import get_excluded_playlist_artists

        _excluded_artists = get_excluded_playlist_artists()
    except Exception as exc:
        logger.debug("Excluded-artist config read failed", error=str(exc))
        _excluded_artists = set()
    if _excluded_artists:
        rows = [
            row for row in rows
            if not _row_artist_is_excluded(row, _excluded_artists)
        ]

    def _track_year(row: dict[str, Any]) -> int:
        raw = row.get("release_year") or row.get("year") or 0
        try:
            val = int(float(raw)) if str(raw).strip() else 0
            return val if val > 0 else 9999
        except (TypeError, ValueError):
            return 9999

    # ⭐ STEP 3 — THE 80TH-PERCENTILE GATE.
    #
    # A track belongs in the collection when it is 4★+ AND either a
    # high-confidence single, or at/above the artist's 80th percentile of
    # listener reach.
    #
    # ⚠️ THE PERCENTILE IS COMPUTED FROM PRIMARY-ARTIST TRACKS ONLY. Featured
    # tracks are COMPARED against that threshold but must never SHIFT it:
    # a guest slot on someone else's hit says nothing about this artist's own
    # catalogue, and letting features into the basis would drag the bar around
    # with the artist's collaborations rather than their records.
    _primary_reach = [
        _essential_reach(row) for row in rows
        if _essential_is_primary_credit(row, _artist_lower)
    ]
    _percentile_80 = _essential_percentile(_primary_reach, 0.80)
    if _percentile_80 is None:
        # No usable reach data at all: do not gate, or a sparse artist would
        # silently produce an EMPTY collection.
        _gated = rows
    else:
        _above = [
            row for row in rows
            if _essential_is_high_confidence_single(row)
            or (_essential_reach(row) or 0.0) >= _percentile_80
        ]
        # ⚠️⚠️ THE GATE MUST NOT MAKE A COLLECTION IMPOSSIBLE.
        #
        # Reported (the Ad Infinitum case): 19 eligible 5★ tracks, and the
        # collection was DELETED with "winners=9, required=12". The gate keeps
        # only the tracks at/above the artist's 80th percentile of reach — by
        # definition about a fifth of them — so an artist with fewer than
        # ~60 eligible tracks can NEVER reach the 12-track minimum. The more
        # consistent an artist's catalogue, the higher the threshold rises and
        # the fewer tracks clear it: consistency was punished.
        #
        # The tracks it set aside are reused AFTER the duplicate grouping (see
        # ``_gate_set_aside`` below) — filling to 12 ROWS here is not enough,
        # because grouping then collapses duplicates and can still leave 11.
        _gated = _above
    if len(_gated) != len(rows):
        logger.debug(
            "Essential: 80th-percentile gate applied",
            artist=artist, kept=len(_gated), of=len(rows),
            threshold=round(_percentile_80 or 0, 1),
            basis=len(_primary_reach),
        )

    # ⚠️ THE TRACKS THE GATE SET ASIDE ARE KEPT FOR A SECOND CHANCE BELOW.
    #
    # The restore-to-minimum happens AFTER the duplicate grouping, because
    # grouping REDUCES the count: filling to 12 rows and then collapsing two
    # copies of one song yields 11 winners, and the collection is deleted
    # anyway. That is exactly the reported "A Perfect Circle winners=11
    # required=12" — the gate had restored them to 12 rows.
    _gate_set_aside = [
        row for row in rows if id(row) not in {id(r) for r in _gated}
    ]
    _gate_set_aside.sort(key=lambda r: -float(_essential_reach(r) or 0.0))
    rows = _gated

    winners: list[dict[str, Any]] = []
    for group in _group_duplicate_tracks(rows):
        # ⭐ STEP 6 — prefer the ORIGINAL ALBUM version.
        #
        # For a featured track the copy on the HOST artist's own release is the
        # right one; a compilation or soundtrack appearance is a re-release and
        # its rows carry the compilation's shape (different neighbours, a
        # different album-relative score). ``is_compilation`` is the only signal
        # the row carries for that, so it sorts before the score tiebreak.
        group.sort(
            key=lambda r: (
                _version_class_rank(r),
                int(r.get("is_live") or 0),
                int(r.get("is_compilation") or 0),
                -int(r.get("stars") or 0),
                -float(_essential_reach(r) or 0.0),
                -float(
                    r.get("popularity_score")
                    or r.get("popularity")
                    or r.get("final_score")
                    or 0
                ),
                _track_year(r),
                str(r.get("title") or "").casefold(),
            ),
        )
        winners.append(group[0])

    # ⭐ THE RESTORE-TO-MINIMUM, AFTER GROUPING.
    #
    # Reported: "A Perfect Circle winners=11 required=12" with 16 eligible
    # tracks. The gate had already been relaxed to fill 12 ROWS — but grouping
    # collapsed two copies of one song, leaving 11 distinct winners, and the
    # collection was deleted. The minimum is a count of SONGS, so it has to be
    # satisfied after duplicates are merged.
    #
    # Tracks the gate set aside are re-admitted highest-reach first, skipping
    # any that duplicate a song already chosen, until the minimum is met or the
    # evidence is exhausted. A genuinely thin artist still fails.
    if len(winners) < _ESSENTIAL_MIN_TRACKS and _gate_set_aside:
        _chosen_songs = {
            str(r.get("canonical_song_id") or _normalise_essential_title(str(r.get("title") or "")))
            for r in winners
        }
        _added = 0
        for row in _gate_set_aside:
            if len(winners) >= _ESSENTIAL_MIN_TRACKS:
                break
            song_key = str(
                row.get("canonical_song_id")
                or _normalise_essential_title(str(row.get("title") or ""))
            )
            if song_key in _chosen_songs:
                continue  # a second copy of a song already in the list
            _chosen_songs.add(song_key)
            winners.append(row)
            _added += 1
        if _added:
            logger.debug(
                "Essential: restored tracks from below the percentile gate to "
                "reach the minimum",
                artist=artist,
                restored=_added,
                winners=len(winners),
                required=_ESSENTIAL_MIN_TRACKS,
            )

    # ⭐ STEP 5 — STAR TIER first, then POPULARITY inside each tier.
    #
    # 5★ tracks lead, then 4★, and WITHIN each tier the order is listener reach
    # (Last.fm, falling back to ListenBrainz — ``_essential_reach``). There is
    # still no separate "features" section: a feature competes on the same reach
    # number as everything else, it simply sits in its own star tier.
    #
    # ⚠️ This is a deliberate revision. It briefly ordered by reach ALONE, which
    # put a huge 4★ track above the artist's biggest 5★ hit — the tier is part of
    # what this playlist says, so it leads.
    #
    # No per-artist cap or interleave: this playlist is ONE artist's best-of, so
    # a cap would truncate it at ``max_per_artist``.
    #
    # Rating V2 changes WHAT the order means: stars decide eligibility, then the
    # age-adjusted catalogue percentile leads. A 4★ track at catalogue 0.95 was
    # held out of 5★ by an album slot cap; it still belongs above a 5★ album
    # standout at catalogue 0.72. The old order is kept whenever V2 diagnostics
    # are absent, so a V1 rollback and a not-yet-rated library are unchanged.
    _v2_ranking = _v2_enabled and any(
        row.get("v2_catalogue_percentile") is not None for row in winners
    )

    if _v2_ranking:
        _v2_sort_tokens = list(
            ((_v2_cfg.get("essential") or {}).get("sort") or [])
        )
        if not _v2_sort_tokens:
            _v2_sort_tokens = [
                "catalogue_percentile_desc",
                "stars_desc",
                "album_percentile_desc",
                "adjusted_score_desc",
                "listenbrainz_users_desc",
            ]

        def _v2_sort_key(row: dict[str, Any]) -> tuple:
            values: list[Any] = []
            for token in _v2_sort_tokens:
                key = str(token).strip().lower()
                if key == "catalogue_percentile_desc":
                    values.append(-float(row.get("v2_catalogue_percentile") or 0.0))
                elif key == "stars_desc":
                    values.append(-int(row.get("stars") or 0))
                elif key == "album_percentile_desc":
                    values.append(-float(row.get("v2_album_percentile") or 0.0))
                elif key == "adjusted_score_desc":
                    values.append(-float(row.get("v2_adjusted_score") or 0.0))
                elif key == "listenbrainz_users_desc":
                    values.append(-int(row.get("listenbrainz_users") or 0))
            values.extend([
                str(row.get("title") or "").casefold(),
                str(row.get("id") or ""),
            ])
            return tuple(values)

        winners = sorted(winners, key=_v2_sort_key)
    else:
        winners = sorted(
            winners,
            key=lambda r: (
                -int(r.get("stars") or 0),
                -float(_essential_reach(r) or 0.0),
                str(r.get("title") or "").casefold(),
                str(r.get("id") or ""),
            ),
        )
    winners = [row for row in winners if int(row.get("stars") or 0) >= min_stars]
    winners = winners[:max_tracks]

    # The minimum is a count of the FINAL playlist members. Checking before
    # the star floor / cap let a short list through (e.g. 4★ featured rows
    # under a Rating V2 5★ floor), creating a playlist under the 12-track
    # minimum that the next pass then removed. Only an EXISTING playlist is
    # deleted when the final count drops below the floor.
    if len(winners) < _ESSENTIAL_MIN_TRACKS:
        if dry_run:
            return False
        # ⚠️⚠️ DO NOT DELETE ON A FETCH THAT SIMPLY FAILED.
        #
        # ``winners`` is POST-filter, so an empty/partial ``rows`` set looks
        # identical to "this artist genuinely dropped below the minimum": a DB
        # hiccup, a ``final_score IS NULL`` during a partial run, or a run that
        # only visited some of the artist's albums would all delete a healthy
        # playlist. Deleting is the one destructive action here, so it requires
        # positive evidence that the library was actually read.
        #
        # ``_essential_fetch_was_complete`` is that evidence: the source query
        # succeeded AND returned at least one row for this artist. When it did
        # not, the playlist is LEFT ALONE and the skip is logged.
        if not _essential_fetch_was_complete:
            logger.warning(
                "Essential collection kept — the artist's tracks could not be "
                "read completely this pass, so the shortfall is not trusted",
                artist=artist,
                playlist=playlist_name,
                winners=len(winners),
                required=_ESSENTIAL_MIN_TRACKS,
                fetched=len(rows),
            )
            return False
        _deleted = _delete_playlist_from_navidrome(playlist_name)
        if _deleted:
            logger.info(
                "Deleting Essential Collection — below the minimum on a complete read",
                artist=artist,
                playlist=playlist_name,
                winners=len(winners),
                required=_ESSENTIAL_MIN_TRACKS,
            )
        else:
            logger.debug(
                "Essential collection not built — below the minimum and no "
                "existing playlist to remove",
                artist=artist,
                playlist=playlist_name,
                winners=len(winners),
                required=_ESSENTIAL_MIN_TRACKS,
            )
        return False

    # ⭐ NO ROTATION BY DEFAULT — the order IS this playlist's information.
    #
    # An Essential Collection is a ranked best-of for ONE artist: track 1 is
    # their strongest and the last row their weakest. Shuffling it (as the
    # single global switch used to do) throws away the only thing the list says.
    # The call is still made so the family switch on the Config page can turn
    # rotation on for someone who wants it, and so the "rotation runs after the
    # cap" contract holds for every builder.
    winners = _weekly_shuffle(winners, playlist_key=playlist_name, scope="essential")

    _song_ids = [str(r.get("id") or "").strip() for r in winners if str(r.get("id") or "").strip()]
    if not _song_ids:
        return False
    if dry_run:
        # Every filter has run and the list is non-empty: this playlist WOULD be
        # written. Nothing has been touched.
        return True

    try:
        sync_res = _sync_playlist_to_navidrome(
            playlist_name,
            _song_ids,
            rows=winners,
            name_key=_essential_playlist_name_key,
        )
        if not _playlist_sync_succeeded(sync_res):
            return False
        if sync_res.get("skipped"):
            return True
        try:
            from services.playlists.playlist_service import attach_playlist_cover
            attach_playlist_cover(
                playlist_name,
                artist,
                playlist_id=str(sync_res.get("playlist_id") or "") or None,
            )
        except Exception as cover_exc:
            logger.debug("Playlist cover attach failed", playlist=playlist_name, error=str(cover_exc))
        return True
    except Exception as exc:
        logger.warning("Essential collection API sync failed", artist=artist, error=str(exc))
        return False


# ---------------------------------------------------------------------------
# Essential VOCALIST collections (cross-project best-ofs)
# ---------------------------------------------------------------------------
#
# An Essential Collection belongs to ONE album artist. A VOCALIST collection is
# different: it gathers the 4★/5★ recordings a vocalist sang on across every
# project — their own releases AND guest appearances on other artists' releases.
# The thresholds below are the product requirements: a collection is only built
# when the vocalist is genuinely cross-project, so a one-off guest or a
# single-band artist cannot produce one.

def _essential_vocalists_config() -> dict[str, Any]:
    try:
        from helpers.config_helpers import get_playlists_config

        return get_playlists_config() or {}
    except Exception:
        return {}


def _essential_vocalist_playlist_name(vocalist: str) -> str:
    cfg = _essential_vocalists_config()
    template = str(
        cfg.get("essential_vocalists_name_template")
        or "{artist} - Essential Vocalist Collection"
    )
    try:
        from helpers.normalization_service import essential_display_artist_name

        display = essential_display_artist_name(vocalist)
    except Exception:
        display = vocalist
    return (
        str(template).replace("{artist}", display).strip()
        or f"{display} - Essential Vocalist Collection"
    )


def _row_vocalist_names(row: dict[str, Any]) -> list[str]:
    """The CONFIRMED vocalists stored on the row (JSON list)."""
    raw = row.get("vocalists")
    if isinstance(raw, (list, tuple, set)):
        parsed: Any = list(raw)
    else:
        text_value = str(raw or "").strip()
        if not text_value:
            return []
        try:
            parsed = json.loads(text_value)
        except Exception:
            parsed = [part.strip() for part in text_value.split(",")]
    if not isinstance(parsed, (list, tuple)):
        parsed = [parsed]
    names: list[str] = []
    for value in parsed:
        if isinstance(value, dict):
            value = value.get("name")
        name = str(value or "").strip()
        if name and name.casefold() not in {n.casefold() for n in names}:
            names.append(name)
    return names


def _row_featured_names(row: dict[str, Any]) -> list[str]:
    """Guest names parsed from the artist / album artist / title fields."""
    names: list[str] = []
    for source in (
        row.get("artist") or "",
        row.get("album_artist") or "",
        row.get("title") or "",
    ):
        text_value = str(source or "")
        for match in _ESSENTIAL_FEAT_RE.finditer(text_value):
            tail = re.split(r"[\)\]]", text_value[match.end():], maxsplit=1)[0]
            for guest in _ESSENTIAL_FEAT_SPLIT_RE.split(tail):
                guest = re.sub(
                    r"^(?:and|with)\s+",
                    "",
                    str(guest or "").strip(),
                    flags=re.IGNORECASE,
                )
                guest = re.sub(r"\s+", " ", guest).strip()
                if guest and guest.casefold() not in {n.casefold() for n in names}:
                    names.append(guest)
    return names


def _row_is_vocalist(
    row: dict[str, Any],
    vocalist: str,
    *,
    include_featured: bool = True,
) -> bool:
    """Whether *vocalist* sang on this recording.

    Confirmed ``vocalists`` (MB performer/vocal relations) are authoritative when
    present. Their own album/track credit also counts (a solo/band project).
    Rows scanned before the vocalist column existed fall back to the guest
    credits in artist/album artist/title.
    """
    from services.catalog.album_classification_service import (
        is_instrumental_track_title,
    )

    target = _normalise_artist_key(vocalist)
    if not target:
        return False
    if is_instrumental_track_title(str(row.get("title") or "")):
        return False

    # Confirmed performer relations are authoritative. In particular, the
    # album artist being "Lacuna Coil" does NOT mean "Lacuna Coil" sang on the
    # track: MusicBrainz may name Cristina Scabbia as the vocalist. Checking
    # the own-credit first turned every band album into a vocalist collection.
    confirmed = _row_vocalist_names(row)
    if confirmed:
        return any(_normalise_artist_key(name) == target for name in confirmed)

    # Rows scanned before the vocalist column existed have no confirmed data.
    # Fall back to their own credits / guest credits so existing collections do
    # not disappear before the next metadata pass backfills the column.
    if _normalise_artist_key(row.get("artist")) == target:
        return True
    if _normalise_artist_key(row.get("album_artist")) == target:
        return True
    if not include_featured:
        return False
    return _track_has_featured_artist(
        str(row.get("artist") or ""),
        vocalist,
        title_field=str(row.get("title") or ""),
        album_artist_field=str(row.get("album_artist") or ""),
    )


def _vocalist_project_key(row: dict[str, Any]) -> str:
    """The PROJECT a row belongs to for cross-project depth."""
    from helpers.normalization_service import is_track_artist_placeholder

    album_artist = _essential_strip_guest_credit(
        str(row.get("album_artist") or "")
    ) or ""
    if not album_artist or is_track_artist_placeholder(album_artist):
        album_artist = _essential_strip_guest_credit(
            str(row.get("artist") or "")
        ) or ""
    return _normalise_artist_key(album_artist)


def _vocalist_release_group_key(row: dict[str, Any]) -> str:
    group = str(row.get("musicbrainz_releasegroupid") or "").strip()
    if group:
        return group.casefold()
    album = _normalise_essential_title(str(row.get("album") or ""))
    project = _vocalist_project_key(row)
    return f"{project}::{album}" if album else ""


def _fetch_essential_vocalist_rows() -> list[dict[str, Any]]:
    try:
        with db_session() as session:
            result = session.execute(
                text("""
                    SELECT id, title, album, file_path, duration,
                           COALESCE(stars, star_rating) AS stars,
                           COALESCE(is_live, 0) AS is_live,
                           COALESCE(is_compilation, 0) AS is_compilation,
                           COALESCE(popularity, final_score, 0) AS popularity_score,
                           COALESCE(final_score, popularity, 0) AS final_score,
                           final_score AS raw_final_score,
                           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
                           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
                           year, release_year, artist, album_artist, genres,
                           vocalists, musicbrainz_releasegroupid
                    FROM tracks
                    WHERE COALESCE(stars, star_rating) >= 4
                """),
            )
            return [dict(r._mapping) for r in result.fetchall() or []]
    except Exception as exc:
        logger.debug("Essential vocalist row fetch failed", error=str(exc))
        return []


def _vocalist_candidates_from_rows(
    rows: list[dict[str, Any]],
) -> dict[str, str]:
    """``{casefolded name: display name}`` of CONFIRMED vocalists.

    Only recording-level vocal relations may create a collection. Deriving
    candidates from an artist/album-artist credit produced band playlists
    ("Lacuna Coil - Essential Vocalist Collection") instead of their singer,
    because a band credit is not evidence that the band sang the track.
    """
    from helpers.normalization_service import is_track_artist_placeholder

    names: dict[str, str] = {}

    def _add(value: Any) -> None:
        name = str(value or "").strip()
        if not name or is_track_artist_placeholder(name):
            return
        key = _normalise_artist_key(name)
        # Prefer the longest spelling as the display ("Melissa Bonny" over
        # "Melissa"), while the key remains the casefolded name.
        if key not in names or len(name) > len(names[key]):
            names[key] = name

    # A name that only ever appears as the row's own artist/album artist is
    # not cross-project vocal evidence. This is what keeps old artist-credit
    # fallback values ("Pantera", "Lacuna Coil") out of the vocalist family:
    # those names equal the credit on every row, while a real singer's name
    # (Cristina Scabbia on a Lacuna Coil track) does not. A solo artist with
    # guest appearances still qualifies through the outside-credit rows.
    outside_own: set[str] = set()
    for row in rows:
        confirmed = _row_vocalist_names(row)
        if not confirmed:
            continue
        own = {
            _normalise_artist_key(row.get("artist")),
            _normalise_artist_key(row.get("album_artist")),
        }
        for name in confirmed:
            key = _normalise_artist_key(name)
            if key and key not in own:
                outside_own.add(key)
            _add(name)

    return {
        key: display
        for key, display in names.items()
        if key in outside_own
    }


def _essential_vocalist_meets_thresholds(
    winners: list[dict[str, Any]],
    cfg: dict[str, Any],
) -> bool:
    if len(winners) < int(cfg.get("essential_vocalists_min_tracks", 15) or 15):
        return False

    release_groups = {
        group
        for group in (
            _vocalist_release_group_key(row) for row in winners
            if not int(row.get("is_compilation") or 0)
        )
        if group
    }
    if len(release_groups) < int(
        cfg.get("essential_vocalists_min_release_groups", 4) or 4
    ):
        return False

    projects: dict[str, int] = {}
    for row in winners:
        project = _vocalist_project_key(row)
        if project:
            projects[project] = projects.get(project, 0) + 1
    if not projects:
        return False

    min_project_tracks = int(
        cfg.get("essential_vocalists_min_project_tracks", 5) or 5
    )
    projects_with_depth = sum(
        1 for count in projects.values() if count >= min_project_tracks
    )
    min_projects_with_five = int(
        cfg.get("essential_vocalists_min_projects_with_five", 2) or 2
    )
    min_projects = int(cfg.get("essential_vocalists_min_projects", 3) or 3)
    if projects_with_depth < min_projects_with_five and len(projects) < min_projects:
        return False

    dominant = max(projects.values())
    outside = len(winners) - dominant
    if outside < int(
        cfg.get("essential_vocalists_min_outside_dominant", 5) or 5
    ):
        return False
    ratio = float(cfg.get("essential_vocalists_min_outside_ratio", 0.25) or 0.25)
    return (outside / len(winners)) >= ratio


def _sync_essential_vocalist_collection(
    vocalist: str,
    rows: list[dict[str, Any]] | None = None,
) -> bool:
    """Build ONE vocalist's cross-project Essential Vocalist collection."""
    cfg = _essential_vocalists_config()
    if not cfg.get("essential_vocalists_enabled", True):
        return False
    vocalist = str(vocalist or "").strip()
    if not vocalist or _is_excluded_essential_artist(vocalist):
        return False
    try:
        from helpers.config_helpers import is_artist_excluded_from_playlists

        if is_artist_excluded_from_playlists(vocalist):
            return False
    except Exception:
        pass

    playlist_name = _essential_vocalist_playlist_name(vocalist)
    include_featured = bool(cfg.get("essential_vocalists_include_featured", True))

    if rows is None:
        rows = _fetch_essential_vocalist_rows()

    matched = [
        row for row in rows
        if int(row.get("stars") or 0) >= 4
        and _row_is_vocalist(row, vocalist, include_featured=include_featured)
    ]
    matched = _filter_christmas_rows(matched, playlist_name)

    try:
        from helpers.config_helpers import get_excluded_playlist_artists

        excluded_artists = get_excluded_playlist_artists()
    except Exception:
        excluded_artists = set()
    if excluded_artists:
        matched = [
            row for row in matched
            if not _row_artist_is_excluded(row, excluded_artists)
        ]

    winners: list[dict[str, Any]] = []
    for group in _group_duplicate_tracks(matched):
        group.sort(
            key=lambda r: (
                int(r.get("is_live") or 0),
                -int(r.get("stars") or 0),
                -float(
                    r.get("popularity_score")
                    or r.get("popularity")
                    or r.get("final_score")
                    or 0
                ),
                -float(cross_album_track_score(r)),
                int(r.get("is_compilation") or 0),
                str(r.get("title") or "").casefold(),
            ),
        )
        winners.append(group[0])

    if not _essential_vocalist_meets_thresholds(winners, cfg):
        _delete_playlist_from_navidrome(playlist_name)
        return False

    winners = _ordered_playlist_rows(winners, order_mode="popularity_score")
    winners = winners[: int(cfg.get("essential_vocalists_max_tracks", 50) or 50)]
    song_ids = [
        str(row.get("id") or "").strip()
        for row in winners
        if str(row.get("id") or "").strip()
    ]
    if not song_ids:
        return False

    try:
        sync_res = _sync_playlist_to_navidrome(
            playlist_name,
            song_ids,
            rows=winners,
            name_key=_essential_playlist_name_key,
        )
        if not _playlist_sync_succeeded(sync_res):
            return False
        if sync_res.get("skipped"):
            return True
        try:
            from services.playlists.playlist_service import attach_playlist_cover
            attach_playlist_cover(
                playlist_name,
                vocalist,
                playlist_id=str(sync_res.get("playlist_id") or "") or None,
            )
        except Exception as cover_exc:
            logger.debug(
                "Vocalist playlist cover attach failed",
                playlist=playlist_name,
                error=str(cover_exc),
            )
        return True
    except Exception as exc:
        logger.warning(
            "Essential vocalist collection API sync failed",
            vocalist=vocalist,
            error=str(exc),
        )
        return False


def _refresh_all_essential_vocalist_collections() -> int:
    """Reconcile every cross-project vocalist collection in one pass."""
    cfg = _essential_vocalists_config()
    if not cfg.get("essential_vocalists_enabled", True):
        return 0
    rows = _fetch_essential_vocalist_rows()
    if not rows:
        return 0

    include_featured = bool(cfg.get("essential_vocalists_include_featured", True))
    min_tracks = int(cfg.get("essential_vocalists_min_tracks", 15) or 15)
    candidates = _vocalist_candidates_from_rows(rows)

    # Index rows by vocalist ONCE. The naive loop below was O(candidates x
    # rows) — a large library has thousands of featured names, so it multiplied
    # out to tens of millions of comparisons per refresh.
    index: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        names: set[str] = set()
        confirmed = _row_vocalist_names(row)
        if confirmed:
            names.update(confirmed)
        else:
            primary = _essential_strip_guest_credit(str(row.get("artist") or ""))
            names.add(primary or str(row.get("artist") or ""))
            names.add(
                _essential_strip_guest_credit(str(row.get("album_artist") or ""))
            )
            if include_featured:
                names.update(_row_featured_names(row))
        # Their own album/track credit is accepted by ``_row_is_vocalist`` even
        # when confirmed performer relations list someone else.
        names.add(str(row.get("artist") or ""))
        names.add(str(row.get("album_artist") or ""))
        for name in names:
            key = _normalise_artist_key(name)
            if key:
                index[key].append(row)

    refreshed = 0
    keep_playlist_names: set[str] = set()
    for name in candidates.values():
        if _is_excluded_essential_artist(name):
            continue
        try:
            from helpers.config_helpers import is_artist_excluded_from_playlists

            if is_artist_excluded_from_playlists(name):
                continue
        except Exception:
            pass
        try:
            qualifying = [
                row for row in index.get(_normalise_artist_key(name), [])
                if _row_is_vocalist(
                    row, name, include_featured=include_featured
                )
            ]
            # Do not pay a Navidrome delete round-trip for a name that cannot
            # possibly have a collection; only names clearing the track floor
            # are reconciled (and cleaned up if they fail another threshold).
            if len(qualifying) < min_tracks:
                continue
            keep_playlist_names.add(_essential_vocalist_playlist_name(name))
            if _sync_essential_vocalist_collection(name, rows=qualifying):
                refreshed += 1
        except Exception as exc:
            logger.debug(
                "Essential vocalist collection refresh failed",
                vocalist=name,
                error=str(exc),
            )

    # Old artist-credit fallback values produced band playlists (for example
    # "Pantera - Essential Vocalist Collection"). Those names are no longer
    # candidates, so reconcile the family by removing managed vocalist
    # playlists this pass did not produce. Ownership still comes from the
    # playlist index; an unavailable index deletes nothing.
    _sweep_orphaned_vocalist_playlists(keep_playlist_names)
    return refreshed


def _sweep_orphaned_vocalist_playlists(
    keep_playlist_names: set[str],
) -> int:
    """Delete managed vocalist playlists no current confirmed vocalist owns."""
    from services.playlists.playlist_taxonomy import ESSENTIAL_VOCALIST

    index_types, index_available = _managed_type_map_for_cleanup()
    if not index_available:
        logger.info(
            "Vocalist sweep skipped — ownership index unavailable; "
            "refusing to delete on a name alone"
        )
        return 0

    keep_keys = {
        _essential_playlist_name_key(name)
        for name in keep_playlist_names
        if str(name).strip()
    }
    swept = 0
    for client in _navidrome_clients():
        try:
            playlists = client.fetch_all_playlists() or []
        except Exception as exc:
            logger.debug("Vocalist sweep listing failed", error=str(exc))
            continue
        for playlist in playlists:
            name = str(playlist.get("name") or "").strip()
            name_cf = name.casefold()
            if not name_cf or _essential_playlist_name_key(name) in keep_keys:
                continue
            if index_types.get(name_cf) != ESSENTIAL_VOCALIST:
                continue
            playlist_id = str(playlist.get("id") or "").strip()
            if playlist_id and client.delete_playlist(playlist_id):
                _forget_playlist_push(name)
                swept += 1
                logger.info("Swept orphaned vocalist playlist", name=name)
    if swept:
        log_unified(
            f"🧹 Playlist: swept {swept} orphaned vocalist playlist(s) "
            "from Navidrome"
        )
    return swept


def _vocalist_for_essential_vocalist_playlist(playlist_name: str) -> str:
    wanted = str(playlist_name or "").strip().casefold()
    if not wanted:
        return ""
    try:
        from helpers.normalization_service import essential_artist_key

        wanted_identity = essential_artist_key(
            wanted[: -len(" - Essential Vocalist Collection")]
            if wanted.endswith(" - essential vocalist collection")
            else wanted
        )
    except Exception:
        wanted_identity = wanted
    rows = _fetch_essential_vocalist_rows()
    for name in _vocalist_candidates_from_rows(rows).values():
        if not name:
            continue
        try:
            from helpers.normalization_service import essential_artist_key

            candidate_identity = essential_artist_key(name)
        except Exception:
            candidate_identity = str(name).strip().casefold()
        if candidate_identity == wanted_identity:
            return name
    return ""




_GENRE_PLAYLIST_DEFAULT_MAX_TRACKS = 300


def _resolve_genre_max_tracks(cfg: dict[str, Any]) -> int | None:
    """Max tracks per genre playlist; ``None`` means UNLIMITED."""
    raw = cfg.get("genre_playlists_max_tracks", _GENRE_PLAYLIST_DEFAULT_MAX_TRACKS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _GENRE_PLAYLIST_DEFAULT_MAX_TRACKS
    if value <= 0:
        return None
    return value


def _genre_playlists_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("genre_playlists_enabled", True))
    except Exception:
        return True


def _genre_playlists_delete_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("genre_playlists_delete_enabled", True))
    except Exception:
        return True


def _genre_playlists_active() -> bool:
    return _genre_playlists_enabled() or _genre_playlists_delete_enabled()


def _genre_playlist_name(genre: str) -> str:
    try:
        from helpers.config_helpers import get_config
        template = str(
            (get_config().get("playlists") or {}).get("genre_playlists_name_template")
            or "{genre} - Top Tracks"
        )
    except Exception:
        template = "{genre} - Top Tracks"
    return str(template).replace("{genre}", genre).strip() or f"{genre} - Top Tracks"


def _display_genre(genre: str) -> str:
    return " ".join(
        w.capitalize() if not (w and w[0].isdigit()) else w
        for w in str(genre or "").split()
    )


# ---------------------------------------------------------------------------
# Navidrome client + playlist push caches
# ---------------------------------------------------------------------------

_CLIENTS_LOCK = threading.Lock()
_CLIENTS_CACHE: list[Any] | None = None
_CLIENTS_CACHED_AT = 0.0
_CLIENTS_TTL_SECONDS = 300.0

_PLAYLIST_SIG_LOCK = threading.Lock()
_PLAYLIST_SIGNATURES: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_PLAYLIST_SIG_MAX = 2000
#: A remembered push expires after this long, so a playlist deleted or edited
#: in Navidrome's own UI is re-pushed without needing an app restart.
_PLAYLIST_SIG_TTL_SECONDS = 3600.0


def _navidrome_server_key(base_url: str) -> str:
    """A comparison key that identifies the SERVER behind a base URL."""
    text_val = str(base_url or "").strip().rstrip("/")
    if not text_val:
        return ""
    try:
        parts = urlsplit(text_val)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}"
    except Exception:
        pass
    return text_val.casefold()


def _navidrome_clients() -> list[Any]:
    """One client per SERVER — not one per configured user."""
    global _CLIENTS_CACHE, _CLIENTS_CACHED_AT
    now = time.monotonic()
    with _CLIENTS_LOCK:
        if _CLIENTS_CACHE is not None and (now - _CLIENTS_CACHED_AT) < _CLIENTS_TTL_SECONDS:
            return list(_CLIENTS_CACHE)

    clients: list[Any] = []
    try:
        from api_clients.navidrome import NavidromeClient
        from helpers.config_helpers import get_navidrome_users_normalized

        seen_servers: dict[str, str] = {}
        for user in get_navidrome_users_normalized():
            base_url = (user.get("base_url") or "").strip()
            username = (user.get("user") or "").strip()
            password = (user.get("pass") or "").strip()
            if not (base_url and username and password):
                continue

            key = _navidrome_server_key(base_url)
            if key and key in seen_servers:
                logger.info(
                    "Navidrome user skipped — same server as an earlier entry",
                    user=username,
                    base_url=base_url,
                    using_user=seen_servers[key],
                    reason="playlists are server-scoped and public",
                )
                continue
            if key:
                seen_servers[key] = username

            clients.append(NavidromeClient(base_url, username, password))
    except Exception as exc:
        logger.warning("Navidrome client resolution failed", error=str(exc))

    with _CLIENTS_LOCK:
        _CLIENTS_CACHE = list(clients)
        _CLIENTS_CACHED_AT = now
    return clients


def _playlist_signature(song_ids: list[str]) -> str:
    joined = "\n".join(str(s) for s in song_ids)
    return hashlib.sha1(joined.encode("utf-8", "replace")).hexdigest()


# ── The durable "already pushed" store ───────────────────────────────────────
#
# ⭐⭐ WHY THIS IS ON DISK AND NOT ONLY IN MEMORY.
#
# ``_PLAYLIST_SIGNATURES`` is a per-process dict with a one-hour TTL, so it
# remembered a push only for as long as that PROCESS happened to live. The
# consequences were both real and visible:
#
#   * every container restart / redeploy emptied it, so the next scan re-pushed
#     EVERY generated playlist — the reported "only playlists that changed
#     should sync after an album scan" (measured in the log as
#     ``69 playlist(s) synced`` with nothing changed);
#   * a scan that ran longer than the TTL re-pushed everything it touched after
#     the hour rolled over;
#   * the four hypercorn workers and the queue worker each kept their OWN dict,
#     so which process ran the rebuild decided whether anything was skipped.
#
# A playlist's content does not become stale because time passed or a process
# restarted. The record therefore lives beside the other runtime state files and
# is only dropped when the content ACTUALLY changes, when the playlist is
# deleted, or when the config is saved.

#: Bound on the on-disk map, so the file cannot grow without limit. Playlist
#: names are few (one per genre/curated playlist), so this is generous.
_PLAYLIST_SIG_STORE_MAX = 2000

#: How long a remembered push stays authoritative.
#:
#: ⚠️ NOT the same job as the in-memory TTL. That one bounds MEMORY; this one
#: bounds how long a playlist edited BY HAND in Navidrome's own UI can stay
#: edited before the next rebuild overwrites it. Seven days keeps the "only
#: changed playlists sync" promise while still self-healing a manual edit
#: eventually — and a playlist DELETED on the server comes back immediately via
#: the confirmed-absent path, not via this timer.
_PLAYLIST_PUSH_MAX_AGE_SECONDS = 7 * 24 * 3600.0


def _playlist_signature_store_path() -> str:
    """``<state>/playlist_pushes.json`` — beside the other runtime state."""
    try:
        from helpers.config_helpers import get_state_directory

        return os.path.join(get_state_directory(), "playlist_pushes.json")
    except Exception:
        return os.path.join(os.environ.get("SCAN_STATE_DIR", "/state"), "playlist_pushes.json")


@contextlib.contextmanager
def _signature_store_lock(path: str):
    """Exclusive cross-process lock around a read-modify-write of the store.

    ``flock`` (kernel-released on crash) rather than a lock file, so a killed
    worker can never leave the store permanently locked. If the filesystem
    cannot lock, this degrades to in-process coordination: skipping a redundant
    playlist push is an optimisation, and must never fail a scan.
    """
    handle = None
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        handle = open(f"{path}.lock", "a+b")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:  # pragma: no cover - Windows
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
    except Exception as exc:
        logger.debug("Playlist signature store lock unavailable", path=path, error=str(exc))
        with contextlib.suppress(Exception):
            if handle is not None:
                handle.close()
        handle = None

    try:
        yield
    finally:
        if handle is not None:
            with contextlib.suppress(Exception):
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            with contextlib.suppress(Exception):
                handle.close()


_PLAYLIST_MUTATION_LOCK = threading.Lock()


def _playlist_mutation_lock_path() -> str:
    try:
        from helpers.config_helpers import get_state_directory

        return os.path.join(get_state_directory(), "playlist_mutation.lock")
    except Exception:
        return os.path.join(os.environ.get("SCAN_STATE_DIR", "/state"), "playlist_mutation.lock")


@contextlib.contextmanager
def _playlist_mutation_lock():
    """Serialise playlist writers across threads AND worker processes.

    Incremental genre refreshes and the scheduled/manual global rebuild mutate
    the same managed playlists. An in-process lock alone cannot protect two
    hypercorn workers, so this also takes an exclusive advisory file lock. If
    the filesystem cannot lock, the process lock still prevents the common
    single-worker race and the operation proceeds rather than failing a scan.
    """
    with _PLAYLIST_MUTATION_LOCK:
        handle = None
        path = _playlist_mutation_lock_path()
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            handle = open(path, "a+b")
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover - Windows
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        except Exception as exc:
            logger.debug("Playlist mutation lock unavailable", path=path, error=str(exc))
            with contextlib.suppress(Exception):
                if handle is not None:
                    handle.close()
            handle = None

        try:
            yield
        finally:
            if handle is not None:
                with contextlib.suppress(Exception):
                    if fcntl is not None:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    elif msvcrt is not None:  # pragma: no cover - Windows
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                with contextlib.suppress(Exception):
                    handle.close()


def _coerce_store_entry(value: Any) -> tuple[str, float] | None:
    """``{"sig": str, "at": epoch}`` → ``(sig, at)``; a bare string → ``(sig, 0)``.

    The bare-string form is accepted so a store written by an older build still
    loads (as already-stale, i.e. re-pushed once and then rewritten in the new
    shape) instead of being discarded wholesale.
    """
    if isinstance(value, dict):
        sig = str(value.get("sig") or "").strip()
        if not sig:
            return None
        try:
            at = float(value.get("at") or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        return sig, at
    if isinstance(value, str) and value.strip():
        return value.strip(), 0.0
    return None


def _read_signature_store() -> dict[str, tuple[str, float]]:
    """The persisted ``{playlist name (casefolded): (signature, pushed_at)}`` map.

    Tolerant by design: a missing, empty or corrupt file reads as ``{}``, which
    can only cause a redundant push — never a skipped one.
    """
    path = _playlist_signature_store_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        if isinstance(loaded, dict):
            out: dict[str, tuple[str, float]] = {}
            for key, value in loaded.items():
                name = str(key or "").strip().casefold()
                entry = _coerce_store_entry(value)
                if name and entry:
                    out[name] = entry
            return out
    except FileNotFoundError:
        return {}
    except Exception as exc:
        logger.debug("Playlist signature store unreadable", path=path, error=str(exc))
    return {}


def _update_signature_store(updates: dict[str, str | None]) -> None:
    """Merge *updates* into the store; ``None`` means "forget this playlist".

    A read-modify-write under an exclusive lock: several processes record pushes
    (the web workers and the queue worker all run rebuilds), and a blind
    overwrite would drop another process's entries — which would then re-push.
    """
    if not updates:
        return
    path = _playlist_signature_store_path()
    now = time.time()
    with _signature_store_lock(path):
        store = _read_signature_store()
        for name, signature in updates.items():
            key = str(name or "").strip().casefold()
            if not key:
                continue
            if signature is None:
                store.pop(key, None)
            else:
                store[key] = (str(signature), now)

        # Bound the map by dropping the OLDEST pushes, which is the information
        # a rebuild can most afford to re-derive.
        if len(store) > _PLAYLIST_SIG_STORE_MAX:
            for key, _entry in sorted(store.items(), key=lambda kv: kv[1][1])[
                : len(store) - _PLAYLIST_SIG_STORE_MAX
            ]:
                store.pop(key, None)

        payload = {
            key: {"sig": sig, "at": at} for key, (sig, at) in store.items()
        }
        try:
            tmp_path = f"{path}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
            os.replace(tmp_path, path)
        except Exception as exc:
            logger.debug("Playlist signature store write failed", path=path, error=str(exc))


def _playlist_already_pushed(playlist_name: str, signature: str) -> bool:
    """True when this exact playlist content has already been pushed.

    Checks the in-memory cache first (cheap, and it covers one pass over many
    playlists), then the durable store. The in-memory TTL is a MEMORY bound
    only — it never invalidates the durable record, because a playlist does not
    become stale by ageing.
    """
    key = str(playlist_name or "").strip().casefold()
    if not key:
        return False

    with _PLAYLIST_SIG_LOCK:
        existing = _PLAYLIST_SIGNATURES.get(key)
        if existing:
            sig, pushed_at = existing
            if (time.monotonic() - pushed_at) < _PLAYLIST_SIG_TTL_SECONDS:
                if sig == signature:
                    _PLAYLIST_SIGNATURES.move_to_end(key)
                    return True
            else:
                # Drop the stale MEMORY entry only; the durable record stands.
                _PLAYLIST_SIGNATURES.pop(key, None)

    entry = _read_signature_store().get(key)
    if not entry:
        return False
    stored_sig, stored_at = entry
    if stored_sig != str(signature):
        return False
    if (time.time() - stored_at) >= _PLAYLIST_PUSH_MAX_AGE_SECONDS:
        # Old enough that a hand edit in Navidrome may have been overwritten in
        # the meantime; let the caller re-push and re-stamp it.
        return False

    with _PLAYLIST_SIG_LOCK:
        _PLAYLIST_SIGNATURES[key] = (str(signature), time.monotonic())
        _PLAYLIST_SIGNATURES.move_to_end(key)
        while len(_PLAYLIST_SIGNATURES) > _PLAYLIST_SIG_MAX:
            _PLAYLIST_SIGNATURES.popitem(last=False)
    return True


def _record_playlist_push(playlist_name: str, signature: str) -> None:
    key = str(playlist_name or "").strip().casefold()
    with _PLAYLIST_SIG_LOCK:
        _PLAYLIST_SIGNATURES[key] = (signature, time.monotonic())
        _PLAYLIST_SIGNATURES.move_to_end(key)
        while len(_PLAYLIST_SIGNATURES) > _PLAYLIST_SIG_MAX:
            _PLAYLIST_SIGNATURES.popitem(last=False)
    _update_signature_store({key: signature})


def _forget_playlist_push(playlist_name: str) -> None:
    key = str(playlist_name or "").strip().casefold()
    with _PLAYLIST_SIG_LOCK:
        _PLAYLIST_SIGNATURES.pop(key, None)
    _update_signature_store({key: None})


def reset_playlist_push_cache() -> None:
    """Forget EVERY remembered push, in memory and on disk.

    Called when the config is saved: a change to the naming template, the track
    limits or the ordering makes the previous signatures meaningless, and the
    next scan must re-push everything so the new settings take effect.
    """
    with _PLAYLIST_SIG_LOCK:
        _PLAYLIST_SIGNATURES.clear()
    with contextlib.suppress(Exception):
        os.remove(_playlist_signature_store_path())
    global _CLIENTS_CACHE
    with _CLIENTS_LOCK:
        _CLIENTS_CACHE = None


def _delete_playlist_from_navidrome(playlist_name: str) -> bool:
    if not playlist_name:
        return False
    deleted = False
    try:
        for client in _navidrome_clients():
            playlist = client.find_playlist_by_name(playlist_name)
            if playlist and playlist.get("id") and client.delete_playlist(str(playlist["id"])):
                deleted = True
                logger.info("Deleted Navidrome playlist", name=playlist_name)
    except Exception as exc:
        logger.warning("Navidrome playlist delete failed", name=playlist_name, error=str(exc))

    if deleted:
        _forget_playlist_push(playlist_name)
    return deleted


def _managed_type_map_for_cleanup() -> tuple[dict[str, str], bool]:
    """``name(casefolded) -> managed_type`` plus whether the index is usable.

    The second value is "can ownership be proven at all?". When the index is
    unavailable the caller deletes NOTHING — a name alone is never enough.
    """
    try:
        from db.repositories.playlists import (
            managed_playlist_types,
            playlist_index_available,
        )

        if not playlist_index_available():
            return {}, False
        return managed_playlist_types() or {}, True
    except Exception as exc:
        logger.debug("Managed playlist type lookup failed", error=str(exc))
        return {}, False


def _sweep_orphaned_genre_playlists_from_navidrome(keep_playlist_names: set[str]) -> int:
    """Delete only playlists POSITIVELY identified as genre playlists.

    ⚠️ THIS IS THE DECADE-DELETION FIX.

    The old test was "name matches the genre template", and ``1980s - Top
    Tracks`` matches ``{genre} - Top Tracks`` with ``genre="1980s"``. The sweep
    therefore deleted every decade playlist the curated builder had just
    created. Ownership is now read from the playlist index (written by
    ``sync_playlist_index`` from ``playlist_taxonomy``). A playlist the index
    cannot positively identify as a GENRE playlist is never deleted, and an
    unavailable index means nothing is deleted at all.
    """
    swept = 0
    try:
        if not _genre_playlists_delete_enabled():
            return 0
        sentinel = "__GENRE_SENTINEL__"
        rendered = _genre_playlist_name(sentinel)
        if sentinel not in rendered:
            return 0
        prefix, suffix = rendered.split(sentinel, 1)
        prefix_cf = prefix.casefold()
        suffix_cf = suffix.casefold()
        if not prefix_cf and not suffix_cf:
            return 0

        index_types, index_available = _managed_type_map_for_cleanup()
        if not index_available:
            logger.info(
                "Genre playlist sweep skipped — ownership index unavailable; "
                "refusing to delete on a name alone"
            )
            return 0

        keep_keys = {str(name).strip().casefold() for name in keep_playlist_names if str(name).strip()}
        for client in _navidrome_clients():
            for playlist in client.fetch_all_playlists() or []:
                name = str(playlist.get("name") or "").strip()
                name_cf = name.casefold()
                if prefix_cf and not name_cf.startswith(prefix_cf):
                    continue
                if suffix_cf and not name_cf.endswith(suffix_cf):
                    continue
                if len(name_cf) <= len(prefix_cf) + len(suffix_cf):
                    continue
                if name_cf in keep_keys:
                    continue

                managed_type = index_types.get(name_cf)
                if managed_type != GENRE_PLAYLIST_TYPE:
                    logger.debug(
                        "Genre sweep skipped a non-genre playlist",
                        name=name,
                        managed_type=managed_type or "unknown",
                    )
                    continue

                playlist_id = str(playlist.get("id") or "").strip()
                if playlist_id and client.delete_playlist(playlist_id):
                    _forget_playlist_push(name)
                    swept += 1
                    logger.info("Swept orphaned Navidrome genre playlist", name=name)
        if swept:
            log_unified(f"🧹 Playlist: swept {swept} orphaned genre playlist(s) from Navidrome")
    except Exception as exc:
        logger.warning("Genre playlist Navidrome sweep failed", error=str(exc))
    return swept


def _log_dropped_playlist_tracks(
    playlist_name: str,
    dropped_ids: list[str],
    rows: list[dict[str, Any]] | None,
) -> None:
    """Name the tracks Navidrome refused to store."""
    by_id = {str(r.get("id") or ""): r for r in (rows or [])}
    named: list[str] = []
    for track_id in dropped_ids[:8]:
        row = by_id.get(track_id)
        if row:
            who = str(row.get("artist") or row.get("album_artist") or "").strip()
            title = str(row.get("title") or "").strip()
            label = f"{who} - {title}" if who and title else (title or who)
            if not label:
                # Rows can carry neither (an unresolved import). Name the file,
                # then the id — never an empty string in the warning.
                label = str(row.get("file_path") or "").strip() or f"<track id {track_id}>"
            named.append(label)
        else:
            named.append(f"<unknown id {track_id}>")
    logger.warning(
        "[PLAYLISTS] Navidrome did not store these track(s) in the playlist",
        playlist=playlist_name,
        dropped=len(dropped_ids),
        tracks=named,
        hint="stale ids are refreshed by a Navidrome import; ids for files "
             "Navidrome has not indexed yet need a Navidrome scan first "
             "(run a scan from Navidrome's admin UI, or shorten its "
             "ScanSchedule setting — e.g. @every 1m — so newly downloaded "
             "files are indexed before the next playlist sync)",
    )


def _verify_playlist_membership(
    playlist_name: str,
    song_ids: list[str],
    synced: dict[str, Any],
    clients: list[Any],
    *,
    playlist_id: str | None = None,
    stored_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Central readback/compare/reverse-membership step (Phase 4B)."""
    try:
        from services.playlists import playlist_publish_service as publish_service
    except Exception:
        return synced
    if stored_ids is None:
        stored_ids = publish_service.read_stored_membership(
            clients, playlist_name,
            playlist_id=playlist_id or synced.get("playlist_id"),
        )
    verification = publish_service.verify_membership(
        song_ids,
        stored_ids,
        unresolved_ids=synced.get("unresolved_ids") or [],
        publish_failed=not clients,
    )
    synced["stored_song_ids"] = verification.get("stored_ids")
    synced["verification"] = verification
    synced["publish_status"] = verification.get("status")
    if verification.get("status") == "PARTIAL":
        synced["partial"] = max(int(synced.get("partial") or 0), 1)
        synced["needs_navidrome_import"] = True
    elif verification.get("status") == "FAILED":
        synced["failed"] = max(int(synced.get("failed") or 0), 1)
    elif verification.get("status") == "UNVERIFIED":
        # ⚠️ NOT A FAILURE — the write was not CHECKED. A Navidrome read timeout
        # returns no ids, which is not evidence that the playlist is empty. It
        # is counted separately so the summary says "could not verify" instead
        # of "failed", and so the push signature is not recorded on a guess.
        synced["unverified"] = max(int(synced.get("unverified") or 0), 1)
    try:
        with _playlist_publish_lock() as _record_acquired:
            if not _record_acquired:
                logger.debug(
                    "Playlist reverse-membership write skipped — catalogue lock busy",
                    name=playlist_name,
                )
            else:
                publish_service.record_verified_membership(
                    playlist_name,
                    str(synced.get("playlist_id") or playlist_id or ""),
                    verification,
                )
                publish_service.log_verification(
                    playlist_name, verification, input_hash=str(synced.get("input_hash") or ""),
                )
    except Exception as exc:
        logger.debug("Playlist verification bookkeeping failed", name=playlist_name, error=str(exc))
    return synced


def _playlist_publish_lock():
    """The catalogue mutation lock, scoped to the DB bookkeeping it protects.

    ⚠️ THIS USED TO BE A ``@locked("playlist_publish")`` DECORATOR ON THE WHOLE
    PUBLISH. That held the global catalogue lock across every Navidrome HTTP
    round-trip (sync, membership readback, ID reconciliation), so one slow
    Navidrome answer blocked the Navidrome import and every other mutation for
    30-40 s (``Catalogue mutation lock held for a long time reason='playlist_publish'
    held_seconds=33.7``). The lock exists to serialise catalogue DB writes, not
    network I/O: the publish defers while an import is running
    (``sync_playlist_by_name``) and verification reconciles any ID that changed
    underneath it. It is acquired as an entry gate and again only around the
    reverse-membership write.

    Looked up through the module at call time so a test that patches
    ``catalogue_mutation_lock.catalogue_mutation_lock`` still intercepts it.
    """
    import services.catalogue_mutation_lock as _catalogue_lock

    return _catalogue_lock.catalogue_mutation_lock(
        "playlist_publish", timeout=120.0
    )


def _sync_playlist_to_navidrome_locked(
    playlist_name: str,
    song_ids: list[str],
    rows: list[dict[str, Any]] | None = None,
    existing_playlist_id: str | None = None,
    *,
    server_confirmed_exists: bool | None = None,
    create_if_missing: bool = True,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    name_key: Any = None,
) -> dict[str, Any]:
    """Push one playlist, skipping it when its content is already there.

    ``server_confirmed_exists`` is the caller's answer to "did the server list
    this playlist a moment ago?":
      * ``False`` — the server does NOT have it, so a remembered push is void
        (the playlist was deleted there) and it MUST be re-created now;
      * ``True``  — present, so the content signature decides;
      * ``None``  — not checked; the signature decides, bounded by age.

    Returns ``None`` when the catalogue mutation lock refuses the publish; the
    caller (``_sync_playlist_to_navidrome``) records that as FAILED.
    """
    # Entry gate only — the lock is RELEASED before any Navidrome I/O below
    # (see ``_playlist_publish_lock``); it is re-acquired around the DB writes.
    with _playlist_publish_lock() as _gate_acquired:
        if not _gate_acquired:
            return None

    synced: dict[str, Any] = {
        "updated": 0,
        "created": 0,
        "unchanged": 0,
        "deduped": 0,
        "failed": 0,
        "partial": 0,
        "clients": 0,
        "skipped": 0,
        "needs_navidrome_import": False,
        "unresolved_ids": [],
        "playlist_id": str(existing_playlist_id or ""),
        "input_hash": "",
        "stored_song_ids": None,
        "verification": None,
        "publish_status": "FAILED",
    }

    song_ids = list(song_ids or [])
    signature = _playlist_signature(song_ids)
    try:
        from services.playlists.playlist_publish_service import build_input_hash

        synced["input_hash"] = build_input_hash(
            playlist_name, song_ids, rows,
        )
    except Exception:
        pass

    if server_confirmed_exists is False:
        # ⭐ The playlist is GONE from the server. A remembered push would
        # otherwise keep it gone until the age bound elapsed, so drop the record
        # and let this call re-create it.
        _forget_playlist_push(playlist_name)
    elif _playlist_already_pushed(playlist_name, signature):
        synced["skipped"] = 1
        # SPEC Phase 4B: an unchanged desired hash does NOT prove the server
        # still holds it. Re-read and reconcile.
        _verify_playlist_membership(
            playlist_name, song_ids, synced, _navidrome_clients(),
        )
        try:
            from helpers import scan_log as _scan_log

            _scan_log.playlist_outcome(
                playlist_name, synced, track_count=len(song_ids)
            )
        except Exception:
            pass
        return synced

    try:
        from services.playlists.playlist_navidrome_service import sync_playlist_by_name
    except Exception as exc:
        logger.warning("Playlist sync service import failed", name=playlist_name, error=str(exc))
        synced["failed"] = 1
        try:
            from helpers import scan_log as _scan_log

            _scan_log.playlist_outcome(
                playlist_name, synced, track_count=len(song_ids)
            )
        except Exception:
            pass
        return synced

    clients = _navidrome_clients()
    if not clients:
        logger.debug("No Navidrome clients configured; playlist sync skipped", name=playlist_name)
        synced["skipped"] = 1
        try:
            from helpers import scan_log as _scan_log

            _scan_log.playlist_outcome(
                playlist_name, synced, track_count=len(song_ids)
            )
        except Exception:
            pass
        return synced

    for client in clients:
        synced["clients"] += 1
        try:
            result = (
                sync_playlist_by_name(
                    client,
                    playlist_name,
                    list(song_ids),
                    existing_playlist_id=existing_playlist_id,
                    create_if_missing=create_if_missing,
                    # A batch pass fetches the listing ONCE; without this every
                    # playlist re-fetched every playlist from every server.
                    all_playlists=(playlist_listing or {}).get(id(client)),
                    name_key=name_key,
                )
                or {}
            )
            if result.get("playlist_id") and not synced.get("playlist_id"):
                synced["playlist_id"] = str(result.get("playlist_id"))
            if result.get("updated"):
                synced["updated"] += 1
            if result.get("created"):
                synced["created"] += 1
            if result.get("unchanged"):
                synced["unchanged"] += 1
            synced["deduped"] += int(result.get("deduped") or 0)

            _dropped = [str(i) for i in (result.get("dropped_ids") or [])]
            if _dropped and result.get("new_rejections", True):
                _log_dropped_playlist_tracks(playlist_name, _dropped, rows)

            result_unresolved = [
                str(i) for i in (result.get("unresolved_ids") or [])
            ]
            if result_unresolved:
                synced["needs_navidrome_import"] = True
                for _id in result_unresolved:
                    if _id not in synced["unresolved_ids"]:
                        synced["unresolved_ids"].append(_id)

            if result.get("partial") or result.get("needs_navidrome_import"):
                synced["partial"] += 1
                synced["needs_navidrome_import"] = True
            if result.get("stored_song_ids") is not None:
                synced["stored_song_ids"] = [
                    str(v) for v in result.get("stored_song_ids") or []
                ]
            elif result.get("dropped_ids"):
                # A legacy/synthetic sync result may report drops without the
                # full stored list. Reconstruct it from the requested order.
                _dropped = {str(v) for v in result.get("dropped_ids") or []}
                _unresolved = {
                    str(v) for v in synced.get("unresolved_ids") or []
                }
                synced["stored_song_ids"] = [
                    str(track_id) for track_id in song_ids
                    if str(track_id) not in _dropped
                    and str(track_id) not in _unresolved
                ]

            if (
                result.get("success")
                and not result.get("created")
                and not result.get("updated")
                and not result.get("unchanged")
            ):
                synced["unchanged"] += 1
            elif not result.get("success") and not result.get("partial"):
                synced["failed"] += 1
        except Exception as exc:
            logger.warning("Navidrome playlist push failed", name=playlist_name, error=str(exc))
            synced["failed"] += 1

    # SPEC Phase 4B: verify ACTUAL storage after every publish, then rebuild
    # reverse membership from the verified order only.
    _verify_playlist_membership(
        playlist_name, song_ids, synced, clients,
        stored_ids=synced.get("stored_song_ids"),
    )

    # SPEC §7: one bounded identity reconciliation + one republish when stale or
    # re-encoded IDs are found. Never loops.
    _verification = synced.get("verification") or {}
    _missing = list(_verification.get("missing_ids") or [])
    if _verification.get("status") == "PARTIAL" and _missing and rows:
        try:
            from services.playlists.playlist_publish_service import (
                read_stored_membership,
                resolve_replacement_ids,
                verify_membership,
            )

            _replacements = resolve_replacement_ids(clients, rows, _missing)
            if _replacements:
                _new_ids = [
                    _replacements.get(str(track_id), str(track_id))
                    for track_id in song_ids
                ]
                for _client in clients:
                    try:
                        sync_playlist_by_name(
                            _client,
                            playlist_name,
                            _new_ids,
                            existing_playlist_id=synced.get("playlist_id") or None,
                            create_if_missing=create_if_missing,
                            force=True,
                        )
                    except Exception:
                        continue
                _stored = read_stored_membership(
                    clients, playlist_name,
                    playlist_id=synced.get("playlist_id") or None,
                )
                _reverified = verify_membership(
                    _new_ids, _stored,
                    unresolved_ids=synced.get("unresolved_ids") or [],
                )
                _reverified["reconciled_ids"] = _replacements
                synced["verification"] = _reverified
                synced["stored_song_ids"] = _reverified.get("stored_ids")
                synced["publish_status"] = _reverified.get("status")
                if _reverified.get("status") == "SUCCESS":
                    synced["partial"] = 0
                    synced["needs_navidrome_import"] = False
                    synced["failed"] = 0
                from services.playlists.playlist_publish_service import (
                    record_verified_membership,
                )

                with _playlist_publish_lock() as _reconcile_record_acquired:
                    if _reconcile_record_acquired:
                        record_verified_membership(
                            playlist_name,
                            str(synced.get("playlist_id") or ""),
                            _reverified,
                        )
        except Exception as exc:
            logger.debug(
                "Playlist ID reconciliation skipped", name=playlist_name,
                error=str(exc),
            )

    # A partial reconciliation must NOT record the push signature: the same
    # requested list still contains a known-unresolved ID, and recording it as
    # "done" would suppress the retry after the next import fixes the mapping.
    if (
        _playlist_sync_succeeded(synced)
        and not synced.get("partial")
        and not synced.get("needs_navidrome_import")
        and not synced["failed"]
    ):
        _record_playlist_push(playlist_name, signature)

    try:
        from helpers import scan_log as _scan_log

        _scan_log.playlist_outcome(
            playlist_name, synced, track_count=len(song_ids)
        )
    except Exception as exc:
        logger.debug("Playlist outcome log failed", name=playlist_name, error=str(exc))

    return synced


def _sync_playlist_to_navidrome(
    playlist_name: str,
    song_ids: list[str],
    rows: list[dict[str, Any]] | None = None,
    existing_playlist_id: str | None = None,
    *,
    server_confirmed_exists: bool | None = None,
    create_if_missing: bool = True,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    name_key: Any = None,
) -> dict[str, Any]:
    """Lock-guarded playlist push that reports a lock refusal as a FAILED sync.

    The entry gate returns ``None`` when the catalogue mutation lock is busy,
    which skipped the whole body — including ``playlist_outcome`` — so scan
    summaries reported ``0 failed`` while every genre sync had in fact been
    refused. Turn that refusal into a normal failure result and record it.
    """
    synced = _sync_playlist_to_navidrome_locked(
        playlist_name,
        song_ids,
        rows=rows,
        existing_playlist_id=existing_playlist_id,
        server_confirmed_exists=server_confirmed_exists,
        create_if_missing=create_if_missing,
        playlist_listing=playlist_listing,
        name_key=name_key,
    )
    if synced is not None:
        return synced

    synced = {
        "updated": 0,
        "created": 0,
        "unchanged": 0,
        "deduped": 0,
        "failed": 1,
        "partial": 0,
        "clients": 0,
        "skipped": 0,
        "needs_navidrome_import": False,
        "unresolved_ids": [],
        "playlist_id": str(existing_playlist_id or ""),
        "input_hash": "",
        "stored_song_ids": None,
        "verification": None,
        "publish_status": "FAILED",
        "failure_reason": "catalogue_mutation_lock_unavailable",
    }
    try:
        from helpers import scan_log as _scan_log

        _scan_log.playlist_outcome(
            playlist_name, synced, track_count=len(list(song_ids or []))
        )
    except Exception as exc:
        logger.debug("Playlist failure outcome log failed", name=playlist_name, error=str(exc))
    return synced


def _pool_genre_key(genre: Any) -> str:
    """The POOL KEY for a genre — one key per genre, whatever its spelling.

    ⭐⭐ "SYNTH-POP" AND "SYNTHPOP" WERE TWO PLAYLISTS.

    The key used to be built from the raw display text:

        re.sub(r"[^\\w\\s-]", "", genre.lower()).strip()

    which turns ``Synth-pop`` into ``synth-pop`` and ``Synthpop`` into
    ``synthpop``. Two keys meant two pools and two playlists (81 and 159
    tracks), while the vocabulary maps both spellings to ONE canonical genre
    (``synthpop``, alias ``synth-pop``) — so the app disagreed with itself.

    Canonicalising against the vocabulary first is what makes the playlist
    follow the classification the rest of the pipeline already uses. A value the
    vocabulary does not recognise keeps the old behaviour, so an unknown genre
    still gets its own playlist rather than being merged into something else.
    """
    text = str(genre or "").strip()
    if not text:
        return ""
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        canonical = str(get_vocabulary().classify(text).canonical or "").strip()
        if canonical:
            text = canonical.replace("_", " ")
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Genre canonicalisation unavailable", genre=text, error=str(exc))
    return re.sub(r"[^\w\s-]", "", text.lower()).strip()


def _track_is_playlist_eligible(row: dict[str, Any]) -> bool:
    """May this track appear in a generated genre playlist?

    ⭐⭐ TWO FLAGS AND A TITLE BACKUP, APPLIED BEFORE ANY RANKING.

    Reported in Alternative Rock / Nu Metal / Alternative Metal:

        Katatonia – Forsaker              is_live=1, exclude_from_stats=True
        Placebo – Song to Say Goodbye     is_live=1      (a live take)
        Linkin Park – Across the Line     exclude_from_stats=True
                                          ("Unreleased Demo 2007")
        Ill Niño – How Can I Live         exclude_from_stats=True

    Nothing between the query and the writer ever read these, so a live take and
    a track the user excluded from statistics both competed for a slot — and won
    it on score.

    The TITLE check is a BACKUP, not a replacement: the flags are set by the
    scan's classification pass and are the authoritative signal, but a track the
    reader can see is "(Live)" or an "Unreleased Demo" must not be admitted
    merely because the flag was never written for it.

    ⚠️ Deliberately does NOT test ``is_compilation``: a compilation copy is
    resolved by the duplicate grouping (which prefers the studio row), and
    excluding every compilation would drop whole legitimate albums.

    ⭐ NON-CANONICAL VERSIONS ARE EXCLUDED FROM TOP TRACKS ENTIRELY.

    The report asked for demos, remixes, reboots, instrumentals and
    "reinterpreted" versions to be lowered in score OR kept out of Top Tracks.
    For a TOP TRACKS chart the exclusion is the honest answer: a demo of a song
    is not a separate entry in an artist's best-of, and admitting it means the
    canonical recording has to compete with its own draft for a slot.

    ``version_penalty`` still exists for the builder that ranks rather than
    selects (the Essential collection), so the demotion is available there.
    """
    if str(row.get("id") or "").startswith("dlimport-"):
        # A download-import row carries a temporary ``dlimport-<uuid>`` id until
        # a Navidrome import ADOPTS it to a real song id. Navidrome cannot store
        # a placeholder, so including it in a playlist silently drops it (the
        # reported "New Music stored 94 of 95"). Leave it out until it has a
        # pushable id.
        return False
    if bool(row.get("is_live")):
        return False
    if bool(row.get("exclude_from_stats")):
        return False
    # A row whose final score was never persisted has not been ranked. The
    # audit found a handful of blank-score memberships in Top Tracks; they are
    # stale/unscanned candidates, not ranked tracks. Rows built by older
    # callers/tests without this key stay eligible (no evidence either way).
    if "raw_final_score" in row and row.get("raw_final_score") is None:
        return False
    try:
        from services.catalog.album_classification_service import (
            is_live_or_alternate_track_title,
        )

        if is_live_or_alternate_track_title(str(row.get("title") or "")):
            return False
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Live-title check unavailable", error=str(exc))
    try:
        from services.popularity.popularity_math import version_penalty

        if version_penalty(str(row.get("title") or "")) < 0.999:
            return False
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Version check unavailable", error=str(exc))
    return True


def _resolve_playlist_genres(
    row: dict[str, Any],
    *,
    max_genres: int,
) -> tuple[list[str], bool]:
    """The genres a track is POOLED BY, and whether they are the track's own.

    Returns ``(genres, owned)``.

    ⭐⭐ THE POOL COMES FROM THE TRACK'S FINAL ``genres`` VALUE — the three
    applied musical genres — and only falls back to the provider columns when
    that value is empty.

    This is the fix for the reported *"it was adjusted to remove Alternative
    Metal, Navidrome doesn't show Alternative Metal, but it's still on the
    Alternative Metal Playlist"*. The pool used to be built from the per-source
    columns (``lastfm_tags``, ``musicbrainz_genres``, ``discogs_genres``…),
    which keep whatever the provider originally returned. A genre removed from
    the track — by the selection engine, a manual correction or a re-scan —
    therefore survived in those columns and kept the track in a playlist the
    metadata no longer claimed it belonged to. The displayed ``genres`` value is
    what Navidrome shows; the playlist must agree with it.

    Performance markers (Cover/Live/Acoustic/Remix/Remaster/Instrumental) and
    the holiday family are dropped by ``playlist_pool_genres``, so they never
    consume one of the ``max_genres`` slots — they are EXTRAS on top of the
    three, exactly as written to the metadata.

    ``owned=True`` means the track supplied its own genre evidence;
    ``owned=False`` means the album-level blend had to stand in.

    ⚠️ THERE IS NO SOURCE-TAG FALLBACK ANY MORE.

    It used to fall back to ``_track_own_genre_tokens`` (lastfm_tags,
    musicbrainz_genres, discogs_genres, …) whenever the final value was empty,
    so a track pooled by genres its Final Genres never named. That is exactly
    the reported leak:

        Placebo – Bigmouth Strikes Again   Final Genres: "Cover"
        → musicbrainz_genres still said "Alternative Rock"
        → pooled into Alternative Rock

    Every example in that report — the four Cover/Remix tracks in Alternative
    Rock, the twelve metal-less entries in Metal Covers — is a track whose final
    genres are ONLY a performance marker. ``playlist_pool_genres`` correctly
    drops "Cover", leaving nothing, and the fallback then resurrected the
    provider's stale genre.

    A track with no musical Final Genre belongs in NO genre playlist. That is
    the honest reading of "the playlist must agree with what Navidrome shows",
    and it is what the eligibility rule has been asking for.
    """
    final = playlist_membership_genres(
        row.get("genres"),
        limit=max_genres,
        include_ancestors=_parent_rollups_enabled(),
    )
    if final:
        return final, True
    return [], False


# ---------------------------------------------------------------------------
# Genre-playlist source rows (full-library query, cached briefly)
# ---------------------------------------------------------------------------

_GENRE_ROWS_LOCK = threading.Lock()
_GENRE_ROWS_CACHE: list[dict[str, Any]] | None = None
_GENRE_ROWS_MIN_STARS: int | None = None
_GENRE_ROWS_AT = 0.0
_GENRE_ROWS_TTL_SECONDS = 120.0

_GENRE_ROWS_SQL = """
    SELECT id, title, album, file_path, duration, artist, album_artist,
           COALESCE(stars, star_rating) AS stars,
           COALESCE(popularity, final_score, 0) AS popularity_score,
           COALESCE(final_score, popularity, 0) AS final_score,
           final_score AS raw_final_score,
           COALESCE(is_live, 0) AS is_live,
           COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats,
           COALESCE(is_compilation, 0) AS is_compilation,
           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
           -- ⭐ The recency cap needs a release date. ``release_year`` is the
           -- typed column, ``year`` the raw tag; both are read so a track
           -- carrying only the free-text year is still datable.
           release_year, year,
           genres,
           canonical_song_id, version_class,
           lastfm_tags, musicbrainz_genres, discogs_genres,
           listenbrainz_genres, spotify_genres, essentia_genres,
           manual_genres, navidrome_genres, audiodb_genres, wikidata_genres
    FROM tracks
    WHERE COALESCE(stars, star_rating) >= :min_stars
"""


_GENRE_FILTER_COLUMNS: tuple[str, ...] = (
    "genres",
    "lastfm_tags",
    "musicbrainz_genres",
    "discogs_genres",
    "listenbrainz_genres",
    "spotify_genres",
    "essentia_genres",
    "manual_genres",
    "navidrome_genres",
    "audiodb_genres",
    "wikidata_genres",
)


def _like_escape(value: str) -> str:
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def _genre_row_filter(genres: set[str] | None) -> tuple[str, dict[str, Any]]:
    """SQL clause restricting rows to those carrying any of *genres*.

    The clause deliberately works on the RAW columns with a case-insensitive
    substring test on the ORIGINAL genre strings. Those strings came out of
    these same columns (``_resolve_playlist_genres`` reads the track's final
    ``genres`` value), so an exact raw substring cannot under-include. It
    OVER-includes a little (a track whose genre merely contains the token is
    fetched); the normal pool builder still decides membership exactly as
    before.

    ``LOWER(...) LIKE`` and ``||`` are used instead of PostgreSQL's ``ILIKE``
    so the exact same SQL runs on the SQLite test engine.
    """
    tokens = sorted({str(g).strip().lower() for g in (genres or set()) if str(g).strip()})
    if not tokens:
        return "", {}

    # OR individual column predicates instead of concatenating eleven columns
    # per row; the expression stays PostgreSQL/SQLite portable and lets any
    # column index be considered by the planner.
    clauses: list[str] = []
    params: dict[str, Any] = {}
    for token in tokens:
        column_clauses: list[str] = []
        for column in _GENRE_FILTER_COLUMNS:
            key = f"g{len(params)}"
            column_clauses.append(
                f"LOWER(COALESCE(CAST({column} AS TEXT), '')) LIKE :{key} ESCAPE '\\'"
            )
            params[key] = f"%{_like_escape(token)}%"
        clauses.append("(" + " OR ".join(column_clauses) + ")")
    return " AND (" + " OR ".join(clauses) + ")", params


def _fetch_genre_playlist_rows(
    min_stars: int,
    genres: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Eligible tracks, optionally restricted to the affected genres.

    A full rebuild (``genres is None``) uses the shared TTL cache. An
    incremental refresh passes its affected set and is queried directly: the
    result is small, and caching a per-call genre combination would trade a
    little SQL for a cache that is stale in a different way than the full one.
    """
    if genres is not None:
        clause, params = _genre_row_filter(genres)
        if not clause:
            return []
        params["min_stars"] = min_stars
        try:
            with db_session() as session:
                result = session.execute(text(_GENRE_ROWS_SQL + clause), params)
                return [dict(r._mapping) for r in result.fetchall() or []]
        except Exception as exc:
            logger.warning(
                "Affected genre playlist row fetch failed",
                genres=sorted(genres), error=str(exc),
            )
            return []

    global _GENRE_ROWS_CACHE, _GENRE_ROWS_MIN_STARS, _GENRE_ROWS_AT
    now = time.monotonic()
    with _GENRE_ROWS_LOCK:
        if (
            _GENRE_ROWS_CACHE is not None
            and _GENRE_ROWS_MIN_STARS == min_stars
            and (now - _GENRE_ROWS_AT) < _GENRE_ROWS_TTL_SECONDS
        ):
            return list(_GENRE_ROWS_CACHE)

    rows: list[dict[str, Any]] = []
    try:
        with db_session() as session:
            result = session.execute(text(_GENRE_ROWS_SQL), {"min_stars": min_stars})
            rows = [dict(r._mapping) for r in result.fetchall() or []]
    except Exception as exc:
        logger.warning("Genre playlist row fetch failed", min_stars=min_stars, error=str(exc))
        return []

    with _GENRE_ROWS_LOCK:
        _GENRE_ROWS_CACHE = rows
        _GENRE_ROWS_MIN_STARS = min_stars
        _GENRE_ROWS_AT = now
    return list(rows)


def invalidate_genre_playlist_rows() -> None:
    global _GENRE_ROWS_CACHE, _GENRE_ROWS_MIN_STARS
    with _GENRE_ROWS_LOCK:
        _GENRE_ROWS_CACHE = None
        _GENRE_ROWS_MIN_STARS = None


_GENRE_ALBUM_ROWS_SQL = """
    SELECT id, title, file_path, duration, artist, album_artist,
           COALESCE(stars, star_rating) AS stars,
           COALESCE(popularity, final_score, 0) AS popularity_score,
           COALESCE(final_score, popularity, 0) AS final_score,
           COALESCE(is_live, 0) AS is_live,
           COALESCE(is_compilation, 0) AS is_compilation,
           genres,
           lastfm_tags, musicbrainz_genres, discogs_genres,
           listenbrainz_genres, spotify_genres, essentia_genres,
           manual_genres, navidrome_genres, audiodb_genres,
           wikidata_genres
    FROM tracks
    WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist
      AND album = :album
      AND COALESCE(stars, star_rating) >= :min_stars
"""


def _genre_playlist_rows_for_album(
    artist: str, album: str, min_stars: int,
) -> list[dict[str, Any]]:
    """The tracks of ONE album that can pool into a genre playlist."""
    with db_session() as session:
        result = session.execute(
            text(_GENRE_ALBUM_ROWS_SQL),
            {"artist": artist, "album": album, "min_stars": min_stars},
        )
        return [dict(r._mapping) for r in result.fetchall() or []]


def _playlist_genres_from_rows(
    rows: list[dict[str, Any]] | None,
    *,
    max_genres: int,
) -> set[str]:
    """The playlist-pool genres carried by a set of track rows."""
    affected: set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        genres, _owned = _resolve_playlist_genres(row, max_genres=max_genres)
        affected.update(str(g) for g in genres if str(g).strip())
    return affected


def _playlist_pool_genre_limit(cfg: dict[str, Any] | None = None) -> int:
    """How many of a track's FINAL genres may POOL into a playlist.

    ⚠️ THIS IS NOT AN INDEPENDENT NUMBER. It is how much of ``tracks.genres``
    the pool builder is allowed to read, so it must cover what the track
    actually writes — otherwise a genre the track carries (and Navidrome shows)
    silently never pools, and the playlists stop matching the Final Genres.

    Resolution order:
      1. an explicit ``playlists.genre_playlists_max_genres`` (a deliberate
         choice to pool by fewer genres than the track carries), else
      2. the track limit itself, so the two cannot drift.

    The ``1`` floor keeps the old falsy-value trap away: a configured 0 was
    meant to be "no limit" but ``int(0 or 3)`` silently became 3.
    """
    if cfg is None:
        try:
            from helpers.config_helpers import get_config

            cfg = (get_config() or {}).get("playlists") or {}
        except Exception:
            cfg = {}
    configured = (cfg or {}).get("genre_playlists_max_genres")
    if configured is None:
        try:
            from helpers.config_helpers import get_genre_track_limit

            return max(1, int(get_genre_track_limit()))
        except Exception:
            return 3
    try:
        return max(1, int(configured))
    except (TypeError, ValueError):
        return 3


def _genre_refresh_config() -> tuple[int, int]:
    try:
        from helpers.config_helpers import get_config
        _cfg = (get_config() or {}).get("playlists") or {}
    except Exception:
        _cfg = {}
    min_stars = max(1, int(_cfg.get("genre_playlists_min_stars", 4) or 4))
    return min_stars, _playlist_pool_genre_limit(_cfg)


def _classify_main(genre_key: str, display: str) -> str:
    """The MAIN (root) genre display for one leaf genre, or "" when unresolved.

    Used by the Christmas branch so a seasonal playlist is filed by base genre —
    "Christmas Metal - Top Tracks" — rather than by leaf, the same rule
    ``_create_genre_covers_playlists`` uses.
    """
    key = str(genre_key or "").strip().casefold()
    if not key:
        return ""
    # ⚠️ THE MEMO IS SCOPED TO THE VOCABULARY OBJECT, not the process.
    # ``get_vocabulary`` re-reads when the file changes (a Config-page save takes
    # effect without a restart), returning a NEW object. Holding a reference to
    # it here means identity detects the reload — and keeps the object alive, so
    # its id cannot be reused by a later one, which a bare ``id()`` key would
    # silently confuse.
    global _MAIN_GENRE_CACHE_VOCAB
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
    except Exception:  # pragma: no cover - vocabulary unreadable
        vocab = None
    if vocab is not _MAIN_GENRE_CACHE_VOCAB:
        _MAIN_GENRE_CACHE.clear()
        _MAIN_GENRE_CACHE_VOCAB = vocab
    cached = _MAIN_GENRE_CACHE.get(key)
    if cached is not None:
        return cached
    resolved = ""
    try:
        from services.playlists.main_genres import classify_main_genre

        main = classify_main_genre([display or genre_key])
        if main:
            resolved = str(main.get("display") or "").strip()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Main-genre classification failed", genre=display, error=str(exc))
        resolved = ""
    _MAIN_GENRE_CACHE[key] = resolved
    return resolved


#: leaf genre key -> main genre display, memoised for one VOCABULARY object.
_MAIN_GENRE_CACHE: dict[str, str] = {}
#: The vocabulary the memo was built against; see ``_classify_main``.
_MAIN_GENRE_CACHE_VOCAB: Any = None


def _parent_rollups_enabled() -> bool:
    """Whether tracks also pool into their MAIN genre's playlist.

    ``playlists.genre_playlists_parent_rollups`` (default True). Off, the builder
    produces one playlist per LEAF genre exactly as before; on, each track is also
    added to its root genre (Metalcore -> Metal, Grunge -> Rock, Emo -> Punk).

    Deliberately a live config read rather than a module constant, matching the
    other ``genre_playlists_*`` knobs, so toggling it takes effect on the next
    playlist rebuild without a restart.
    """
    try:
        from helpers.config_helpers import get_config

        cfg = (get_config() or {}).get("playlists") or {}
        return bool(cfg.get("genre_playlists_parent_rollups", True))
    except Exception:
        # Fail OPEN: a config read failure must not silently remove rollups.
        return True


def _rollup_exclusions() -> dict[str, tuple[str, ...]]:
    """Parent genre id -> children that must NOT roll up into it.

    A vocabulary parent says "these are the same family"; a ROLLUP says "these
    belong in the same playlist". Post-Punk, Hardcore Punk and Ska are the former
    and not the latter, so the exclusion lives here rather than in the taxonomy.
    """
    try:
        from helpers.config_helpers import get_playlists_config

        return dict(get_playlists_config().get("genre_playlists_rollup_exclusions") or {})
    except Exception:
        from helpers.config_helpers import DEFAULT_ROLLUP_EXCLUSIONS

        return dict(DEFAULT_ROLLUP_EXCLUSIONS)


def refresh_genre_playlists_for_album(
    artist: str,
    album: str,
    *,
    previous_genres: set[str] | None = None,
) -> int:
    """Refresh ONLY the genre playlists one album can have changed.

    ``previous_genres`` is the album's genre set as loaded BEFORE the scan
    touched it. The union is what makes a genre MOVE refresh both playlists::

        old = {"Alternative Rock"}  new = {"Post-Grunge"}
        affected = {"Alternative Rock", "Post-Grunge"}

    The affected set is passed all the way down to the row query, so unrelated
    genres are never pooled. Orphan cleanup is explicitly disabled: an
    incremental refresh cannot know that an unrelated managed playlist is
    obsolete.
    """
    if not _genre_playlists_active():
        return 0
    try:
        min_stars, max_genres = _genre_refresh_config()
        rows = _genre_playlist_rows_for_album(artist, album, min_stars)

        affected: set[str] = {str(g) for g in (previous_genres or set()) if str(g).strip()}
        for row in rows:
            genres, _owned = _resolve_playlist_genres(row, max_genres=max_genres)
            affected.update(str(g) for g in genres if str(g).strip())

        if not affected:
            return 0
        with _playlist_mutation_lock():
            return _create_genre_top_track_playlists(
                only_genres=affected,
                cleanup_orphans=False,
            )
    except Exception as exc:
        logger.debug("Per-album genre playlist refresh failed", artist=artist, album=album, error=str(exc))
        return 0


def refresh_genre_playlists_for_albums(
    artist: str,
    albums: list[str],
    *,
    previous_genres_by_album: dict[str, set[str]] | None = None,
    timings: dict[str, float] | None = None,
) -> int:
    """One incremental genre pass for every album an artist updated.

    Doing this once per artist (rather than once per album) keeps the affected
    restriction, the pool construction and the Navidrome existence lookup to a
    single pass while still refreshing immediately after finalisation.
    """
    if not _genre_playlists_active():
        return 0
    album_names = [str(a).strip() for a in (albums or []) if str(a).strip()]
    if not album_names:
        return 0
    try:
        _affected_started = time.monotonic()
        min_stars, max_genres = _genre_refresh_config()
        previous = {
            str(album).strip().casefold(): {
                str(g) for g in (genres or set()) if str(g).strip()
            }
            for album, genres in (previous_genres_by_album or {}).items()
        }

        affected: set[str] = set()
        for album in album_names:
            affected |= previous.get(album.casefold(), set())
            affected |= _playlist_genres_from_rows(
                _genre_playlist_rows_for_album(artist, album, min_stars),
                max_genres=max_genres,
            )
        if timings is not None:
            timings["affected_genres"] = time.monotonic() - _affected_started

        if not affected:
            return 0
        _refresh_started = time.monotonic()
        with _playlist_mutation_lock():
            written = _create_genre_top_track_playlists(
                only_genres=affected,
                cleanup_orphans=False,
            )
        if timings is not None:
            timings["genre_playlist_refresh"] = time.monotonic() - _refresh_started
        if written:
            log_unified(
                f"[FINALISE_STAGE] Genre playlists (incremental, {artist}): "
                f"{written} playlist(s) synced"
            )
        return written
    except Exception as exc:
        logger.debug(
            "Per-artist genre playlist refresh failed",
            artist=artist, albums=album_names, error=str(exc),
        )
        return 0


def _genre_affected_genres_for_albums(artist: str, albums: list[str]) -> set[str]:
    """The genre playlists the tracks of *albums* can pool into."""
    min_stars, max_genres = _genre_refresh_config()
    affected: set[str] = set()
    for album in albums:
        affected |= _playlist_genres_from_rows(
            _genre_playlist_rows_for_album(artist, album, min_stars),
            max_genres=max_genres,
        )
    return affected


# ---------------------------------------------------------------------------
# Per-artist AI-cover pass (the full-library-scan gap)
# ---------------------------------------------------------------------------

_GENRE_COVER_ID_CACHE: dict[str, str] = {}
_GENRE_COVER_ID_CACHE_AT = 0.0
_GENRE_COVER_ID_CACHE_TTL = 300.0
_GENRE_COVER_ID_LOCK = threading.Lock()


def _genre_playlist_ids_by_name() -> dict[str, str]:
    """``playlist name (casefolded) -> Navidrome playlist id``."""
    global _GENRE_COVER_ID_CACHE, _GENRE_COVER_ID_CACHE_AT

    now = time.monotonic()
    with _GENRE_COVER_ID_LOCK:
        if (
            _GENRE_COVER_ID_CACHE
            and (now - _GENRE_COVER_ID_CACHE_AT) < _GENRE_COVER_ID_CACHE_TTL
        ):
            return dict(_GENRE_COVER_ID_CACHE)

        ids: dict[str, str] = {}
        for client in _navidrome_clients():
            try:
                for pl in client.fetch_all_playlists() or []:
                    name = str(pl.get("name") or "").strip()
                    pid = str(pl.get("id") or "").strip()
                    if name and pid:
                        ids.setdefault(name.casefold(), pid)
            except Exception as exc:
                logger.debug("Genre cover playlist id fetch failed", error=str(exc))

        _GENRE_COVER_ID_CACHE = ids
        _GENRE_COVER_ID_CACHE_AT = now
        return dict(ids)


def refresh_genre_playlist_covers_for_artist(artist: str, albums: list[str]) -> list[str]:
    """Ensure the AI cover art for the genre playlists *artist*'s albums feed."""
    album_names = [str(a).strip() for a in (albums or []) if str(a or "").strip()]
    if not album_names:
        return []

    try:
        from helpers.config_helpers import get_gemini_config, get_genre_cover_config

        cover_cfg = get_genre_cover_config()
        gem = get_gemini_config()
        if not cover_cfg["enabled"]:
            if gem["enabled"] and gem["api_key"]:
                log_unified(
                    "🎨 Genre playlist covers: OFF — tick 'AI Genre Covers' in "
                    "Config ▸ Playlists (the Gemini key alone does not enable them)"
                )
            return []
        if not gem["enabled"] or not gem["api_key"]:
            log_unified(
                "🎨 Genre playlist covers: Gemini is not configured "
                "(Config ▸ API Integrations ▸ Google Gemini)"
            )
            return []

        if not _genre_playlists_active():
            return []

        affected = _genre_affected_genres_for_albums(artist, album_names)
        if not affected:
            return []

        from services.playlists.genre_cover_service import generate_genre_cover

        playlist_ids = _genre_playlist_ids_by_name()
        clients = _navidrome_clients()
        if not clients:
            return []

        touched: list[str] = []
        applied = 0
        pending: list[tuple[str, str, str]] = []
        for genre in sorted(affected):
            display = _display_genre(genre)
            playlist_name = _genre_playlist_name(display)
            touched.append(playlist_name)
            playlist_id = playlist_ids.get(playlist_name.casefold())
            if not playlist_id:
                logger.debug(
                    "Genre playlist not on the server yet — cover deferred",
                    playlist=playlist_name,
                )
                continue
            pending.append((display, playlist_name, playlist_id))

        for display, playlist_name, playlist_id in pending:
            for client in clients:
                cover = generate_genre_cover(
                    display,
                    playlist_name,
                    client,
                    regenerate=cover_cfg["regenerate"],
                    playlist_id=playlist_id,
                )
                if cover.get("ok"):
                    if cover.get("status") == "generated":
                        applied += 1
                        log_unified(
                            f"🎨 Playlist cover: AI artwork set for '{playlist_name}'"
                        )
                    break
                logger.warning(
                    "Genre playlist cover not applied",
                    playlist=playlist_name,
                    reason=cover.get("reason"),
                )

        if touched:
            log_unified(
                f"🎨 Genre playlists for '{artist}': {', '.join(touched)} "
                f"— {applied} cover(s) generated"
            )
        return touched
    except Exception as exc:
        logger.warning(
            "Per-artist genre playlist cover pass failed", artist=artist, error=str(exc),
        )
        return []


def _create_genre_top_track_playlists(
    prune_only: bool = False,
    only_genres: set[str] | None = None,
    *,
    cleanup_orphans: bool = True,
    timings: dict[str, float] | None = None,
    plan_only: bool = False,
    plan_out: dict[str, list[str]] | None = None,
    rows_override: list[dict[str, Any]] | None = None,
) -> int:
    """Create/update genre top-tracks playlists.

    ``only_genres`` is pushed into the ROW QUERY, not just the write loop: an
    incremental refresh must not load the entire eligible library and build
    every genre pool only to discard the result before writing.

    ``cleanup_orphans`` must be False for an incremental artist/album refresh.
    An incremental pass has no library-wide view, so it cannot prove an
    unrelated managed playlist is obsolete. Only the global rebuild sweeps.

    ⭐ ``plan_only`` computes what WOULD be written and writes nothing.

    It fills ``plan_out`` with ``{playlist_name: [song_id, …]}`` — the exact
    ordered list this pass would push — and returns the number of playlists it
    would touch. The emptiness of a list is meaningful: a playlist mapped to
    ``[]`` is one this pass would CLEAR. A PREVIEW uses this rather than a
    second implementation of the pool logic, because two copies of "which
    tracks belong to which genre" is how a preview starts disagreeing with the
    apply it is meant to describe.

    ``rows_override`` substitutes the track rows to pool by. A preview needs it:
    it must predict the playlists built from the genres it is about to WRITE,
    not from the ones the database still holds. Passing the rewritten rows makes
    the prediction match the apply instead of describing the state before it.
    """
    try:
        from helpers.config_helpers import get_config
        cfg = (get_config() or {}).get("playlists") or {}
    except Exception:
        cfg = {}

    min_stars = max(1, int(cfg.get("genre_playlists_min_stars", 4) or 4))
    max_genres = _playlist_pool_genre_limit(cfg)
    create_threshold = max(1, int(cfg.get("genre_playlists_create_threshold", 100) or 100))
    delete_threshold = max(1, int(cfg.get("genre_playlists_delete_threshold", 80) or 80))
    max_tracks = _resolve_genre_max_tracks(cfg)
    # ⚠️ ``playlists.playlist_order_mode`` is deliberately NOT read here: a genre
    # Top Tracks list ranks by listener REACH (one cross-artist number), not by
    # the album-relative score that switch selects between. The switch still
    # governs the cross-artist *curated* builders, where it is meaningful.
    # ⭐ A GENRE CHART IS NOT A CURATED SELECTION: default to NO per-artist cap.
    # The length is governed by ``genre_playlists_max_tracks``.
    max_per_artist = _resolve_max_per_artist(cfg, default=0)
    interleave_artists = bool(cfg.get("playlist_interleave_artists", True))

    create_enabled = _genre_playlists_enabled()
    delete_enabled = _genre_playlists_delete_enabled()

    norm_only_genres = None
    if only_genres is not None:
        # Canonicalised with the SAME helper the pool key uses, so "Synth-pop"
        # in the affected set matches "synthpop" in the pool.
        norm_only_genres = {_pool_genre_key(g) for g in only_genres}
        norm_only_genres.discard("")

    if rows_override is not None:
        rows = [dict(r) for r in rows_override]
    elif only_genres is None:
        rows = _fetch_genre_playlist_rows(min_stars)
    else:
        rows = _fetch_genre_playlist_rows(min_stars, genres=only_genres)

    # ⭐ THE STAR FLOOR IS RE-ASSERTED HERE, NOT ONLY IN THE SQL.
    #
    # Reported: "Tracks rated only 3 star are showing in top genre playlists".
    # The query has always filtered ``COALESCE(stars, star_rating) >=
    # min_stars``, but that predicate was the ONLY gate — so any route that did
    # not go through it admitted a lower tier:
    #
    #   * ``rows_override`` (the genre/playlist resync PREVIEW) substitutes an
    #     arbitrary row set and never touches the query;
    #   * ``_GENRE_ROWS_CACHE`` serves rows for 120 s keyed on ``min_stars``
    #     alone, so a rating DEMOTED to 3★ between the fetch and the rebuild was
    #     still pooled at its old tier;
    #   * ``COALESCE(stars, star_rating)`` lets a stale second rating column
    #     satisfy the threshold while the displayed ``stars`` reads 3.
    #
    # ``stars`` on the row IS what the query selected as authoritative, so
    # filtering on it here makes every path agree with the configuration. The
    # Essential Collection already does exactly this (see ``rows = [row for row
    # in rows if int(row.get("stars") or 0) >= 4]``); the genre family was the
    # only builder whose floor lived in one place.
    if min_stars:
        _before_floor = len(rows)
        rows = [r for r in rows if int(r.get("stars") or 0) >= int(min_stars)]
        if len(rows) != _before_floor:
            logger.info(
                "Genre playlists: dropped below-floor track(s)",
                min_stars=int(min_stars),
                tracks_dropped=_before_floor - len(rows),
            )
    if not rows:
        return 0

    try:
        from helpers.config_helpers import get_excluded_playlist_artists

        _excluded_artists = get_excluded_playlist_artists()
    except Exception as exc:
        logger.debug("Excluded-artist config read failed", error=str(exc))
        _excluded_artists = set()

    if _excluded_artists:
        _before = len(rows)
        rows = [
            r for r in rows
            if not _row_artist_is_excluded(r, _excluded_artists)
        ]
        if len(rows) != _before:
            logger.info(
                "Genre playlists: skipped excluded artist(s)",
                tracks_skipped=_before - len(rows),
                artists=sorted(_excluded_artists),
            )
        if not rows:
            return 0

    existing_playlists = set()
    existing_playlist_ids: dict[str, str] = {}
    if create_enabled or delete_enabled:
        for client in _navidrome_clients():
            for pl in client.fetch_all_playlists() or []:
                _pl_name = str(pl.get("name") or "").strip()
                if not _pl_name:
                    continue
                existing_playlists.add(_pl_name.casefold())
                _pl_id = str(pl.get("id") or "").strip()
                if _pl_id:
                    existing_playlist_ids.setdefault(_pl_name.casefold(), _pl_id)

    def _track_genres(row: dict[str, Any]) -> list[str]:
        genres, _owned = _resolve_playlist_genres(
            row,
            max_genres=max_genres,
        )
        if norm_only_genres is None:
            return genres
        # Only build pools the caller asked for. The row query already
        # over-includes, so this also drops a track's UNRELATED genres.
        return [
            genre
            for genre in genres
            if _pool_genre_key(genre) in norm_only_genres
        ]

    # ⭐ GENRE EXCLUSIONS WERE REMOVED HERE — the Final Genres now do the job.
    #
    # The old block kept a "crossover" artist out of a playlist that was not its
    # genre ("Keep Metal Out Of These Playlists", default ``alternative rock``).
    # It judged the track by its SOURCE columns (``_track_own_genre_tokens``),
    # never by the cleaned ``genres`` value — the same stale-source defect that
    # was already fixed for POOLING but not for this.
    #
    # Two consequences made it actively wrong once Final Genres were arbitrated
    # per track:
    #
    # 1. REDUNDANT. ``playlist_pool_genres`` only yields the track's FINAL
    #    genres, and those are now mutually exclusive — a track whose final
    #    genres say "Alternative Metal" never pools into "Alternative Rock", so
    #    there is nothing left to exclude.
    # 2. HARMFUL. A track whose final genres are "Alternative Rock" but whose
    #    stale ``musicbrainz_genres`` still said "Nu Metal" was judged METAL and
    #    removed from the rock playlist — the correct tag losing to a stale one.
    #
    # The collection's decision: remove the feature rather than re-point it,
    # because with clean genres it has no work left to do.

    pools: dict[str, list[dict[str, Any]]] = defaultdict(list)
    genre_freq: dict[str, int] = defaultdict(int)
    genre_display: dict[str, str] = {}

    # ⭐ ARTIST-WIDE PERCENTILE COHORT, BUILT ONCE FROM THE ELIGIBLE ROWS.
    #
    # The stored score is album-relative, so ranking a Top Tracks list on it
    # answers "which track carried this album" rather than "which of this act's
    # songs are the hits". Building each act's cohort here lets the order key
    # place a track in its artist's WHOLE catalogue.
    #
    # Keyed on the same cap artist the per-artist quota uses, so a guest credit
    # is scored against the act whose album it is — not against the guest.
    _artist_scores: dict[str, list[float]] = defaultdict(list)
    _current_year = datetime.now().year
    for _row in rows:
        if not _track_is_playlist_eligible(_row):
            continue
        _score = float(
            _row.get("popularity_score")
            or _row.get("final_score")
            or _row.get("popularity")
            or 0
        )
        if _score > 0:
            _artist_scores[_cap_artist_key(_row)].append(_score)

    # ⭐ ONE PERCENTILE PER ROW, COMPUTED ONCE — NOT ONCE PER GENRE.
    #
    # A track pools into up to ``max_genres`` playlists, so computing the
    # percentile inside the genre loop repeated identical work 3-5x per track
    # and made the per-track cost 309x what it replaced (~15 s per 60k tracks).
    # The cohort does not depend on the genre, so it is resolved here.
    _percentile_by_row: dict[int, float] = {}
    try:
        from services.popularity.popularity_math import (
            artist_catalogue_percentiles,
        )

        _by_artist: dict[str, list[tuple[int, float]]] = defaultdict(list)
        for _i, _row in enumerate(rows):
            if not _track_is_playlist_eligible(_row):
                continue
            _s = float(
                _row.get("popularity_score")
                or _row.get("final_score")
                or _row.get("popularity")
                or 0
            )
            if _s > 0:
                _by_artist[_cap_artist_key(_row)].append((_i, _s))

        for _key, _pairs in _by_artist.items():
            _pcts = artist_catalogue_percentiles(
                [s for _i, s in _pairs], _artist_scores.get(_key) or []
            )
            for (_i, _s), _p in zip(_pairs, _pcts):
                _percentile_by_row[_i] = _p
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Artist-percentile precompute unavailable", error=str(exc))

    # ⭐ ELIGIBILITY IS APPLIED HERE, BEFORE ANY RANKING OR CAP.
    #
    # A live take or a stats-excluded track must not take a slot at all — not
    # even one that is later dropped — because dropping it AFTER the cap leaves
    # the playlist one short (the reported "Alternative Rock has 299 tracks").
    # Filtering the input is the only place where "every eligible track" and
    # "the top N" are the same promise.
    _ineligible_count = 0
    for _row_index, row in enumerate(rows):
        if not _track_is_playlist_eligible(row):
            _ineligible_count += 1
            continue
        track_genres = _track_genres(row)

        is_christmas = is_christmas_track(
            title=str(row.get("title") or ""),
            album=str(row.get("album") or ""),
            genres=row.get("genres"),
        )

        # ⭐ A seasonal track with no musical genre still belongs in a Christmas
        # pool. ``playlist_pool_genres`` drops the Christmas/Holiday tokens (they
        # are extras, not pool keys), so a track whose ONLY genre was "Christmas"
        # would otherwise vanish from every playlist.
        #
        # ⚠️ IT USES THE UNIFIED CHRISTMAS KEY, not the separate "Holiday" pool.
        # There used to be TWO catch-all lists for the same thing — "Holiday -
        # Top Tracks" and "Christmas - Top Tracks" — so a seasonal track whose
        # genre WAS "Christmas" landed in one and a track identified only by its
        # title landed in the other, for no reason a user could see.
        if not track_genres and is_christmas:
            track_genres = [_CHRISTMAS_POOL_DISPLAY]

        for genre in track_genres:
            # ⭐ ONE KEY PER GENRE, NOT ONE PER SPELLING.
            # "Synth-pop" and "Synthpop" canonicalise to the same key here, so
            # they share one pool and therefore one playlist.
            norm_key = _pool_genre_key(genre)
            if not norm_key:
                continue

            if is_christmas and not is_christmas_genre_token(norm_key):
                # ⭐ CHRISTMAS POOLS BY BASE GENRE, not by leaf genre.
                #
                # Requested: *"Christmas playlists should follow the same rules as
                # the covers playlist, where they are just created by base
                # genre."* The covers builder groups on
                # ``classify_main_genre`` (root vocabulary genre), so a track is
                # filed under "Metal"/"Rock", never "Nu Metal". This branch used
                # to prefix the LEAF genre, producing "Christmas Nu Metal - Top
                # Tracks" and "Christmas Metalcore - Top Tracks" as separate
                # lists for one family.
                #
                # The leaf genre is kept as the fallback: a seasonal track whose
                # genres the vocabulary cannot resolve to a root still gets a
                # Christmas list rather than vanishing.
                _main = _classify_main(norm_key, genre)
                if _main:
                    target_norm_key = f"christmas {_main.lower()}"
                    target_display = f"Christmas {_main}"
                else:
                    target_norm_key = f"christmas {norm_key}"
                    target_display = f"Christmas {genre.title()}"
            elif is_christmas:
                # The marker token itself ("Christmas"/"Xmas"/"Holiday") — the
                # catch-all list, now sharing the same key as the bare case above.
                target_norm_key = _CHRISTMAS_POOL_KEY
                target_display = _CHRISTMAS_POOL_DISPLAY
            else:
                target_norm_key = norm_key
                target_display = genre

            _row_score = float(
                row.get("popularity_score") or row.get("final_score") or 0
            )
            _percentile = 0.0
            _recency_cap = 0.0
            try:
                from services.popularity.popularity_math import recency_boost_cap

                # ⭐ The percentile was resolved ONCE per row before the genre
                # loop; recomputing it here repeated identical work for every
                # genre this track pools into.
                _percentile = _percentile_by_row.get(_row_index, 0.0)
                _recency_cap = recency_boost_cap(
                    row.get("release_year") or row.get("year"), _current_year
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.debug("Artist-percentile scoring unavailable", error=str(exc))

            pools[target_norm_key].append({
                "id": str(row.get("id") or ""),
                "title": str(row.get("title") or "Unknown"),
                "file_path": str(row.get("file_path") or ""),
                "duration": row.get("duration"),
                "stars": int(row.get("stars") or 0),
                "score": _row_score,
                "popularity_score": _row_score,
                "final_score": float(row.get("final_score") or row.get("popularity_score") or 0),
                # ⭐ Ranked against the act's WHOLE catalogue, not just this
                # album, and the most a brand-new track may gain on recency.
                "artist_catalogue_percentile": _percentile,
                "recency_cap": _recency_cap,
                # ⭐ The genres this track ACTUALLY carries, so the playlist
                # self-check can verify membership. Without this the verifier
                # read a missing key and reported every track as a mismatch.
                "genres": list(track_genres or []),
                "exclude_from_stats": bool(row.get("exclude_from_stats")),
                "lastfm_listeners": int(row.get("lastfm_listeners") or 0),
                "listenbrainz_listens": int(row.get("listenbrainz_listens") or 0),
                "artist": str(row.get("artist") or row.get("album_artist") or ""),
                "album_artist": str(row.get("album_artist") or ""),
                "is_live": int(row.get("is_live") or 0),
                "is_compilation": int(row.get("is_compilation") or 0),
                # ⭐ Carried so the PARENT-ROLLUP pass can tell a seasonal track
                # from an ordinary one. ``genres`` above has already had the
                # Christmas/Holiday MARKER stripped by ``playlist_pool_genres``
                # (it is an extra, not a pool key), so re-detecting from that list
                # answered "not seasonal" and let Christmas songs leak into the
                # ordinary Metal/Rock rollups.
                "_seasonal": bool(is_christmas),
            })
            genre_freq[target_display] += 1
            current_top = genre_display.get(target_norm_key)
            if not current_top or genre_freq[target_display] > genre_freq[current_top]:
                genre_display[target_norm_key] = target_display

    # ⭐⭐ PARENT-GENRE ROLLUPS — "Metal", "Punk", "Rock" ALONGSIDE the leaf lists.
    #
    # Requested: *"Metal genre should include all metal and metalcore based genres;
    # Punk should include all punk based genres such as emo, ska, etc; Rock should
    # include all rock based genres such as grunge."*
    #
    # Each track is added to ITS MAIN GENRE's pool IN ADDITION to the leaf pool it
    # already joined, so "Metalcore - Top Tracks" keeps existing and a track also
    # appears in "Metal - Top Tracks". Nothing is removed and no leaf list loses a
    # member — the only cost is that a track can appear in two playlists, which is
    # exactly what a rollup means.
    #
    # ``classify_main_genre`` is the SAME authority the per-genre Great Covers
    # builder uses: it folds every subgenre to its vocabulary ROOT via the
    # deciding-family rule, so "Nu Metal" lands in Metal and "Grunge" in Rock
    # without any mapping table here.
    #
    # ⚠️ SKIPPED FOR SEASONAL POOLS. A Christmas track is already routed into its
    # own "Christmas …" pool; folding it into a parent as well would put
    # Christmas songs in the ordinary Metal/Rock lists, which the Christmas
    # exclusion policy exists to prevent.
    if _parent_rollups_enabled():
        try:
            from services.playlists.main_genres import classify_main_genre

            # Snapshot the leaf pools first: we are adding to ``pools`` while
            # reading it, and a rollup key can collide with a leaf key (the
            # "Metal" leaf pool IS the metal root pool).
            _leaf_snapshot = {
                key: list(entries) for key, entries in pools.items()
            }
            for _leaf_key, _entries in _leaf_snapshot.items():
                if is_christmas_genre_token(_leaf_key):
                    continue
                for _entry in _entries:
                    # ⚠️ SEASONAL TRACKS NEVER JOIN A PARENT ROLLUP.
                    #
                    # The Christmas exclusion policy exists so seasonal songs do
                    # not appear in the ordinary lists; a rollup is an ordinary
                    # list, so folding a Christmas track into "Metal" would leak
                    # exactly what the policy prevents. It already has its own
                    # "Christmas Metal" pool.
                    #
                    # The flag is carried on the entry (``_seasonal``) because the
                    # genre list here has already lost the Christmas marker.
                    if _entry.get("_seasonal"):
                        continue
                    _main = classify_main_genre(_entry.get("genres") or [])
                    if not _main:
                        continue
                    _display = str(_main.get("display") or _main.get("id") or "").strip()
                    # ⭐ AN EXCLUDED CHILD KEEPS ITS LEAF PLAYLIST AND STAYS OUT OF
                    # THE PARENT ROLLUP.
                    #
                    # Reported: "add exclusions so Post-Punk, Hardcore Punk, Ska
                    # etc. don't feed Punk". The vocabulary files all three under
                    # punk — correct for the genre engines — but "Punk - Top
                    # Tracks" is an audience list and those are separate branches.
                    # The leaf playlist ("Post-Punk - Top Tracks") is untouched;
                    # only the rollup membership is withheld.
                    _excluded_for = _rollup_exclusions().get(
                        str(_main.get("id") or "").strip().casefold(), ()
                    )
                    if _excluded_for:
                        _leaf_display = str(
                            genre_display.get(_leaf_key)
                            or _entry.get("genres", [""])[0]
                            or ""
                        ).strip()
                        _leaf_folded = _leaf_display.casefold()
                        if _leaf_folded in {v.casefold() for v in _excluded_for}:
                            continue
                    # ⚠️ KEY IT THROUGH ``_pool_genre_key``, THE SAME NORMALISER
                    # THE LEAF POOLS USE. ``normalize_main_genre_key`` produces
                    # underscores ("hip_hop") while pool keys use spaces
                    # ("hip hop"), so using it here would make a multi-word root
                    # a SECOND pool and write a duplicate "Hip Hop - Top Tracks".
                    _main_key = _pool_genre_key(_display)
                    if not _main_key:
                        continue
                    # The root's own leaf pool already IS the rollup.
                    if _main_key == _leaf_key:
                        continue
                    pools[_main_key].append(_entry)
                    genre_freq[_display] += 1
                    _current = genre_display.get(_main_key)
                    if not _current or genre_freq[_display] > genre_freq[_current]:
                        genre_display[_main_key] = _display
        except Exception as exc:
            # A taxonomy failure must not lose the leaf playlists.
            logger.debug("Parent-genre rollups skipped", error=str(exc))

    def _tiebreak(item: dict[str, Any]) -> tuple:
        return (
            _version_class_rank(item),
            item["is_live"],
            item["is_compilation"],
            -item["stars"],
            -float(item.get("final_score") or item.get("score") or 0),
            item["title"].casefold(),
        )

    # ⭐ GENRE TOP TRACKS — ONE GLOBAL REACH RANKING PER GENRE.
    #
    # The owner's spec for genre G:
    #
    #   1. pool   — tracks whose FINAL genres include G, live/remix/demo removed,
    #               duplicates merged keeping the original album version;
    #   2. include — stars >= min_stars AND reach >= the GLOBAL 50th percentile
    #               of all tracks in G (NOT artist-relative);
    #   3. reach  — Last.fm listeners, falling back to ListenBrainz listens;
    #   4. rank   — reach descending, with the artist cap applied WHILE WALKING
    #               DOWN the ranking, so each artist's slots go to their biggest;
    #   5. covers — held to the same threshold as anything else;
    #   6. length — the existing max_tracks cap, order preserved.
    #
    # ⚠️ WHY GLOBAL AND NOT THE ARTIST COHORT. The previous order key led with
    # ``artist_catalogue_percentile``, which answers "is this one of the artist's
    # own hits". In a genre list that is the wrong question twice over: a minor
    # act's best song outranked a major act's, and the 300-track cap filled with
    # acts whose best song nobody has heard. Reach is the only cross-artist
    # number available (the stored score is album-relative).
    _genre_reach_thresholds: dict[str, float] = {}
    _reach_by_genre: dict[str, list[float]] = defaultdict(list)
    for _row in rows:
        if not _track_is_playlist_eligible(_row):
            continue
        _row_reach = _essential_reach(_row)
        if _row_reach <= 0:
            continue
        for _genre in _track_genres(_row):
            _key = _pool_genre_key(_genre)
            if _key:
                _reach_by_genre[_key].append(_row_reach)
    for _key, _values in _reach_by_genre.items():
        _threshold = _essential_percentile(_values, 0.50)
        if _threshold is not None:
            _genre_reach_thresholds[_key] = _threshold

    _relevance_dropped = 0

    def _unique_by_track_id(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep the FIRST row for each track id, preserving order.

        ⭐ WHY THIS IS NEEDED EVEN THOUGH ``_group_duplicate_tracks`` MERGES ROWS.

        That grouping merges rows that are the same TRACK; it says nothing about
        a list that already contains the same ``id`` more than once. Nothing
        between the pool and ``update_playlist_songs`` checked for that, so a
        repeated id was written twice — the reported "Exilia – Over the Edge is
        both track 1 and track 300 of Nu Metal, so the playlist has only 299
        unique tracks".

        A Navidrome playlist holding one id twice still has ONE track, so the
        playlist silently came up short: "300 slots" became 299 tracks.
        """
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for row in rows or []:
            track_id = str(row.get("id") or "").strip()
            if track_id:
                if track_id in seen:
                    continue
                seen.add(track_id)
            out.append(row)
        return out

    written = 0
    skipped_unchanged = 0
    keep_playlist_names: set[str] = set()
    _cover_checked = 0
    _cover_generated = 0
    _cover_skipped = 0
    _cover_failed = 0
    _cover_flag_off = False
    _cover_enabled = False

    # ⭐ EVERY AFFECTED GENRE MUST BE VISITED, INCLUDING ONE THAT IS NOW EMPTY.
    #
    # ``pools`` only contains genres that still have tracks, so iterating it
    # alone skipped a genre whose tracks had ALL lost it — and its playlist on
    # Navidrome kept those tracks forever. That is the reported "some of the
    # playlists are being generated from tracks that have had genres removed,
    # but the tracks are still on the playlist": the genre MOVED (or was
    # suppressed by the metal-over-rock policy), the tracks were correctly
    # re-tagged, and the playlist was simply never updated because nothing
    # visited its key.
    #
    # The affected set is already computed by the callers (``only_genres``), so
    # a genre in it with no tracks left is an EMPTY pool that must be synced
    # down to nothing.
    _empty_genre_keys: list[str] = []
    if norm_only_genres:
        for _token in sorted(norm_only_genres):
            if _token in pools:
                continue
            # A seasonal pool key is "christmas <genre>"; accept that shape too.
            if f"christmas {_token}" in pools:
                continue
            _empty_genre_keys.append(_token)

    for norm_key, tracks in pools.items():
        if norm_only_genres is not None and norm_key not in norm_only_genres:
            # A seasonal track's pool key is "christmas <genre>"; the affected
            # set carries the raw genre, so accept that derived key too.
            if not any(norm_key == f"christmas {token}" for token in norm_only_genres):
                continue
        genre = genre_display[norm_key]

        winners = [
            min(group, key=_tiebreak)
            for group in _group_duplicate_tracks(tracks)
        ]
        # ⭐ DE-DUPLICATE BEFORE THE CAP, NOT AFTER IT.
        #
        # Two different groups can hold the SAME track id (the grouping keys on
        # title+artist as well as id, so a mis-keyed row slips through). Removing
        # the repeat AFTER `[:max_tracks]` would leave the playlist short by one
        # — the reported "299 tracks instead of 300". Here the slot is freed
        # before the slice, so the next eligible track fills it.
        winners = _unique_by_track_id(winners)

        # ⭐ STEP 2 — THE GLOBAL 50th-PERCENTILE RELEVANCE FLOOR.
        #
        # Applied to EVERY row including covers: the spec keeps the covers that
        # earn their place ("Behind Blue Eyes", "Smooth Criminal") and drops the
        # ones that only appear because something once tagged them. A cover is
        # not a category here, so it gets no exemption.
        #
        # A genre with no usable reach data has no threshold and is left
        # ungated — a floor of zero would keep everything, which looks identical
        # but would silently disable the rule the moment the data came back.
        _reach_floor = _genre_reach_thresholds.get(norm_key)
        if _reach_floor is not None:
            _kept_rows = [
                row for row in winners
                if _essential_reach(row) >= _reach_floor
            ]
            _relevance_dropped += len(winners) - len(_kept_rows)
            winners = _kept_rows

        qualifying_count = len(winners)
        playlist_name = _genre_playlist_name(_display_genre(genre))
        playlist_exists = playlist_name.casefold() in existing_playlists

        if qualifying_count >= delete_threshold:
            keep_playlist_names.add(playlist_name)

        if prune_only:
            continue

        if not create_enabled and not playlist_exists:
            continue

        # ⭐ STEP 4 — RANK BY REACH, THEN APPLY THE ARTIST CAP WHILE WALKING DOWN.
        #
        # The cap is applied to the RANKED list, so each artist's five slots go
        # to their five biggest tracks in this genre rather than to whichever
        # five happened to survive a different ordering.
        #
        # ``_ordered_playlist_rows`` is not used here: its key leads with
        # ``artist_catalogue_percentile`` (an artist-relative question) and then
        # the configured ``playlist_order_mode``. A genre list spans artists, so
        # it needs ONE cross-artist number — reach.
        winners = sorted(
            winners,
            key=lambda r: (
                # ⭐ TIER BEFORE EVERYTHING. Reach and the studio-over-compilation
                # preference only order tracks WITHIN a star tier; either one
                # leading let a 4★ outrank an eligible 5★, producing the
                # LOWER_STAR_USED self-check failure.
                -int(r.get("stars") or 0),
                0 if int(r.get("is_compilation") or 0) == 0 else 1,
                -_essential_reach(r),
                str(r.get("title") or "").casefold(),
                str(r.get("id") or ""),
            ),
        )
        winners = _apply_artist_cap(winners, max_per_artist)
        # ⭐ The post-cap pool, BEFORE the target slice. Kept so the self-check
        # can distinguish "the cap removed tracks" from "the playlist is short".
        _capped_pool = list(winners)
        if max_tracks:
            winners = winners[:max_tracks]
        if interleave_artists:
            winners = _interleave_artists(winners)

        # ⭐ THE CREATION GATE USES THE FINAL TRACK COUNT, NOT THE POOL SIZE.
        #
        # ⚠️ REPORTED: "The playlist rebuild also doesn't stick to the minimum
        # tracks required for playlist creation in the config." The gate used
        # ``qualifying_count`` — measured BEFORE the artist cap and the
        # ``max_tracks`` slice — so a genre with 120 qualifying tracks passed a
        # 100-track threshold and then shipped 48-66 after the cap removed the
        # rest. The config says how many tracks a playlist must HAVE, so the
        # number that decides it must be the one that is written.
        #
        # ⚠️ Evaluated AFTER the slice but BEFORE rotation: rotation only
        # reorders survivors, so it cannot change the count.
        _final_count = len(winners)
        if not playlist_exists and _final_count < create_threshold:
            # DEBUG, not INFO: one line PER GENRE. A library has hundreds of
            # tiny genres, so this flooded the log with hundreds of "not
            # created" lines on every rebuild and buried the real scan output.
            logger.debug(
                "Genre playlist not created — it would be shorter than the "
                "creation threshold",
                genre=genre,
                would_have=_final_count,
                threshold=create_threshold,
                qualifying=qualifying_count,
            )
            continue
        # An existing playlist that can no longer reach the DELETE threshold is
        # removed rather than left as a shrinking stub.
        if playlist_exists and _final_count < min(delete_threshold, create_threshold):
            _delete_playlist_from_navidrome(playlist_name)
            keep_playlist_names.discard(playlist_name)
            continue

        # ⭐ SELF-CHECK BEFORE THE ROTATION, on the actual selection.
        #
        # The rotation only reorders survivors, so the invariants are settled
        # here — and a failure names the playlist rather than surfacing later as
        # "the playlist looks wrong".
        #
        # ⚠️ WRAPPED: this is a DIAGNOSTIC. It runs inside the per-genre loop, so
        # an exception here would abort every remaining playlist of the rebuild.
        try:
            _log_playlist_problems(
                playlist_name,
                _verify_genre_playlist(
                    genre=genre,
                    playlist_name=playlist_name,
                    winners=winners,
                    max_tracks=max_tracks,
                    max_per_artist=max_per_artist,
                    eligible_pool_size=qualifying_count,
                    capped_pool_size=len(_capped_pool),
                    pool=_capped_pool,
                    min_stars=min_stars,
                ),
            )
        except Exception as _verify_exc:
            logger.debug(
                "Playlist self-check could not run",
                playlist=playlist_name, error=str(_verify_exc),
            )

        # ⭐ AFTER the slice, always. Shuffling before it would let the cap drop
        # genuinely top tracks at random; here the rotation can only reorder the
        # tracks that already qualified.
        #
        # "genre_top_tracks" is a CHART, so it rotates: a top-tracks list that
        # always reads in the same sequence looks stale even when nothing about
        # the music changed.
        #
        # ⚠️ WHOLE-LIST ROTATION, NOT BAND-LIMITED.
        #
        # The band-limited version (reach rounded to one significant figure)
        # left the chart reading "highest popularity first" week after week —
        # reported as "Top tracks never seems to be shuffled, it's always the
        # same order of highest popularity first". The weekly rotation is the
        # chart's shuffle: once per ISO week the same tracks come back in a new
        # sequence (the seed is deterministic, so a rebuild inside the same week
        # never churns the push). The reach ranking still decides WHICH tracks
        # are in the list and their order before the rotation.
        winners = _weekly_shuffle(
            winners,
            playlist_key=playlist_name,
            scope="genre_top_tracks",
        )

        _song_ids = [str(t.get("id") or "").strip() for t in winners if str(t.get("id") or "").strip()]
        if not _song_ids:
            continue

        # ⭐ PLAN-ONLY stops here: the list above IS what would be pushed, and
        # nothing below this point may run without touching Navidrome.
        if plan_only:
            if plan_out is not None:
                plan_out[playlist_name] = list(_song_ids)
            written += 1
            continue

        try:
            _known_pl_id = existing_playlist_ids.get(playlist_name.casefold())
            sync_res = _sync_playlist_to_navidrome(
                playlist_name,
                _song_ids,
                rows=winners,
                existing_playlist_id=_known_pl_id,
                # ⭐ ``playlist_exists`` was already computed from the server's
                # own playlist list, so passing it here costs nothing and is
                # what makes "deleted in Navidrome comes back" immediate rather
                # than waiting for the age bound.
                server_confirmed_exists=playlist_exists,
            )
            if not _playlist_sync_succeeded(sync_res):
                logger.warning(
                    "Genre playlist sync failed — Navidrome keeps its previous contents",
                    genre=genre,
                    playlist=playlist_name,
                    requested=len(_song_ids),
                    failed_clients=sync_res.get("failed") if isinstance(sync_res, dict) else None,
                )
                continue
            keep_playlist_names.add(playlist_name)
            _resolved_pl_id = str(sync_res.get("playlist_id") or "") or _known_pl_id
            if _resolved_pl_id:
                existing_playlist_ids[playlist_name.casefold()] = _resolved_pl_id
            if sync_res.get("skipped"):
                skipped_unchanged += 1
            else:
                log_scan_detail(f"[PLAYLIST] Synced '{playlist_name}' to Navidrome ({len(_song_ids)} tracks)")
                written += 1

            try:
                from helpers.config_helpers import get_genre_cover_config

                _genre_cover_cfg = get_genre_cover_config()
                if not _genre_cover_cfg["enabled"]:
                    _cover_flag_off = True
                else:
                    _cover_enabled = True
                if _genre_cover_cfg["enabled"]:
                    from services.playlists.genre_cover_service import (
                        generate_genre_cover,
                    )

                    _cover_display = _display_genre(genre)
                    _cover_checked += 1
                    for _cover_client in _navidrome_clients():
                        _cover = generate_genre_cover(
                            _cover_display,
                            playlist_name,
                            _cover_client,
                            regenerate=_genre_cover_cfg["regenerate"],
                            playlist_id=_resolved_pl_id,
                        )
                        if _cover.get("ok"):
                            if _cover.get("status") == "generated":
                                _cover_generated += 1
                                log_unified(
                                    f"🎨 Playlist cover: AI artwork set for '{playlist_name}'"
                                )
                            else:
                                _cover_skipped += 1
                            break
                        logger.warning(
                            "Genre playlist cover not applied",
                            playlist=playlist_name,
                            reason=_cover.get("reason"),
                        )
                    else:
                        _cover_failed += 1
            except Exception as exc:
                _cover_failed += 1
                logger.warning("Genre playlist cover generation failed", error=str(exc))
        except Exception as exc:
            logger.warning("Genre playlist API sync failed", genre=genre, error=str(exc))

    if skipped_unchanged:
        logger.debug("Genre playlists unchanged", count=skipped_unchanged)

    if _cover_checked:
        log_unified(
            f"🎨 Genre playlist covers — {_cover_generated} applied, "
            f"{_cover_skipped} already present, {_cover_failed} failed "
            f"({_cover_checked} playlist(s) checked)"
        )
    elif _cover_enabled:
        log_unified(
            "🎨 Genre playlist covers — enabled, but no genre playlist reached "
            "the cover check this pass (nothing was synced)"
        )
    elif _cover_flag_off:
        try:
            from helpers.config_helpers import get_gemini_config

            _gem = get_gemini_config()
            _gem_ready = bool(_gem.get("enabled") and _gem.get("api_key"))
        except Exception:
            _gem_ready = False
        if _gem_ready:
            log_unified(
                "🎨 Genre playlist covers: OFF — tick 'AI covers for Top Genre "
                "playlists' in Config ▸ Playlists (adding the Gemini key alone "
                "does not enable them)"
            )

    # ── Clear playlists whose genre NO LONGER HAS ANY TRACKS ──────────────
    #
    # The pool loop above only visits genres that still have qualifying tracks.
    # An affected genre that lost ALL of them never reached it, so its
    # Navidrome playlist kept the removed tracks indefinitely — the reported
    # "tracks that have had genres removed are still on the playlist".
    #
    # These are synced DOWN TO EMPTY rather than deleted, and only when the
    # playlist already exists on the server (``create_if_missing=False``): the
    # genre may simply have dropped below the star floor for now, and an empty
    # playlist that is legitimately empty must not be conjured on a server that
    # never had one. A fitted playlist is swept by the global rebuild once the
    # pool stays below the delete threshold.
    if not prune_only:
        for _token in _empty_genre_keys:
            _empty_display = _display_genre(_token)
            _empty_name = _genre_playlist_name(_empty_display)
            if _empty_name.casefold() not in existing_playlists:
                logger.debug(
                    "Emptied genre has no playlist on the server — nothing to clear",
                    genre=_empty_display,
                )
                continue
            # PLAN-ONLY records the planned CLEAR (an empty list) and stops.
            if plan_only:
                if plan_out is not None:
                    plan_out[_empty_name] = []
                written += 1
                continue
            try:
                _empty_res = _sync_playlist_to_navidrome(
                    _empty_name,
                    [],
                    rows=[],
                    existing_playlist_id=existing_playlist_ids.get(
                        _empty_name.casefold()
                    ),
                    server_confirmed_exists=True,
                    # Never CREATE the playlist: only remove its entries from a
                    # playlist that is really there.
                    create_if_missing=False,
                )
                if _playlist_sync_succeeded(_empty_res):
                    written += 1
                    log_unified(
                        f"📄 Playlist: cleared '{_empty_name}' — no tracks carry "
                        f"'{_empty_display}' any more"
                    )
                else:
                    logger.warning(
                        "Genre playlist could not be cleared after its genre was "
                        "removed — Navidrome keeps its previous contents",
                        genre=_empty_display,
                        playlist=_empty_name,
                        failed_clients=(
                            _empty_res.get("failed")
                            if isinstance(_empty_res, dict) else None
                        ),
                    )
            except Exception as exc:
                logger.warning(
                    "Genre playlist clear failed",
                    genre=_empty_display, playlist=_empty_name, error=str(exc),
                )

    if delete_enabled and only_genres is None and cleanup_orphans:
        if pools:
            _cleanup_started = time.monotonic()
            try:
                _sweep_orphaned_genre_playlists_from_navidrome(keep_playlist_names)
            except Exception as exc:
                logger.warning("Genre playlist sweep failed", error=str(exc))
            finally:
                if timings is not None:
                    timings["orphan_cleanup"] = time.monotonic() - _cleanup_started

    return written


def prune_genre_playlists_for_deletion() -> None:
    """Delete genre playlists whose qualifying pool dropped below the delete threshold.

    GLOBAL operation. It is deliberately NOT run by an incremental artist/album
    finalise: one artist cannot prove an unrelated playlist is obsolete.
    """
    try:
        from services.popularity.scan_scope import global_playlists_deferred

        if global_playlists_deferred():
            return
        if not _genre_playlists_delete_enabled():
            return
        with _playlist_mutation_lock():
            _create_genre_top_track_playlists(prune_only=True, cleanup_orphans=True)
    except Exception as exc:
        logger.debug("Genre playlist prune failed", error=str(exc))


# ---------------------------------------------------------------------------
# Per-album star rating posting
# ---------------------------------------------------------------------------

def compute_artist_scores(
    artist: str,
    scan_scores: list[float],
    scanned_keys: set[tuple[str, str]] | None = None,
) -> list[float]:
    """Artist-wide score distribution = scan results so far + existing DB scores."""
    scanned_keys = scanned_keys or set()
    from services.catalog.album_classification_service import is_bonus_track_title

    artist_scores = [float(s) for s in scan_scores if float(s or 0) > 0]
    db_rows: list[tuple[str, float]] = []

    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "SELECT title, album, COALESCE(NULLIF(raw_score, 0), final_score) AS final_score FROM tracks "
                    "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                    "AND COALESCE(NULLIF(raw_score, 0), final_score) > 0"
                ),
                {"artist": artist},
            )
            for row in result.fetchall() or []:
                score_val = float(row_get(row, "raw_score") or row_get(row, "final_score") or 0)
                if not score_val:
                    continue
                t_title = str(row_get(row, "title") or "").strip()
                t_album = str(row_get(row, "album") or "").strip()
                if is_bonus_track_title(t_title):
                    continue
                r_key = (t_album.casefold(), _normalise_essential_title(t_title))
                if r_key in scanned_keys:
                    continue
                db_rows.append((t_album, score_val))
    except Exception as exc:
        logger.debug("Artist DB score fetch failed", artist=artist, error=str(exc))

    try:
        from services.popularity.popularity_math import reanchor_scores_to_album_relative
        db_scores = list(reanchor_scores_to_album_relative(db_rows))
    except Exception as exc:
        logger.debug("Artist DB score re-anchor failed", artist=artist, error=str(exc))
        db_scores = [float(s) for _alb, s in db_rows]

    return list(artist_scores) + db_scores


def _album_scaling_configured() -> bool:
    try:
        cfg = get_standout_config() or {}
        return isinstance(cfg.get("album_scaling"), dict) and bool(cfg.get("album_scaling"))
    except Exception:
        return False


def _log_scan_weights(
    artist: str,
    album: str,
    album_model: dict[str, Any],
    is_live_album: bool = False,
    *,
    detail: bool = False,
) -> None:
    try:
        from services.popularity.popularity_config import resolve_weights
        lf, lb, age = resolve_weights()
        rules, peak_min, solid_min = _live_album_scaling()
        era = str(album_model.get("era") or "?")
        reff = float(album_model.get("reff") or 0)
        era_rules = rules.get(era) or {}
        _emit = log_scan_detail if detail else log_unified
        _emit(
            f"⚖️ WEIGHTS: {str(artist or '').strip()} — {str(album or '').strip()} "
            f"| blend: LF={lf:.2f} LB={lb:.2f} Age={age:.2f} "
            f"| era={era} (R_eff={reff:.2f}, peak≥{peak_min:.2f}, solid≥{solid_min:.2f}) "
            f"| caps: catalog_top={float(era_rules.get('catalog_top_pct') or 0) * 100:.0f}%, "
            f"album_top_n={era_rules.get('album_top_n') or '—'}, "
            f"max_5★={era_rules.get('max_5star_slots') or '—'} "
            f"| penalty={'on' if album_model.get('penalty_applies') else 'off'}"
            + (
                f" (max_5★={album_model.get('max_5star_slots')}, "
                f"max_4★={album_model.get('max_4star_slots')})"
                if album_model.get("penalty_applies") else ""
            )
            + f" | source: {'config' if _album_scaling_configured() else 'defaults'}"
        )

        if is_live_album:
            lr = _live_album_rules()
            _emit(
                f"🎤 LIVE ALBUM: {str(artist or '').strip()} — {str(album or '').strip()} "
                f"| mode={lr['mode']} (artist-z driven) "
                f"| bands: 5★≥{float(lr['artist_z_star5']):.2f} 4★≥{float(lr['artist_z_star4']):.2f} "
                f"3★≥{float(lr['artist_z_star3']):.2f} 2★≥{float(lr['artist_z_star2']):.2f} "
                f"| album_z gate={float(lr['album_z_gate']):.2f}, promote_artist_z≥{float(lr['promote_artist_z_min']):.2f} "
                f"| caps: max={int(lr['max_stars'])}★, 5★ slots={int(lr['max_5star_slots'])}, 4★ slots={int(lr['max_4star_slots'])} "
                f"| source: {'config' if _live_album_scaling_configured() else 'defaults'}"
            )
    except Exception as exc:
        logger.debug("Weights log failed", artist=artist, album=album, error=str(exc))


def _apply_live_album_slot_caps(
    album_results: list[dict[str, Any]],
    artist: str,
    album: str,
) -> None:
    """Cap 5★ and 4★ counts on a live album."""
    rules = _live_album_rules()
    max5 = max(0, int(rules["max_5star_slots"]))
    max4 = max(0, int(rules["max_4star_slots"]))

    def _protected(track: dict[str, Any]) -> bool:
        return (
            bool(track.get("_lock_honoured"))
            or str(track.get("single_confidence") or "").strip().casefold() == "user"
            or int(track.get("_force_floor") or 0) >= 5
        )

    def _score(track: dict[str, Any]) -> float:
        return float(track.get("popularity_score") or track.get("final_score") or 0)

    # --- 5★ slots ---------------------------------------------------------
    protected5 = [t for t in album_results if int(t.get("stars") or 0) == 5 and _protected(t)]
    automatic5 = [t for t in album_results if int(t.get("stars") or 0) == 5 and not _protected(t)]
    automatic5.sort(key=_score, reverse=True)
    for track in automatic5[max(0, max5 - len(protected5)):]:
        track["stars"] = 4
        track["_era_5star"] = False
        logger.info(
            "Live album cap applied: 5★ → 4★",
            artist=artist, album=album, title=track.get("title"), cap=max5,
        )

    # --- 4★ slots ---------------------------------------------------------
    protected4 = [
        t for t in album_results
        if int(t.get("stars") or 0) == 4
        and (_protected(t) or int(t.get("_force_floor") or 0) >= 4)
    ]
    automatic4 = [
        t for t in album_results
        if int(t.get("stars") or 0) == 4
        and not (_protected(t) or int(t.get("_force_floor") or 0) >= 4)
    ]
    automatic4.sort(key=_score, reverse=True)
    for track in automatic4[max(0, max4 - len(protected4)):]:
        track["stars"] = 3
        logger.info(
            "Live album cap applied: 4★ → 3★",
            artist=artist, album=album, title=track.get("title"), cap=max4,
        )


def _apply_album_five_star_cap(
    album_results: list[dict[str, Any]],
    *,
    max_slots: int,
    artist: str = "",
    album: str = "",
    era: str = "",
) -> int:
    """Cap ALL 5★ tracks on a penalised album (not only era standouts).

    With the album star curve enabled, a track can reach 5★ from the curve base
    without ``_era_5star`` ever being set, so the ordinary era slot cap would
    skip it. This pass exists only for the minor-era penalty and caps every
    non-protected 5★ down to the penalty allowance. Tracks that already cleared
    the genuine standout path (``_era_5star``) are protected — they were capped
    by the ordinary era pass to the same ``max_slots``, so a real standout on a
    weak album still keeps 5★.
    """
    if max_slots < 0:
        return 0

    def _protected(track: dict[str, Any]) -> bool:
        return (
            bool(track.get("_lock_honoured"))
            or str(track.get("single_confidence") or "").strip().casefold() == "user"
            or int(track.get("_force_floor") or 0) >= 5
            or bool(track.get("_era_5star"))
        )

    def _score(track: dict[str, Any]) -> float:
        return float(track.get("popularity_score") or track.get("final_score") or 0)

    protected = [
        t for t in album_results
        if int(t.get("stars") or 0) == 5 and _protected(t)
    ]
    automatic = [
        t for t in album_results
        if int(t.get("stars") or 0) == 5 and not _protected(t)
    ]
    automatic.sort(key=_score, reverse=True)

    demoted = 0
    for track in automatic[max(0, int(max_slots) - len(protected)):]:
        track["stars"] = 4
        track["_era_5star"] = False
        demoted += 1
        logger.info(
            "Album era cap applied: 5★ → 4★",
            artist=artist, album=album, title=track.get("title"),
            era=era, cap=max_slots,
        )
    return demoted


def _apply_album_four_star_cap(
    album_results: list[dict[str, Any]],
    *,
    max_slots: int,
    artist: str = "",
    album: str = "",
    era: str = "",
) -> int:
    """Cap how many tracks on a penalised album may keep 4★.

    Used only for the album-level minor-era penalty (old album, large
    catalogue). Tracks that carry a real signal — a user lock, a user rating, a
    forced floor, or a dedicated-single floor — are protected; the rest are
    ranked by score and the excess drops to 3★. This deliberately runs AFTER
    the 5★ slot cap, so 5★ tracks demoted to 4★ are subject to the same limit.
    """
    if max_slots < 0:
        return 0

    def _protected(track: dict[str, Any]) -> bool:
        return (
            bool(track.get("_lock_honoured"))
            or str(track.get("single_confidence") or "").strip().casefold() == "user"
            or int(track.get("_force_floor") or 0) >= 4
            or bool(track.get("_dedicated_single_floor"))
        )

    def _score(track: dict[str, Any]) -> float:
        return float(track.get("popularity_score") or track.get("final_score") or 0)

    protected = [
        t for t in album_results
        if int(t.get("stars") or 0) == 4 and _protected(t)
    ]
    automatic = [
        t for t in album_results
        if int(t.get("stars") or 0) == 4 and not _protected(t)
    ]
    automatic.sort(key=_score, reverse=True)

    demoted = 0
    for track in automatic[max(0, int(max_slots) - len(protected)):]:
        track["stars"] = 3
        demoted += 1
        logger.info(
            "Album era cap applied: 4★ → 3★",
            artist=artist, album=album, title=track.get("title"),
            era=era, cap=max_slots,
        )
    return demoted


def _apply_short_track_star_cap(
    album_results: list[dict[str, Any]],
    *,
    durations: dict[str, float] | None = None,
    artist: str = "",
    album: str = "",
) -> int:
    """Clamp very short tracks to at most ``max_stars``."""
    try:
        from helpers.config_helpers import get_short_track_star_cap_config
        _cfg = get_short_track_star_cap_config()
    except Exception as exc:
        logger.debug("Short-track cap config read failed", error=str(exc))
        return 0

    if not _cfg.get("enabled"):
        return 0
    max_duration = float(_cfg.get("max_duration_seconds") or 0)
    max_stars = int(_cfg.get("max_stars") or 0)
    if max_duration <= 0 or max_stars < 1 or max_stars >= 5:
        return 0

    _durations = durations or {}
    capped = 0
    for track in album_results:
        if int(track.get("stars") or 0) <= max_stars:
            continue
        if _short_track_cap_is_protected(track):
            continue

        duration = _track_duration_seconds(track, _durations)
        if duration is None or duration >= max_duration:
            continue

        _previous = int(track.get("stars") or 0)
        track["stars"] = max_stars
        track["_era_5star"] = False
        _force = int(track.get("_force_floor") or 0)
        if _force > max_stars:
            track["_force_floor"] = max_stars
        capped += 1
        logger.info(
            "Short track cap applied",
            artist=artist, album=album, title=track.get("title"),
            duration_s=round(duration, 1), stars=f"{_previous}★ → {max_stars}★",
            max_duration_s=max_duration,
        )

    if capped:
        log_unified(
            f"⏱ SHORT TRACK CAP: {capped} track(s) under {max_duration:.0f}s "
            f"capped at {max_stars}★ — {str(album or '').strip()}"
        )
    return capped


def _short_track_cap_is_protected(track: dict[str, Any]) -> bool:
    """True when a track's rating is an explicit instruction, not a guess."""
    if bool(track.get("_lock_honoured")):
        return True
    # The artist-level 5★ lock is an explicit instruction ONLY where it actually
    # drove the rating. The COMPILATION branch ignores the lock entirely (its
    # tier comes from the artist catalogue / online rank), so for a compilation
    # track the flag says nothing and the cap must still apply. A studio track
    # rated under the lock stays protected.
    if bool(track.get("_global_5star_locked")) and not track.get("_compilation_rating_mode"):
        return True
    if bool(track.get("_dedicated_single_floor")):
        return True
    if str(track.get("single_confidence") or "").strip().casefold() == "user":
        return True
    if bool(track.get("is_favourite")) or bool(track.get("favourite")):
        return True
    return False


def _track_duration_seconds(
    track: dict[str, Any],
    durations: dict[str, float],
) -> float | None:
    """Best-effort track duration in seconds from the row or the DB lookup."""
    raw = track.get("duration")
    if raw in (None, ""):
        track_id = str(track.get("track_id") or "").strip()
        raw = durations.get(track_id) if track_id else None
    try:
        duration = float(raw or 0)
    except (TypeError, ValueError):
        return None
    if duration <= 0:
        return None
    if duration > 3600:
        duration = duration / 1000.0
    return duration if duration > 0 else None


def post_album_star_ratings(
    *,
    album_results: list[dict[str, Any]],
    artist: str,
    artist_scores: list[float],
    options: dict[str, Any],
    is_compilation: bool | None = None,
    is_va_compilation: bool = False,
    stars_reconciled: bool | None = None,
    provisional: bool = False,
) -> dict[str, Any]:
    """Assign, persist, log and sync star ratings for ONE album."""
    album = (
        str(
            album_results[0].get("album")
            or "Unknown"
        )
        if album_results
        else "Unknown"
    )

    _timings: dict[str, float] = {
        "ratings": 0.0,
        "persistence": 0.0,
        "file_tags": 0.0,
        "navidrome_ratings": 0.0,
        "total": 0.0,
    }
    _started = time.monotonic()
    _wrote_file_tag = False

    if not album_results:
        return {"star_ratings": 0, "navidrome_synced": 0}

    # ⭐ V2 OWNS THE STARS. If its config cannot be read (DB recovering during a
    # crash/resume), treat V2 as ENABLED rather than silently running V1 — the
    # fallback direction used to be "V1", which is how a resumed scan produced
    # V1 ratings.
    try:
        from helpers.config_helpers import get_rating_v2_config

        _v2_owns_stars = bool(get_rating_v2_config().get("enabled"))
    except Exception:
        _v2_owns_stars = True
    if _v2_owns_stars:
        log_scan_detail(
            f"[RATING] V2 owns ratings — skipping the V1 pass for '{artist} — {album}'"
        )
        return {"star_ratings": 0, "navidrome_synced": 0, "timings": dict(_timings)}

    if provisional:
        log_unified(
            f"[RATING_PASS_1] Provisional ratings for '{artist} — {album}' "
            "(reconciled at the artist boundary)"
        )
    elif stars_reconciled:
        log_unified(
            f"[RATING_PASS_2] Final reconciled ratings for '{artist} — {album}'"
        )

    # The release verdict is carried on the rows by the scan runner. A single
    # RELEASE (as opposed to an album track that was also issued as a single)
    # has no meaningful album distribution, so it is rated against the artist
    # catalogue and, when dedicated, floored at 4★.
    _release_type = str(
        album_results[0].get("detected_album_type")
        or album_results[0].get("album_type")
        or album_results[0].get("musicbrainz_albumtype")
        or album_results[0].get("spotify_album_type")
        or ""
    )
    _release_track_count = len([
        r for r in album_results if not bool(r.get("exclude_from_stats"))
    ]) or len(album_results)

    total_star_ratings = 0
    navidrome_synced = 0

    try:
        if is_compilation is None:
            is_compilation, is_va_compilation = _resolve_compilation_flags(
                album_results=album_results,
                artist=artist,
                album=album,
            )
        else:
            is_compilation = bool(is_compilation or is_va_compilation)

        if is_compilation:
            if not provisional:
                log_unified(
                    f"[COMPILATION] {artist} — {album}: rating each track on "
                    f"its resolved artist's catalogue"
                    + (" (VA)" if is_va_compilation else "")
                )
            else:
                logger.debug(
                    "Compilation detected — provisional pass",
                    artist=artist, album=album,
                )
        is_live_album = _detect_live_album(album_results)
        if is_live_album:
            _live_log = logger.debug if provisional else logger.info
            _live_log(
                "Live album detected — rating on artist-z",
                artist=artist, album=album, tracks=len(album_results),
            )

        album_scores = [
            float(r.get("popularity_score") or r.get("final_score") or 0)
            for r in album_results
            if float(r.get("popularity_score") or r.get("final_score") or 0) > 0
        ]

        if len(album_scores) >= 3:
            _eligible = [
                float(r.get("popularity_score") or r.get("final_score") or 0)
                for r in album_results
                if float(r.get("popularity_score") or r.get("final_score") or 0) > 0
                and not bool(r.get("exclude_from_stats"))
            ]
            if len(_eligible) >= 3:
                album_scores = _eligible

        album_lf_listeners = [float(r.get("lastfm_listeners") or 0) for r in album_results]
        album_lb_listens = [float(r.get("listenbrainz_listens") or 0) for r in album_results]

        if len(album_lf_listeners) >= 3 and len(album_lb_listens) >= 3:
            _elf = [float(r.get("lastfm_listeners") or 0) for r in album_results if not bool(r.get("exclude_from_stats"))]
            _elb = [float(r.get("listenbrainz_listens") or 0) for r in album_results if not bool(r.get("exclude_from_stats"))]
            if len(_elf) >= 3 and len(_elb) >= 3:
                album_lf_listeners = _elf
                album_lb_listens = _elb

        try:
            from services.catalog.album_classification_service import is_bonus_track_title
            scanned_titles = {str(r.get("title") or "").strip().lower() for r in album_results}
            with db_session() as session:
                rows = session.execute(
                    text("SELECT title, final_score FROM tracks "
                         "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist AND album = :album AND final_score > 0"),
                    {"artist": artist, "album": album},
                ).fetchall() or []

            db_album_scores = [
                float(row_get(row, "final_score") or 0)
                for row in rows
                if row_get(row, "final_score")
                and str(row_get(row, "title") or "").strip().lower() not in scanned_titles
                and not is_bonus_track_title(str(row_get(row, "title") or ""))
            ]
            album_scores = list(album_scores) + list(db_album_scores)
        except Exception as exc:
            logger.debug("Album DB score merge failed", artist=artist, album=album, error=str(exc))

        # Load the artist's scored catalogue ONCE per resync/scan run. Both the
        # album model and the artist listen distribution read it, and doing
        # either query per album made a full-library preview O(albums x
        # catalogue) — the request outlived Gunicorn's timeout.
        _artist_key = str(artist or "").casefold()
        _catalogue_cache = options.setdefault("_artist_catalogue_cache", {})
        if _artist_key in _catalogue_cache:
            _artist_catalogue_rows = _catalogue_cache[_artist_key]
        else:
            try:
                _artist_catalogue_rows = _load_artist_catalogue_rows(artist)
            except Exception as exc:
                logger.debug(
                    "Artist catalogue load failed", artist=artist, error=str(exc)
                )
                _artist_catalogue_rows = []
            _catalogue_cache[_artist_key] = _artist_catalogue_rows

        album_model: dict[str, Any] = {}
        try:
            _model_cache = options.setdefault("_album_model_cache", {})
            _model_key = (
                str(artist or "").casefold(),
                str(album or "").casefold(),
                tuple(sorted(
                    str(r.get("track_id") or "") for r in album_results
                )),
            )
            if _model_key in _model_cache:
                album_model = _model_cache[_model_key]
            else:
                album_model = _build_album_model(
                    artist,
                    album_results,
                    artist_scores,
                    catalogue_rows=_artist_catalogue_rows,
                )
                _model_cache[_model_key] = album_model
            if album_model.get("has_benchmark"):
                _era_log = logger.debug if provisional else logger.info
                _era_log(
                    "Album era mapped",
                    artist=artist, album=album, era=album_model.get("era"),
                    m_peak=float(album_model.get("m_peak") or 0),
                    album_median=float(album_model.get("album_median") or 0),
                    reff=float(album_model.get("reff") or 0),
                    benchmark_source=album_model.get("benchmark_source"),
                )
        except Exception as exc:
            logger.debug("Album model build failed", artist=artist, album=album, error=str(exc))

        _log_scan_weights(
            artist, album, album_model,
            is_live_album=is_live_album,
            detail=provisional,
        )

        compilation_track_artist_scores: dict[str, list[float]] = {}
        compilation_raw_scores: list[float] = []
        if is_compilation:
            # The provisional pass and the artist-boundary reconcile pass rate
            # the same album. Reuse the per-track-artist catalogue evidence so
            # the second pass does not repeat DB/online catalogue lookups.
            _comp_cache = options.setdefault("_compilation_artist_scores_cache", {})
            _comp_key = (
                str(album or "").casefold(),
                tuple(sorted(
                    str(r.get("track_id") or "") for r in album_results
                )),
            )
            if _comp_key in _comp_cache:
                compilation_track_artist_scores = _comp_cache[_comp_key]
            else:
                compilation_track_artist_scores = _build_compilation_track_artist_scores(
                    album_results, exclude_album=album
                )
                _comp_cache[_comp_key] = compilation_track_artist_scores
            compilation_raw_scores = [
                float(r.get("_raw_combined") or 0)
                for r in album_results
                if float(r.get("_raw_combined") or 0) > 0
            ]

        _stored_stars: dict[str, int] = {}
        _stored_paths: dict[str, str] = {}
        _stored_durations: dict[str, float] = {}
        # Tracks whose stored stars are PROVISIONAL (``stars_reconciled`` is
        # explicitly FALSE). The provisional pass persists stars without
        # writing the file tag or syncing Navidrome, so on the reconcile pass
        # these rows must count as "needs writing" even when the star value
        # did not move — otherwise an unchanged rating never leaves the DB.
        # NULL counts as reconciled (rows that predate the column).
        _stored_unreconciled: set[str] = set()
        try:
            _album_ids = [
                str(t.get("track_id") or "").strip()
                for t in album_results
                if str(t.get("track_id") or "").strip()
            ]
            if _album_ids:
                with db_session() as _sess:
                    _rows = _sess.execute(
                        text(
                            "SELECT id, COALESCE(stars, star_rating, 0) AS stars, stars_reconciled, file_path, duration "
                            "FROM tracks WHERE CAST(id AS TEXT) IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": _album_ids},
                    ).fetchall() or []
                for _r in _rows:
                    _m = _r._mapping
                    _stored_stars[str(_m.get("id"))] = int(_m.get("stars") or 0)
                    if _m.get("stars_reconciled") is False:
                        _stored_unreconciled.add(str(_m.get("id")))
                    _p = str(_m.get("file_path") or "").strip()
                    if _p:
                        _stored_paths[str(_m.get("id"))] = _p
                    try:
                        _d = float(_m.get("duration") or 0)
                    except (TypeError, ValueError):
                        _d = 0.0
                    if _d > 0:
                        _stored_durations[str(_m.get("id"))] = _d
        except Exception as exc:
            logger.debug("Album rating/path batch load failed", artist=artist, album=album, error=str(exc))

        try:
            from helpers.config_helpers import get_tagging_config
            _skip_unchanged = bool(get_tagging_config().get("skip_unchanged_ratings", True))
        except Exception:
            _skip_unchanged = True

        # ⭐ Resync overrides. ``None`` keeps scan behaviour untouched; a
        # resync run sets these explicitly so re-rating from stored data can
        # honour its own config (write tags / sync Navidrome) without a scan.
        _write_tags_enabled = options.get("write_file_tags")
        _write_tags_enabled = True if _write_tags_enabled is None else bool(_write_tags_enabled)
        # A resync PREVIEW must write nothing at all. The resync service rates a
        # copy of each album, but without this guard ``post_album_star_ratings``
        # still persisted the computed stars to the database (the copy shares
        # track ids), so "Preview only" was not actually read-only.
        _dry_run = bool(options.get("_dry_run"))
        if _dry_run:
            _write_tags_enabled = False
        # Rating Engine V2 owns the final star/file/Navidrome write at the scan
        # boundary. V1 may still stage intermediate DB stars, but it must not
        # retag files or push ratings that V2 will immediately replace.
        _v2_engine_owns_ratings = False
        try:
            from helpers.config_helpers import get_rating_v2_config

            _v2_engine_owns_ratings = bool(get_rating_v2_config().get("enabled"))
        except Exception:
            # Fail closed: an unreadable config must not let V1 retag files.
            _v2_engine_owns_ratings = True
        if _v2_engine_owns_ratings:
            _write_tags_enabled = False

        _artist_listen_distribution = [
            float(result.get("lastfm_listeners") or 0)
            for result in album_results
            if float(result.get("lastfm_listeners") or 0) > 0
        ]
        try:
            _scanned_listener_keys = {
                (
                    str(result.get("album") or "").strip().casefold(),
                    _normalise_essential_title(str(result.get("title") or "")),
                )
                for result in album_results
            }
            # Reuse the artist catalogue loaded above instead of a second
            # artist-wide query per album.
            for _row in _artist_catalogue_rows:
                row_key = (
                    str(_row.get("album") or "").strip().casefold(),
                    _normalise_essential_title(str(_row.get("title") or "")),
                )
                if row_key in _scanned_listener_keys:
                    continue
                listeners = float(_row.get("lastfm_listeners") or 0)
                if listeners > 0:
                    _artist_listen_distribution.append(listeners)
        except Exception as exc:
            logger.debug("Artist listen distribution failed", artist=artist, error=str(exc))

        # Pre-resolve album-wide configs once to avoid per-track re-reads in _assign_stars
        _thresholds = _live_star_thresholds()
        try:
            from services.popularity.popularity_config import get_single_organic_floor
            _organic_floor: tuple[float, float] | None = get_single_organic_floor()
        except Exception:
            _organic_floor = (45.0, 1000.0)

        try:
            from services.popularity.popularity_config import get_artist_force_star_percentiles
            _force_star_pcts: tuple[float, float] | None = get_artist_force_star_percentiles()
        except Exception:
            _force_star_pcts = None

        # Album curve ranks on the ABSOLUTE log score (monotonic in audience),
        # never on the re-mapped popularity_score. See _curve_metric.
        _curve_rules = _album_curve_rules()
        _curve_pool = [
            _curve_metric(r)
            for r in album_results
            if not bool(r.get("exclude_from_stats"))
        ]
        _curve_pool = [v for v in _curve_pool if v > 0]
        # Sorted once here so the per-track percentile can bisect it.
        _curve_pool = _SortedPool(sorted(_curve_pool))

        # ⚠️ COMPUTED ONCE PER ALBUM, not once per track.
        #
        # ``_assign_stars`` used to rebuild this inside its per-track curve
        # block: a list comprehension over the WHOLE artist catalogue, for every
        # track, so a 12-track album with a 600-track catalogue made 7,200 calls
        # to ``_curve_metric`` (each doing a lazy import + a log10) to produce an
        # identical list 12 times. ``artist_scores`` is constant for the album,
        # and the curve block is gated on ``not is_compilation``, so the
        # compilation branch that swaps in per-track catalogues never reaches it.
        #
        # Hoisting is behaviour-identical: ``_album_curve_star`` only uses this
        # through an ordinal percentile, and the transform is monotonic.
        #
        # Wrapped in ``_SortedPool`` so the per-track percentile can bisect it
        # instead of re-filtering and re-sorting the catalogue for every track.
        _curve_artist_pool = _SortedPool(
            sorted(
                _curve_metric({"lastfm_listeners": v}, fallback=v)
                for v in (artist_scores or [])
            )
        )

        _comp_online_rules: dict[str, Any] | None = None
        if is_compilation:
            try:
                from helpers.config_helpers import get_compilation_online_catalogue_config
                _comp_online_rules = get_compilation_online_catalogue_config()
            except Exception:
                _comp_online_rules = {}

        _comp_ladder_rules: dict[str, Any] | None = None
        if is_compilation:
            try:
                from helpers.config_helpers import get_compilation_ladder_config
                _comp_ladder_rules = get_compilation_ladder_config()
            except Exception:
                _comp_ladder_rules = {}

        # 1. Assign star ratings in memory
        _ratings_started = time.monotonic()
        _lb_unusable_ids, _lb_cohort_scores = _lb_unusable_cohort(album_results)
        for track in album_results:
            if track.get("_context_only"):
                # Stored sibling from a track-scoped scan: it shapes the album
                # distribution above but is not rated or written.
                continue
            try:
                if is_compilation:
                    _credited_artist = _compilation_track_artist(track)
                    _rating_artist_scores = compilation_track_artist_scores.get(
                        _credited_artist.casefold(), []
                    )
                    track["_rating_artist"] = _credited_artist
                    track["_rating_catalogue_size"] = len(_rating_artist_scores)
                else:
                    _rating_artist_scores = artist_scores

                stars = _assign_stars(
                    track,
                    album_scores,
                    _rating_artist_scores,
                    album_lf_listeners,
                    album_lb_listens,
                    popularity_only=bool(options.get("popularity_only")),
                    album_model=album_model,
                    is_compilation=is_compilation,
                    artist_listen_distribution=_artist_listen_distribution,
                    is_va_compilation=bool(is_va_compilation),
                    is_live_album=is_live_album,
                    source_unusable=(
                        str(track.get("track_id") or "").strip() in _lb_unusable_ids
                    ),
                    cohort_scores=_lb_cohort_scores,
                    compilation_raw_scores=compilation_raw_scores,
                    thresholds=_thresholds,
                    organic_floor=_organic_floor,
                    force_star_percentiles=_force_star_pcts,
                    compilation_online_rules=_comp_online_rules,
                    album_curve_rules=_curve_rules,
                    album_curve_pool=_curve_pool,
                    album_curve_artist_pool=_curve_artist_pool,
                    compilation_ladder_rules=_comp_ladder_rules,
                    release_type=_release_type,
                    release_track_count=_release_track_count,
                )
            except Exception as exc:
                track_id = str(track.get("track_id") or "").strip()
                fallback_stars = int(_stored_stars.get(track_id, 0))
                if fallback_stars < 1:
                    fallback_stars = 1
                logger.warning(
                    "Star assignment failed — falling back to stored rating",
                    artist=artist, album=album, title=track.get("title"),
                    fallback_stars=fallback_stars, error=str(exc),
                )
                stars = fallback_stars

            track["stars"] = stars
            total_star_ratings += 1

        # 2. Enforce slot caps before persistence
        if is_live_album and not is_compilation:
            _apply_live_album_slot_caps(album_results, artist, album)
        elif album_model.get("has_benchmark") and not is_compilation:
            _rules, _, _ = _live_album_scaling()
            configured_slots = album_model.get("max_5star_slots")
            if configured_slots is None:
                configured_slots = _rules["peak"]["max_5star_slots"]
            max_slots = max(0, int(configured_slots))
            _penalty_active = album_model.get("max_4star_slots") is not None

            protected_five_star_tracks = [
                track for track in album_results
                if (
                    int(track.get("stars") or 0) == 5
                    and (
                        bool(track.get("_lock_honoured"))
                        or str(track.get("single_confidence") or "").strip().casefold() == "user"
                        or int(track.get("_force_floor") or 0) == 5
                        # Genuine standouts are exempt from the album penalty.
                        or (_penalty_active and bool(track.get("_era_5star")))
                    )
                )
            ]
            protected_track_ids = {id(track) for track in protected_five_star_tracks}

            automatic_five_star_tracks = [
                track for track in album_results
                if (
                    int(track.get("stars") or 0) == 5
                    and bool(track.get("_era_5star"))
                    and id(track) not in protected_track_ids
                )
            ]
            automatic_five_star_tracks.sort(
                key=lambda track: (
                    float(
                        track.get("_computed_album_z")
                        if track.get("_computed_album_z") is not None
                        else _compute_album_z(
                            float(track.get("popularity_score") or track.get("final_score") or 0),
                            album_scores,
                        )[0]
                    ),
                    float(track.get("popularity_score") or track.get("final_score") or 0),
                ),
                reverse=True,
            )

            automatic_slots = max(0, max_slots - len(protected_five_star_tracks))
            for track in automatic_five_star_tracks[automatic_slots:]:
                track["stars"] = 4
                track["_era_5star"] = False
                logger.info(
                    "Era slot cap applied: 5★ → 4★",
                    artist=artist, album=album,
                    title=track.get("title"), cap=max_slots,
                    protected=len(protected_five_star_tracks),
                )

            # Album-level minor-era penalty: a mature, weak album on a large
            # catalogue also gives up 5★ and 4★ slots. The 5★ pass catches
            # curve-earned fives the ordinary era cap skips; the 4★ pass then
            # counts any 5★ demoted above.
            _configured4 = album_model.get("max_4star_slots")
            if _penalty_active:
                _apply_album_five_star_cap(
                    album_results,
                    max_slots=max(0, int(album_model.get("max_5star_slots") or 0)),
                    artist=artist,
                    album=album,
                    era=str(album_model.get("era") or ""),
                )
                _apply_album_four_star_cap(
                    album_results,
                    max_slots=max(0, int(_configured4 or 0)),
                    artist=artist,
                    album=album,
                    era=str(album_model.get("era") or ""),
                )

        # 2.9 Clamp very short tracks (skits / interludes / jokes).
        _apply_short_track_star_cap(
            album_results,
            durations=_stored_durations,
            artist=artist,
            album=album,
        )

        def _needs_external_write(track_id: str, stars: int) -> bool:
            """Must this rating be written to the FILE and to Navidrome?

            True when the value changed, or when this is the RECONCILE pass and
            the stored row is still provisional (its earlier write deliberately
            skipped the file + Navidrome, so this pass owes them).
            """
            if stars != _stored_stars.get(track_id, 0):
                return True
            return stars_reconciled is True and track_id in _stored_unreconciled

        _timings["ratings"] = time.monotonic() - _ratings_started

        # 3. Persist calculated and capped ratings (batched with per-row fallback)
        _persist_started = time.monotonic()
        _ratings_changed = False
        _persist_failures = 0
        _batch_params: list[dict[str, Any]] = []
        for track in album_results:
            if track.get("_context_only"):
                continue
            track_id = str(track.get("track_id") or "").strip()
            stars = int(track.get("stars") or 0)
            if not track_id or stars < 1:
                continue
            if stars == _stored_stars.get(track_id, 0) and not (
                stars_reconciled is True and track_id in _stored_unreconciled
            ):
                # Unchanged, and nothing to promote from provisional to
                # reconciled. A provisional pass never downgrades an already
                # reconciled row whose stars did not move.
                continue
            if stars != _stored_stars.get(track_id, 0):
                _ratings_changed = True
            param: dict[str, Any] = {"stars": stars, "tid": track_id}
            if stars_reconciled is not None:
                param["rec"] = bool(stars_reconciled)
            _batch_params.append(param)

        if _batch_params and not _dry_run:
            _sets_sql = "stars = :stars" + (", stars_reconciled = :rec" if stars_reconciled is not None else "")
            _update_stmt = text(f"UPDATE tracks SET {_sets_sql} WHERE CAST(id AS TEXT) = :tid")
            try:
                with db_session() as session:
                    session.execute(_update_stmt, _batch_params)
            except Exception as batch_exc:
                logger.debug("Batch rating persist failed, falling back to per-row savepoints", error=str(batch_exc))
                with db_session() as session:
                    for param in _batch_params:
                        nested = session.begin_nested()
                        try:
                            session.execute(_update_stmt, param)
                            if nested.is_active:
                                nested.commit()
                        except Exception as exc:
                            _persist_failures += 1
                            logger.warning(
                                "Rating persist failed", track_id=param["tid"],
                                artist=artist, album=album, error=str(exc),
                            )
                            try:
                                nested.rollback()
                            except Exception as rollback_exc:
                                logger.debug("Rating persist rollback failed", track_id=param["tid"], error=str(rollback_exc))

        if _persist_failures:
            logger.warning(
                "Some ratings could not be persisted",
                artist=artist, album=album, failures=_persist_failures,
            )

        if _ratings_changed:
            invalidate_genre_playlist_rows()

        _timings["persistence"] = time.monotonic() - _persist_started

        # 4. Apply the favourite floor to the newly persisted ratings
        if not _dry_run:
            try:
                from services.favourites_service import apply_favourite_rating_floor
                _floored = apply_favourite_rating_floor(artist, album)
                if _floored:
                    invalidate_genre_playlist_rows()
                    log_unified(f"♥ {_floored} hearted track(s) raised to the favourite rating floor")
            except Exception as _floor_err:
                logger.debug("Favourite rating floor skipped", artist=artist, album=album, error=str(_floor_err))

        # 5. Reload authoritative final ratings into memory in one query batch
        _track_by_id = {
            str(track.get("track_id") or "").strip(): track
            for track in album_results
            if str(track.get("track_id") or "").strip()
        }
        if _track_by_id and not _dry_run:
            try:
                with db_session() as session:
                    _final_rows = session.execute(
                        text(
                            "SELECT id, COALESCE(stars, star_rating, 0) AS stars FROM tracks "
                            "WHERE CAST(id AS TEXT) IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": list(_track_by_id)},
                    ).fetchall() or []
                for row in _final_rows:
                    mapping = row._mapping
                    tid = str(mapping.get("id") or "").strip()
                    final_stars = max(1, min(int(mapping.get("stars") or 1), 5))
                    if tid in _track_by_id:
                        _track_by_id[tid]["stars"] = final_stars
            except Exception as _reload_err:
                logger.warning(
                    "Final rating reload failed — in-memory values may differ from DB",
                    artist=artist, album=album, error=str(_reload_err),
                )

        # 6. Write file tags and log progress using final values
        _file_tags_started = time.monotonic()
        for track in album_results:
            if track.get("_context_only"):
                continue
            stars = int(track.get("stars") or 0)
            if stars < 1:
                continue

            track_id = str(track.get("track_id") or "").strip()
            _track_score = float(track.get("popularity_score") or track.get("final_score") or 0)
            _final_score = float(track.get("final_score") or _track_score or 0)

            if track.get("_computed_album_z") is not None and track.get("_computed_artist_z") is not None:
                _album_z = float(track["_computed_album_z"])
                _artist_z = float(track["_computed_artist_z"])
            elif is_compilation:
                _rating_scores_for_log = compilation_track_artist_scores.get(
                    _compilation_track_artist(track).casefold(), []
                )
                _album_z = _compute_artist_z(_track_score, _rating_scores_for_log)[0]
                _artist_z = _album_z
            else:
                _album_z = _compute_album_z(_track_score, album_scores)[0]
                _artist_z = _compute_artist_z(_track_score, artist_scores)[0]

            _src_names: list[str] = []
            try:
                _src_raw = track.get("single_sources") or ""
                if isinstance(_src_raw, str):
                    _src_parsed = json.loads(_src_raw) if _src_raw.strip() else []
                else:
                    _src_parsed = _src_raw
                _src_names = [
                    str(s.get("source") or "").replace("_", " ")
                    for s in (_src_parsed or [])
                    if isinstance(s, dict) and bool(s.get("matched"))
                ]
            except Exception as source_exc:
                logger.debug("single_sources parse failed for log line", track_id=track_id, error=str(source_exc))

            _src_part = f", matched=[{', '.join(_src_names)}]" if _src_names else ""
            _live_part = ""
            if track.get("_live_reason"):
                _live_part = f", live={track.get('_live_reason')}"

            if is_compilation:
                _credited_artist_for_log = _compilation_track_artist(track) or artist
                _catalogue_n = int(track.get("_rating_catalogue_size") or 0)
                _rating_mode = str(track.get("_compilation_rating_mode") or "unknown")
                if _rating_mode == "track_artist_online_catalogue":
                    _rank = int(track.get("_compilation_online_rank") or 0)
                    _total = int(track.get("_compilation_online_total") or 0)
                    _pct = float(track.get("_compilation_online_percentile") or 0.0)
                    _comparison_part = (
                        f"track_artist={_credited_artist_for_log}, "
                        f"online_rank=#{_rank}/{_total} (top {_pct * 100:.0f}%), "
                        f"mode={_rating_mode}"
                    )
                else:
                    _comparison_part = (
                        f"track_artist={_credited_artist_for_log}, "
                        f"catalogue_z={_artist_z:.2f}, catalogue_n={_catalogue_n}, "
                        f"mode={_rating_mode}"
                    )
            else:
                _comparison_part = f"album_z={_album_z:.2f}, artist_z={_artist_z:.2f}"

            if not provisional:
                log_unified(
                    f"[TRACK_RESULT] {artist} - {track.get('title')} → {stars}★ "
                    f"(final_score={_final_score:.1f}, {_comparison_part}, "
                    f"single={track.get('is_single')}/{track.get('single_confidence')}"
                    + (f", era={album_model.get('era')}/R={float(album_model.get('reff') or 0):.2f}" if album_model.get("has_benchmark") else "")
                    + _live_part
                    + f"{_src_part})"
                )

            if not track_id:
                continue

            _rating_changed = _needs_external_write(track_id, stars)
            # Provisional ratings are reconciled at the artist boundary; the
            # reconcile pass writes the file tag (including ratings that did
            # not move but were stored provisionally), so skip it here.
            if not provisional and not (_skip_unchanged and not _rating_changed) and _write_tags_enabled:
                try:
                    from services.metadata.tag_file_service import (
                        _resolve_music_file_path,
                        write_rating_to_file,
                    )
                    _path = _stored_paths.get(track_id) or ""
                    _absolute_path = _resolve_music_file_path(_path) if _path else None
                    if _absolute_path:
                        if write_rating_to_file(_absolute_path, stars):
                            _wrote_file_tag = True
                except Exception as tag_exc:
                    logger.debug("Rating tag write failed", track_id=track_id, error=str(tag_exc))

        _timings["file_tags"] = time.monotonic() - _file_tags_started
        if _wrote_file_tag:
            # Coalesced: many ratings in one scan mean ONE rescan request at the
            # scan boundary, not one per file.
            try:
                from services.scanning.navidrome_rescan_service import mark_rescan_required

                mark_rescan_required("scan rating tags")
            except Exception as rescan_exc:
                logger.debug("Navidrome rescan mark failed", error=str(rescan_exc))

        try:
            star_counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
            for t in album_results:
                s = int(t.get("stars") or 0)
                if 1 <= s <= 5:
                    star_counts[s] += 1

            _pop_only = bool(options.get("popularity_only"))
            singles_detected = [] if _pop_only else [t for t in album_results if t.get("is_single")]

            if provisional:
                log_unified(
                    f"[RATINGS] Provisional ratings for '{album}' "
                    f"(reconciled at the artist boundary): "
                    + " | ".join(f"{k}★: {v}" for k, v in sorted(star_counts.items(), reverse=True) if v)
                )
            else:
                if _pop_only:
                    log_unified(f"Singles Detection - skipped (popularity only) in '{album}'")
                else:
                    log_unified(
                        f"Singles Detection - Detected {len(singles_detected)} single(s) in '{album}'"
                    )

                rows: list[dict[str, Any]] = []
                for t in album_results:
                    if t.get("_context_only"):
                        continue
                    t_stars = int(t.get("stars") or 0)
                    t_conf = str(t.get("single_confidence") or "low").lower()
                    t_title = str(t.get("title") or "Unknown").strip()
                    t_score = float(t.get("popularity_score") or t.get("final_score") or 0)
                    t_final = float(t.get("final_score") or t_score or 0)

                    if t.get("_computed_album_z") is not None:
                        album_z = float(t["_computed_album_z"])
                    elif is_compilation:
                        _ref_scores_for_row = compilation_track_artist_scores.get(
                            _compilation_track_artist(t).casefold(), []
                        )
                        album_z, _ = _compute_artist_z(t_score, _ref_scores_for_row)
                    else:
                        album_z, _ = _compute_album_z(t_score, album_scores)

                    note = ""
                    try:
                        sources = t.get("single_sources") or ""
                        if isinstance(sources, str):
                            parsed = json.loads(sources) if sources.strip() else []
                        else:
                            parsed = sources
                        if isinstance(parsed, list) and parsed:
                            matched_sources = [
                                str(s.get("source") or "") for s in parsed
                                if isinstance(s, dict) and bool(s.get("matched"))
                            ]
                            if matched_sources:
                                note = " (" + ", ".join(s.replace("_", " ").title() for s in matched_sources[:2]) + ")"
                    except Exception as note_exc:
                        logger.debug("Summary note build failed", title=t_title, error=str(note_exc))

                    if not note and t_stars == 5 and t_conf == "low":
                        note = " (Standout)"

                    rows.append({
                        "stars": max(1, min(t_stars, 5)),
                        "title": t_title[:30],
                        "z": album_z,
                        "final": t_final,
                        "pop": t_score,
                        "lf": _fmt_count(t.get("lastfm_listeners")),
                        "conf": t_conf.upper() if t_conf in ("high", "medium") else "LOW",
                        "note": note,
                    })

                rows.sort(key=lambda r: (-r["stars"], -r["final"]))

                _header_suffix = " [LIVE]" if is_live_album else ""
                if is_compilation:
                    _header_suffix += " [COMPILATION: per-track-artist rating]"
                log_unified("=" * 88)
                log_unified(f"📊 SCAN RESULTS: {str(artist or '').strip()} — {str(album or '').strip()}{_header_suffix} ({len(album_results)} Tracks)")
                log_unified("=" * 88)
                _z_header = "CAT-Z" if is_compilation else "Z-SCORE"
                log_unified(
                    f"{'RATING':<7} {'TRACK TITLE':<30} {'FINAL':>6} {'POP':>6} "
                    f"{_z_header:>7} {'LF LISTENS':>10}  SINGLE CONF"
                )
                log_unified(
                    "FINAL = persisted final_score | POP = album-relative "
                    "popularity_score | CAT-Z/Z-SCORE = rating context"
                )
                log_unified("-" * 88)
                for r in rows:
                    star_str = "★" * r["stars"] + "☆" * (5 - r["stars"])
                    log_unified(
                        f"{star_str:<7} {r['title']:<30} {r['final']:>6.1f} "
                        f"{r['pop']:>6.1f} {r['z']:>+7.2f} {r['lf']:>10}  "
                        f"{r['conf']}{r['note']}"
                    )
                log_unified("-" * 88)
                log_unified(f"⭐ Distribution: 5★: {star_counts[5]} | 4★: {star_counts[4]} | 3★: {star_counts[3]} | 2★: {star_counts[2]} | 1★: {star_counts[1]}")
                log_unified("=" * 88)
        except Exception as log_exc:
            logger.debug("Album progress log failed", artist=artist, album=album, error=str(log_exc))

        if (
            options.get("sync_navidrome", True)
            and not provisional
            and not _v2_engine_owns_ratings
        ):
            _nav_sync_started = time.monotonic()
            _attempted = 0
            _synced = 0
            _stale = 0
            _deferred = 0
            _skipped = 0
            _sync_clients: list[Any] | None = None
            _consecutive_failures = 0

            for track in album_results:
                if track.get("_context_only"):
                    continue
                stars = track.get("stars", 0)
                if stars < 1:
                    continue
                track_id = str(track.get("track_id") or "")
                if track_id:
                    if _skip_unchanged and not _needs_external_write(track_id, int(stars)):
                        _skipped += 1
                        continue

                    if _sync_clients is None:
                        _sync_clients = _build_rating_sync_clients()
                        if not _sync_clients:
                            logger.warning(
                                "No Navidrome rating clients available — skipping rating sync",
                                artist=str(artist or "").strip(),
                            )
                            break

                    _attempted += 1
                    _rating_status = _sync_rating_to_navidrome(
                        track_id, stars, clients=_sync_clients
                    )
                    if _rating_status == "ok":
                        navidrome_synced += 1
                        _synced += 1
                        _consecutive_failures = 0
                        try:
                            from helpers.scan_log import SCAN_WARNINGS

                            SCAN_WARNINGS.recovered(
                                "navidrome.rating_sync",
                                "Navidrome rating sync recovered.",
                                artist=str(artist or "").strip(),
                            )
                        except Exception:
                            pass
                    elif _rating_status == "deferred":
                        # ⭐ THE IMPORT GATE SKIPPED THIS REQUEST — nothing was
                        # rejected and the server is healthy. Counting it as a
                        # failure aborted the artist with "Navidrome
                        # unreachable?" after three tracks whenever a Navidrome
                        # import overlapped the scan (the reported warning, with
                        # ``code=None message=None`` proving no error came back).
                        # Retryable next scan, so it is neither a failure nor
                        # evidence about the connection.
                        _deferred += 1
                        _consecutive_failures = 0
                        logger.debug(
                            "Navidrome rating deferred (import running) — will retry",
                            track_id=track_id, artist=str(artist or "").strip(),
                        )
                    elif _rating_status == "not_found":
                        # ⭐ STALE Navidrome song id (Subsonic code 70), NOT an
                        # outage and NOT a credential problem. Counting it as a
                        # failure aborted the whole artist after three tracks
                        # and reported "Navidrome unreachable?" for a healthy
                        # server. Skip it, keep the album's other tracks syncing,
                        # and let a Navidrome import re-adopt the id.
                        _stale += 1
                        _consecutive_failures = 0
                        logger.debug(
                            "Navidrome rating skipped — stale song id",
                            track_id=track_id, artist=str(artist or "").strip(),
                        )
                    else:
                        _consecutive_failures += 1
                        try:
                            from helpers.scan_log import SCAN_WARNINGS

                            SCAN_WARNINGS.warn(
                                "navidrome.rating_sync",
                                "Could not save ratings to the server.",
                                artist=str(artist or "").strip(),
                            )
                        except Exception:
                            pass
                        if _consecutive_failures >= 3:
                            logger.warning(
                                "Aborting Navidrome rating sync after consecutive failures — Navidrome unreachable?",
                                artist=str(artist or "").strip(), failures=_consecutive_failures,
                            )
                            break

            # ``deferred`` is excluded: the import gate skipped those requests,
            # so counting them as failures produced "N failed · check
            # credentials" for a healthy server whenever an import overlapped
            # the scan.
            _failed = _attempted - _synced - _stale - _deferred
            try:
                from helpers import scan_log as _scan_log

                _scan_log.log_event(
                    "ratings.updated",
                    f"🔗 Navidrome ratings: {_synced} synced · {_failed} failed · "
                    f"{_stale} stale id(s) · {_deferred} deferred (import running) · "
                    f"{_skipped} unchanged for '{artist}'.",
                    level="warn" if _failed else "info",
                    attempted=_attempted,
                    synced=_synced,
                    failed=_failed,
                    stale_ids=_stale,
                    deferred=_deferred,
                    unchanged=_skipped,
                )
            except Exception:
                if _skipped > 0:
                    log_unified(f"🔗 Navidrome: skipped {_skipped} unchanged rating(s) for '{artist}'")
                if _synced > 0:
                    log_unified(f"🔗 Navidrome: synced {_synced} rating(s) for '{artist}'")
            if _stale > 0:
                # Actionable and non-alarming: these ids are stale, not the
                # server. The import re-adopts them.
                log_unified(
                    f"🔗 Navidrome: {_stale} track(s) have stale song IDs — "
                    "re-run the Navidrome import scan to refresh them."
                )
            if _deferred > 0:
                # Not a fault: the import gate held these back deliberately.
                log_unified(
                    f"🔗 Navidrome: {_deferred} rating(s) deferred for '{artist}' "
                    "— a Navidrome import was running; they sync on the next scan."
                )
            if _failed > 0:
                logger.warning(
                    "Navidrome rating syncs failed — check credentials",
                    failed=_failed, attempted=_attempted, artist=str(artist or "").strip(),
                )
            _timings["navidrome_ratings"] = time.monotonic() - _nav_sync_started

    except Exception as exc:
        logger.error("Album finalisation failed", artist=artist, album=album, error=str(exc))
        log_unified(f"[FINALISE_STAGE] Album '{artist} - {album}' finalisation failed ({exc})")

    _timings["total"] = time.monotonic() - _started
    return {
        "star_ratings": total_star_ratings,
        "navidrome_synced": navidrome_synced,
        "timings": _timings,
    }


# ---------------------------------------------------------------------------
# Curated smart playlists (Decades, Hit Singles, Hidden Gems, New Releases,
# Covers, Acoustic, High Energy, Mood Mixes)
# ---------------------------------------------------------------------------

_CURATED_ROWS_SQL = """
    SELECT id, title, album, file_path, duration, artist, album_artist,
           year, release_year, originalyear,
           COALESCE(stars, star_rating, 0) AS stars,
           COALESCE(popularity, final_score, 0) AS popularity_score,
           COALESCE(final_score, popularity, 0) AS final_score,
           final_score AS raw_final_score,
           COALESCE(is_live, 0) AS is_live,
           COALESCE(exclude_from_stats, FALSE) AS exclude_from_stats,
           COALESCE(is_compilation, 0) AS is_compilation,
           COALESCE(is_single, FALSE) AS is_single,
           -- ⭐ THE V2 SINGLE VERDICT, alongside the legacy flag.
           --
           -- Hit Singles and Hidden Gems used ``is_single`` alone, which the V1
           -- detector wrote. Rating V2 classifies the same question more strictly
           -- (identity + campaign + timing) and stores the answer on the track.
           -- Reading both lets the curated lists use the V2 class while a row the
           -- V2 apply has not reached still falls back to the legacy flag instead
           -- of silently dropping out of the playlist.
           single_confidence_class,
           COALESCE(is_cover, 0) AS is_cover,
           -- ⭐ The COVER verdict's per-track provenance. Without it the covers
           -- playlist cannot tell a real cover (this recording) from an
           -- album-level "cover" genre tag (the release), which is how
           -- "This Is the New Shit" and "No Class" qualified.
           original_cover_artist,
           COALESCE(is_acoustic, 0) AS is_acoustic,
           COALESCE(lastfm_listeners, 0) AS lastfm_listeners,
           COALESCE(listenbrainz_listens, 0) AS listenbrainz_listens,
           COALESCE(danceability, 0) AS danceability,
           COALESCE(bpm, 0) AS bpm,
           loudness_lufs, musical_key,
           mood, genres, lastfm_tags, musicbrainz_genres, essentia_genres
    FROM tracks
    WHERE COALESCE(stars, star_rating, 0) >= :min_stars
      -- ⭐ ONE BASE ELIGIBILITY FOR EVERY CURATED LIST. Decades (and covers)
      -- used to skip the filters the genre builder applies, so live takes and
      -- excluded tracks reached them — the audit found them in the decade
      -- playlists. A null final_score is an unscanned row: it has not earned a
      -- slot and cannot be ranked, so it is not a candidate yet.
      AND COALESCE(is_live, 0) = 0
      AND COALESCE(exclude_from_stats, FALSE) = FALSE
      AND tracks.final_score IS NOT NULL
"""


def _fetch_curated_playlist_rows(min_stars: int = 4) -> list[dict[str, Any]] | None:
    """Rows at or above *min_stars*, or ``None`` when the query FAILED.

    ⭐ ``None`` and ``[]`` are different facts and the builders depend on it:
    ``[]`` means "the library genuinely has nothing to offer" (so a stale
    playlist may safely be cleared), while ``None`` means "we could not read the
    library" (so every playlist must be left ALONE). Returning ``[]`` for both
    made a transient database error indistinguishable from an empty pool, and
    the clear-on-empty path would then wipe every curated playlist.
    """
    try:
        with db_session() as session:
            result = session.execute(text(_CURATED_ROWS_SQL), {"min_stars": min_stars})
            rows = [dict(r._mapping) for r in result.fetchall() or []]
    except Exception as exc:
        logger.warning("Curated playlist row fetch failed", min_stars=min_stars, error=str(exc))
        return None

    if not rows:
        return []

    try:
        from helpers.config_helpers import get_excluded_playlist_artists
        excluded_artists = get_excluded_playlist_artists()
    except Exception:
        excluded_artists = set()

    filtered: list[dict[str, Any]] = []
    for r in rows:
        if _row_artist_is_excluded(r, excluded_artists):
            continue
        if is_christmas_track(
            title=str(r.get("title") or ""),
            album=str(r.get("album") or ""),
            genres=r.get("genres"),
        ):
            continue
        r["score"] = float(r.get("popularity_score") or 0)
        filtered.append(r)
    return filtered


def _version_class_rank(row: dict[str, Any]) -> int:
    """SPEC §24 version preference: studio first, then alternates."""
    value = str(row.get("version_class") or "").strip().upper()
    ranks = {
        "STUDIO": 0, "RADIO_EDIT": 1, "ACOUSTIC": 2, "LIVE": 3,
        "REMIX": 4, "DEMO": 5, "INSTRUMENTAL": 6, "BONUS": 7,
        "ALTERNATE_LANGUAGE": 8,
    }
    if value in ranks:
        return ranks[value]
    # Legacy rows have no stored version_class; fall back to the flags.
    if int(row.get("is_live") or 0):
        return 3
    if int(row.get("is_acoustic") or 0):
        return 2
    if int(row.get("is_remix") or 0):
        return 4
    return 0


def _version_preference_key(row: dict[str, Any]) -> tuple:
    """Prefer the CANONICAL release of the same track. Sorts BEFORE the score.

    ⚠️ REPORTED: "Wrong version: Faith (edited) is used. The original Faith has
    the same listener count, so prefer the unedited album version."

    ``"Faith (edited)"`` and ``"Faith"`` are ONE track to a listener. They share a
    listener count because Last.fm counts the recording, so no popularity tiebreak
    can separate them — ``(edited)`` won on title order. This key makes the choice
    explicit instead of accidental.

    Three separate signals, in order:
      1. not ``(edited)`` / ``(explicit)`` — a censored cut is never preferred;
      2. NOT a compilation — the album version is the original, the greatest-hits
         copy is a re-release (same rule the Essential Collection uses);
      3. a real score — a duplicate row that was never scanned reports 0 listeners,
         and a 0 must never win a tie against a measured value.

    ⚠️ ``title_had_cover_wording`` is NOT used: that column tracks whether the
    cover suffix was stripped, which is unrelated to an edited/explicit cut.
    """
    title = str(row.get("title") or "").casefold()
    edited = bool(_EDITED_VERSION_RE.search(title))
    return (
        1 if edited else 0,
        _version_class_rank(row),
        int(row.get("is_compilation") or 0),
        0 if float(row.get("lastfm_listeners") or 0) > 0
        or float(row.get("listenbrainz_listens") or 0) > 0 else 1,
    )


#: A censored / altered cut: "Faith (edited)", "Song (explicit)".
_EDITED_VERSION_RE = re.compile(r"\((?:edited|explicit|clean|uncensored)\)", re.IGNORECASE)


def _dedupe_curated_pool(
    tracks: list[dict[str, Any]],
    *,
    prefer_canonical: bool = False,
) -> list[dict[str, Any]]:
    """One row per (artist, title).

    ``prefer_canonical=True`` inserts ``_version_preference_key`` FIRST, so an
    edited or compilation copy of a track never wins over the album original. Off
    by default: the other curated playlists (acoustic, high-energy, …) keep their
    existing choice, and turning it on globally would change their contents
    without anyone asking.

    ⭐ THE KEY NORMALISES THE SUFFIX AWAY. ``_normalise_essential_title`` strips
    every ``(...)`` group, so "Faith (edited) (George Michael Cover)" and "Faith
    (George Michael Cover)" are ONE group — which is exactly why the two rows
    compete at all, and why the tiebreak has to be deliberate.
    """
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for t in tracks:
        artist_val = _essential_strip_guest_credit(
            str(t.get("artist") or t.get("album_artist") or "")
        )
        title_val = str(t.get("title") or "")
        key = (_normalise_artist_key(artist_val), _normalise_essential_title(title_val))
        grouped[key].append(t)

    def _tiebreak(item: dict[str, Any]) -> tuple:
        canonical = _version_preference_key(item) if prefer_canonical else ()
        return canonical + (
            int(item.get("is_live") or 0),
            int(item.get("is_compilation") or 0),
            -int(item.get("stars") or 0),
            -float(item.get("popularity_score") or item.get("score") or 0),
            str(item.get("title") or "").casefold(),
        )

    return [min(group, key=_tiebreak) for group in grouped.values()]


def _extract_track_year(row: dict[str, Any]) -> int | None:
    for col in ("originalyear", "release_year", "year"):
        raw = row.get(col)
        if raw is None:
            continue
        m = re.search(r"\b(19\d{2}|20\d{2})\b", str(raw))
        if m:
            yr = int(m.group(1))
            if 1900 <= yr <= 2100:
                return yr
    return None


def _sync_single_curated_playlist(
    playlist_name: str,
    pool: list[dict[str, Any]],
    *,
    max_tracks: int,
    cfg: dict[str, Any],
    clear_when_empty: bool = True,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    order_by_reach: bool = False,
    prefer_canonical: bool = False,
) -> bool:
    """Push ONE curated playlist so it matches *pool* exactly.

    ⭐⭐ AN EMPTY POOL MUST EMPTY THE PLAYLIST. Returning early here left the
    previous contents untouched, so a "Great Covers" playlist kept every track
    whose cover verdict had been removed — the reported "it adds tracks, but
    doesn't remove tracks that have had the cover detection removed" — whenever
    the remaining pool was empty. Syncing ``[]`` through the normal path removes
    every current entry and keeps the playlist (and its cover art) in place.

    ``clear_when_empty=False`` retains the old leave-it-alone behaviour for
    callers that cannot prove the empty pool is real.

    ⚠️ ``order_by_reach`` AND ``prefer_canonical`` ARE OPT-IN, AND ONLY THE COVERS
    PLAYLISTS SET THEM. This function is shared by EIGHT playlists (covers, covers
    by genre, acoustic, high-energy, and the rest); changing the shared ordering
    would silently reselect all of them.
    """
    winners = _dedupe_curated_pool(pool, prefer_canonical=prefer_canonical)
    if not winners:
        if not clear_when_empty:
            return False
        sync_res = _sync_playlist_to_navidrome(
            playlist_name,
            [],
            rows=[],
            create_if_missing=False,
            playlist_listing=playlist_listing,
        )
        if not _playlist_sync_succeeded(sync_res):
            return False
        if sync_res.get("updated"):
            log_unified(
                f"📄 Playlist: cleared '{playlist_name}' — no tracks qualify any more"
            )
        return True

    # ⭐⭐ STARS FIRST, THEN SCORE, THEN THE CAP — IN THAT ORDER.
    #
    # The pool is fetched with ``min_stars=3``, so 3-star and 4-star covers are
    # legitimately in it. That is correct: a 3-star cover with a high score
    # still belongs in a 150-track list when there are not 150 five-star ones.
    #
    # What was wrong is the ORDER these steps ran in: the artist cap was applied
    # to the whole pool before the slice, and `_ordered_playlist_rows` sorts
    # stars-first — so a 4-star row could only reach the file when fewer than
    # ``max_tracks`` 5-star covers existed, which the report shows is not the
    # case (160 eligible 5-star covers, 35 slots taken by 4-star).
    #
    # Sorting is already stars-first (``_playlist_order_key``), so the slice
    # below is the thing that guarantees "no track lower than 5★ is used while
    # 5★ tracks are still available". The cap is then applied to the SURVIVORS
    # so it can never displace a higher-star row.
    order_mode = _resolve_playlist_order_mode(cfg.get("playlist_order_mode"))
    max_per_artist = _resolve_max_per_artist(cfg)
    interleave_artists = bool(cfg.get("playlist_interleave_artists", True))

    if order_by_reach:
        # ⭐ COVERS ARE A CHART, SO THEY RANK ON REACH — the same rule the genre
        # Top Tracks builder uses.
        #
        # ⚠️ REPORTED: "the playlist's order has essentially no relationship to
        # listener counts or final scores (correlation about 0 for both), so it
        # looks shuffled", and "115 of the tracks are rated 5 stars, so tracks
        # were picked mainly for being the top-rated song on their album".
        #
        # Both were true of the old key, which sorted STARS first and then the
        # ALBUM-RELATIVE score. In a covers list spanning many artists that is the
        # wrong question: the score is a remap inside one release, so it says
        # nothing about whether a cover is famous. Reach (Last.fm listeners,
        # falling back to ListenBrainz) is the only cross-artist number available.
        #
        # ⚠️ REACH FIRST — including for compilation-only covers. Dedupe already
        # picked the album copy over its greatest-hits duplicate
        # (``prefer_canonical`` in ``_dedupe_curated_pool``); putting
        # ``is_compilation`` ahead of reach here pushed every distinct cover that
        # only exists on a compilation album below a far less popular album-only
        # one. It is now only a tie-breaker after reach and stars.
        ranked = sorted(
            winners,
            key=lambda r: (
                -_essential_reach(r),
                -int(r.get("stars") or 0),
                0 if int(r.get("is_compilation") or 0) == 0 else 1,
                str(r.get("title") or "").casefold(),
                str(r.get("id") or ""),
            ),
        )
        # ⭐ THE CAP WALKS DOWN THE RANKING, which is the reported requirement and
        # what makes a low cap workable here: covers are dominated by a few acts
        # (Metallica 26 of the 139 most popular, Apocalyptica 15), so each act's
        # slots go to its BIGGEST covers rather than to whichever survived.
        ranked = _apply_artist_cap(ranked, max_per_artist)
        ordered = ranked[:max_tracks] if max_tracks and max_tracks > 0 else ranked
        if interleave_artists:
            ordered = _interleave_artists(ordered)
        # ⚠️ ROTATE WITHIN A POPULARITY BAND, never across the whole list. The old
        # covers path passed no ``tier_key``, so ``_weekly_shuffle`` fell through
        # to a WHOLE-LIST shuffle — which on its own made the pushed order
        # unrelated to the ranking, whatever the sort key said.
        winners = _weekly_shuffle(
            ordered,
            playlist_key=playlist_name,
            scope="genre_top_tracks",
            tier_key=_genre_shuffle_band,
        )
    else:
        ordered = sorted(winners, key=lambda r: _playlist_order_key(r, order_mode))
        if max_tracks and max_tracks > 0:
            ordered = ordered[:max_tracks]
        # The cap runs AFTER the slice: a capped-out 4-star can no longer push a
        # 5-star cover out of the list.
        ordered = _apply_artist_cap(ordered, max_per_artist)
        if interleave_artists:
            ordered = _interleave_artists(ordered)
        winners = _weekly_shuffle(
            ordered, playlist_key=playlist_name, scope="genre_top_tracks"
        )

    song_ids = [str(r.get("id") or "").strip() for r in winners if str(r.get("id") or "").strip()]
    if not song_ids:
        return False

    sync_res = _sync_playlist_to_navidrome(
        playlist_name,
        song_ids,
        rows=winners,
        playlist_listing=playlist_listing,
    )
    if not _playlist_sync_succeeded(sync_res):
        return False
    if not sync_res.get("skipped"):
        log_scan_detail(f"[PLAYLIST] Synced '{playlist_name}' to Navidrome ({len(song_ids)} tracks)")
    return True


def _create_decade_playlists(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    only_decades: set[int] | None = None,
) -> int:
    if not bool(cfg.get("decade_playlists_enabled", False)):
        return 0
    template = str(cfg.get("decade_playlists_name_template") or "{decade}s - Top Tracks").strip()
    if "{decade}" not in template:
        template = "{decade}s - Top Tracks"
    min_tracks = max(5, int(cfg.get("decade_playlists_min_tracks", 50) or 50))
    max_tracks = max(10, int(cfg.get("decade_playlists_max_tracks", 200) or 200))

    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return 0

    pools: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        yr = _extract_track_year(r)
        if yr and 1950 <= yr <= 2099:
            decade = (yr // 10) * 10
            pools[decade].append(r)

    written = 0
    for decade in sorted(pools.keys()):
        if only_decades is not None and decade not in only_decades:
            continue
        deduped = _dedupe_curated_pool(pools[decade])
        if len(deduped) < min_tracks:
            continue
        pl_name = template.replace("{decade}", str(decade)).strip()
        if _sync_single_curated_playlist(
            pl_name,
            deduped,
            max_tracks=max_tracks,
            cfg=cfg,
            playlist_listing=playlist_listing,
        ):
            written += 1
    return written


def _verify_genre_playlist(
    *,
    genre: str,
    playlist_name: str,
    winners: list[dict[str, Any]],
    max_tracks: int | None,
    max_per_artist: int | None,
    eligible_pool_size: int,
    capped_pool_size: int | None = None,
    pool: list[dict[str, Any]] | None = None,
    min_stars: int = 0,
) -> list[str]:
    """Self-check a finished playlist against the contract it promises.

    ⭐ THE CHECKS THE COLLECTION ASKED FOR, RUN ON EVERY BUILD.

    Returns a list of human-readable problems — EMPTY means clean. This cannot
    fix anything (the fix belongs where the fault is); it reports, so a silent
    regression becomes a log line naming the playlist and the rule.

    ⚠️⚠️ THE FIRST VERSION OF THIS FUNCTION WAS WRONG ON ALL THREE CHECKS.

    It flagged 295 of 295 playlists, which is the signature of a broken meter
    rather than a broken library. Each fault, and why:

    1. ``GENRE_MISMATCH`` read ``row["genres"]`` — but the POOL ROWS do not
       carry a ``genres`` key at all, so every track read as "lacks its genre".
       The rows are built from the genre they were pooled by, so a track's
       membership is only meaningful if the row carries the genres it matched.
    2. ``SHORT_BY_TARGET`` compared the final length against the PRE-CAP pool
       size. The per-artist cap legitimately removes tracks, so "wrote 254 of an
       available 300" was the cap doing its job, reported as a fault every time.
    3. ``LOWER_STAR_USED`` compared the selected tiers against *each other* —
       "tier 4 chosen while tier 5 was still available" meant "this playlist has
       both 5★ and 4★ tracks", which is normal once the 5★ pool is exhausted.

    A check that fires on everything carries no information, so each one now
    measures something that can actually be wrong.
    """
    problems: list[str] = []

    ids = [str(r.get("id") or "") for r in winners if str(r.get("id") or "")]
    if len(ids) != len(set(ids)):
        problems.append(
            f"DUPLICATE_IDS: {len(ids) - len(set(ids))} repeated track id(s)"
        )

    # ⭐ A SHORTFALL IS ONLY A FAULT IF NOTHING LEGITIMATE EXPLAINS IT.
    #
    # The ceiling is what the pipeline could actually deliver: the pool AFTER
    # the per-artist cap, bounded by the target. Comparing against the pre-cap
    # pool reported the cap's own effect as a fault on every capped playlist.
    #
    # ``capped_pool_size`` defaults to the pre-cap pool, so a caller that does
    # not cap at all still gets an honest ceiling.
    if max_tracks:
        _deliverable = (
            capped_pool_size if capped_pool_size is not None
            else eligible_pool_size
        )
        _ceiling = min(max_tracks, _deliverable)
        if len(ids) < _ceiling:
            problems.append(
                f"SHORT_BY_TARGET: wrote {len(ids)} of a deliverable {_ceiling}"
            )

    if max_per_artist and max_per_artist > 0:
        per_artist: dict[str, int] = {}
        for row in winners:
            key = _cap_artist_key(row)
            per_artist[key] = per_artist.get(key, 0) + 1
        over = {k: v for k, v in per_artist.items() if v > max_per_artist}
        if over:
            problems.append(f"ARTIST_CAP_EXCEEDED: {over}")

    for row in winners:
        if bool(row.get("is_live")):
            problems.append(f"LIVE_TRACK: {row.get('title')!r}")
            break
    for row in winners:
        if bool(row.get("exclude_from_stats")):
            problems.append(f"EXCLUDED_TRACK: {row.get('title')!r}")
            break

    # ⭐ A TRACK BELOW THE CONFIGURED STAR FLOOR IS A FAULT, NOT A PREFERENCE.
    #
    # Reported: "Tracks rated only 3 star are showing in top genre playlists".
    # Nothing used to check membership against the floor — ``LOWER_STAR_USED``
    # compares tiers WITHIN the already-filtered pool, so a 3★ track admitted by
    # any route (a stale row cache, ``rows_override``, or a ``star_rating``
    # fallback) produced no log line at all. The builder now drops those rows;
    # this names any that still reach a playlist, so a regression is visible
    # instead of silent.
    if min_stars and min_stars > 1:
        for row in winners:
            if int(row.get("stars") or 0) < int(min_stars):
                problems.append(
                    f"BELOW_STAR_FLOOR: {row.get('title')!r} is "
                    f"{int(row.get('stars') or 0)}★, floor is {int(min_stars)}★"
                )
                break

    # ⭐ EVERY TRACK MUST CARRY THE PLAYLIST'S GENRE — checked against the
    # genres the POOL row recorded, not against a key it does not have.
    #
    # ⚠️ A CHRISTMAS POOL IS A COMPOSED NAME. A track whose genres are
    # ("Christmas", "Rock") pools into "Christmas Rock", but that composed string
    # never appears in its genres — so an exact match flagged every seasonal
    # playlist. Any component the pool was built from is acceptable.
    _wanted = _pool_genre_key(genre)
    _wanted_parts = [p for p in _wanted.split() if p and p != "christmas"]
    # ⭐ A ROLLUP ACCEPTS ANY SUBGENRE THAT FOLDS INTO IT.
    #
    # "Metal - Top Tracks" now holds "Metalcore" and "Nu Metal" tracks (that is
    # the point of a rollup), whose own genres never say "metal". An exact match
    # therefore flagged every non-leaf member as a mismatch — a check that fires
    # on correct data carries no information.
    #
    # The SAME applies to a "Christmas <root>" pool: it is a base-genre list too,
    # so "Christmas Metal" must accept a "Metalcore" seasonal track. The musical
    # part (the key minus a leading christmas marker) is what is compared, so a
    # leaf pool ("Metalcore", "Christmas Metalcore") still demands an exact match.
    _target_main = ""
    _is_rollup = False
    if _wanted:
        try:
            from services.playlists.main_genres import (
                classify_main_genre,
                normalize_main_genre_key,
            )

            _base_key = " ".join(_wanted_parts) or _wanted
            _base_main = classify_main_genre([_base_key])
            if _base_main:
                _target_main = normalize_main_genre_key(_base_main.get("id"))
            _is_rollup = bool(
                _target_main
                and normalize_main_genre_key(_base_key) == _target_main
            )
        except Exception:
            _target_main = ""
            _is_rollup = False
    if _wanted:
        for row in winners:
            _own = {_pool_genre_key(g) for g in (row.get("genres") or [])}
            if not _own:
                # The row records no genres at all: membership cannot be
                # verified, and "unverifiable" is not "wrong".
                continue
            if _wanted in _own:
                continue
            if _wanted_parts and any(p in _own for p in _wanted_parts):
                continue
            if _is_rollup and _target_main:
                # Membership of a ROLLUP is "SOME leaf genre maps to the rollup".
                # The rollup is built per LEAF (a Grunge track joins Rock via
                # "Grunge"), so re-classifying the track's WHOLE genre set can
                # decide a DIFFERENT root — a Grunge+Sludge-Metal track decides
                # Metal — and then wrongly reports its Rock membership as a
                # mismatch (reported for 'Would?', 'Dance, Dance', 'Electric Eye',
                # 'Poker Face', 'Casual'). Check each token the way the rollup was
                # built.
                _matches_rollup = False
                try:
                    from services.playlists.main_genres import (
                        classify_main_genre,
                        normalize_main_genre_key,
                    )

                    for _token in _own:
                        _leaf_main = classify_main_genre([_token])
                        if _leaf_main and normalize_main_genre_key(
                            _leaf_main.get("id")
                        ) == _target_main:
                            _matches_rollup = True
                            break
                except Exception:
                    _matches_rollup = False
                if _matches_rollup:
                    continue
            problems.append(
                f"GENRE_MISMATCH: {row.get('title')!r} lacks {genre!r}"
            )
            break

    # ⭐ A HIGHER STAR TIER MUST NOT BE LEFT OUT WHILE A LOWER ONE IS TAKEN.
    #
    # This compares the selection against the POOL it came from. Comparing the
    # selected tiers with each other says nothing: a playlist holding both 5★
    # and 4★ tracks is normal once every 5★ row has been taken.
    #
    # ⚠️ THE ARTIST CAP *IS* A LICENCE, opposite to what an earlier version
    # assumed. When one act has already contributed ``max_per_artist`` tracks, a
    # 5★ track of theirs that is left out is NOT a tier fault — the cap forced
    # it out and a lower-tier track from ANOTHER act must fill the slot. Counting
    # those cap-blocked rows as "a better tier was left unselected" flagged a
    # correctly capped playlist (reported repeatedly for Electronic / Alternative
    # Rock after a rebuild). Exclude rows whose artist is already at the cap;
    # a genuinely skippable better-tier track (artist not capped) still fires.
    if pool and winners:
        _selected_ids = set(ids)
        _cap_counts: dict[str, int] = {}
        if max_per_artist and max_per_artist > 0:
            for _row in winners:
                _artist_key = _cap_artist_key(_row)
                _cap_counts[_artist_key] = _cap_counts.get(_artist_key, 0) + 1

        def _cap_blocked(_row: dict[str, Any]) -> bool:
            if not (max_per_artist and max_per_artist > 0):
                return False
            return _cap_counts.get(_cap_artist_key(_row), 0) >= max_per_artist

        _leftover = [
            r for r in pool
            if str(r.get("id") or "") and str(r.get("id") or "") not in _selected_ids
            and not _cap_blocked(r)
        ]
        if _leftover:
            _selected_floor = min(
                (int(r.get("stars") or 0) for r in winners), default=0
            )
            _leftover_best = max(
                (int(r.get("stars") or 0) for r in _leftover), default=0
            )
            if _leftover_best > _selected_floor:
                problems.append(
                    f"LOWER_STAR_USED: tier {_selected_floor} selected while a "
                    f"tier {_leftover_best} track was left unselected"
                )

    return [p for p in problems if p]


def _verify_cover_playlist(
    playlist_name: str, winners: list[dict[str, Any]]
) -> list[str]:
    """Every entry in a COVER playlist must carry a cover verdict.

    Reported: a cover playlist holding tracks whose detection had been cleared,
    and (separately) acoustic re-recordings wrongly flagged as covers. The
    second fault is upstream, but this check catches the first: an entry with
    no ``is_cover`` does not belong in the list.
    """
    problems: list[str] = []
    for row in winners:
        if not int(row.get("is_cover") or 0):
            problems.append(f"NO_COVER_FLAG: {row.get('title')!r}")
            break
    return problems


def _log_playlist_problems(playlist_name: str, problems: list[str]) -> None:
    """One line per failing playlist, naming the rule it broke.

    ⚠️ A SELF-CHECK MUST NEVER TAKE THE BUILD DOWN.

    This runs inside the per-genre loop, so an exception here aborts every
    remaining playlist of the rebuild — turning a diagnostic into an outage.
    The callers already compute ``problems`` defensively, but the log call
    itself (and anything the list contains) is wrapped too: a check that cannot
    complete is SILENT, never fatal.
    """
    if not problems:
        return
    try:
        logger.warning(
            "Playlist self-check failed",
            playlist=playlist_name,
            problems=problems[:6],
            problem_count=len(problems),
        )
    except Exception:
        return
    try:
        log_unified(
            f"⚠️ Playlist check: '{playlist_name}' — " + "; ".join(problems[:3])
        )
    except Exception:
        pass


def audit_artist_picks_against_listeners(
    *,
    picks_by_artist: dict[str, list[dict[str, Any]]],
    catalogue_by_artist: dict[str, list[dict[str, Any]]],
    min_picks: int = 4,
) -> list[dict[str, Any]]:
    """Flag any artist whose picks disagree with their listener-count leaders.

    ⭐ THE POST-RESCAN CHECK THE COLLECTION ASKED FOR.

    "check each artist's picks against their top tracks by listener count, and
    flag any artist where fewer than half of their picks match."

    The comparison is deliberately made on LISTENERS, not on score: the score is
    the thing under test. If a selection engine's picks do not overlap the
    listener-count leaders at all, either the listener data or the ranking is
    wrong, and the flag says which artists to look at.

    ``min_picks`` suppresses the noise: an artist with two picks in a catalogue
    of three cannot produce a meaningful overlap, so a 50% miss there says
    nothing. Those are SKIPPED and counted in the log line, not flagged.

    Returns one dict per UNDERPERFORMING artist:
        {"artist", "picks", "matched", "overlap", "top_by_listeners", "missed"}
    """
    reported: list[dict[str, Any]] = []
    too_few = 0

    def _listener_key(row: dict[str, Any]) -> float:
        return max(
            float(row.get("lastfm_listeners") or 0),
            float(row.get("listenbrainz_listens") or 0),
        )

    for artist, picks in (picks_by_artist or {}).items():
        pool = [
            r for r in (catalogue_by_artist.get(artist) or [])
            if _listener_key(r) > 0
        ]
        if len(picks) < min_picks or len(pool) < min_picks:
            too_few += 1
            continue

        # How many listener leaders does a playlist of this size cover? Using
        # the SAME count for both sides is the fair comparison — a 300-track
        # playlist trivially "matches" the top 300 of anything.
        k = min(len(picks), len(pool))
        leaders = sorted(pool, key=_listener_key, reverse=True)[:k]

        picked_ids = {
            str(r.get("id") or "")
            for r in picks
            if str(r.get("id") or "")
        }
        leader_ids = [
            str(r.get("id") or "")
            for r in leaders
            if str(r.get("id") or "")
        ]
        matched = [tid for tid in leader_ids if tid in picked_ids]
        overlap = len(matched) / len(leader_ids) if leader_ids else 0.0

        if overlap < 0.5:
            reported.append({
                "artist": artist,
                "picks": len(picks),
                "matched": len(matched),
                "overlap": round(overlap, 3),
                "top_by_listeners": [
                    {
                        "title": str(r.get("title") or ""),
                        "listeners": int(_listener_key(r)),
                        "picked": str(r.get("id") or "") in picked_ids,
                    }
                    for r in leaders[:12]
                ],
                "missed": len(leader_ids) - len(matched),
            })

    reported.sort(key=lambda d: d["overlap"])
    if reported:
        logger.warning(
            "Artist picks disagree with listener leaders",
            flagged=len(reported),
            too_few_to_judge=too_few,
            worst=[
                (d["artist"], d["overlap"]) for d in reported[:10]
            ],
        )
        log_unified(
            f"⚠️ {len(reported)} artist(s) where fewer than half of the picks "
            f"match the listener-count leaders: "
            + ", ".join(
                f"{d['artist']} ({d['matched']}/{d['picks']})"
                for d in reported[:6]
            )
        )
    return reported


def _curated_row_is_single(row: dict[str, Any]) -> bool:
    """Whether a curated-list row counts as a single, V2 first.

    ⭐ HIT SINGLES AND HIDDEN GEMS ARE DEFINED BY THE V2 SINGLE CLASS.
    Rating V2 decides "is this a single" from identity confidence, campaign
    confidence and release timing; ``is_single`` is the flatter V1 verdict.
    Using the V1 flag alone meant a track V2 had DOWNGRADED (weak evidence, wrong
    campaign window) still entered Hit Singles, and one V2 had UPGRADED could be
    missing because the V1 detector never fired.

    A row with no ``single_confidence_class`` has not been through a V2 apply, so
    it keeps the legacy flag — dropping it would empty the playlist on a fresh
    install, and the absence of a verdict is not a negative verdict.
    """
    klass = str(row.get("single_confidence_class") or "").strip().upper()
    if klass:
        # CONFIRMED_ALBUM_CYCLE, HIGH and USER are singles; MEDIUM and LOW are not.
        return klass in ("CONFIRMED_ALBUM_CYCLE", "HIGH", "USER")
    return bool(row.get("is_single"))


def _create_hit_singles_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> bool:
    if not bool(cfg.get("hit_singles_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("hit_singles_playlist_name") or "Hit Singles").strip() or "Hit Singles"
    max_tracks = max(10, int(cfg.get("hit_singles_max_tracks", 250) or 250))
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return False
    pool = [r for r in rows if _curated_row_is_single(r)]
    return _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
    )


def _create_hidden_gems_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> bool:
    if not bool(cfg.get("hidden_gems_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("hidden_gems_playlist_name") or "Hidden Gems").strip() or "Hidden Gems"
    max_tracks = max(10, int(cfg.get("hidden_gems_max_tracks", 200) or 200))
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return False
    pool = [
        r for r in rows
        if not _curated_row_is_single(r)
        and int(r.get("is_live") or 0) == 0
        and int(r.get("is_compilation") or 0) == 0
    ]
    return _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
    )


def _create_new_releases_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> bool:
    if not bool(cfg.get("new_releases_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("new_releases_playlist_name") or "New Releases").strip() or "New Releases"
    max_tracks = max(10, int(cfg.get("new_releases_max_tracks", 100) or 100))
    current_year = datetime.now().year
    cutoff_year = current_year - 1
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return False
    pool = []
    for r in rows:
        yr = _extract_track_year(r)
        if yr and yr >= cutoff_year:
            pool.append(r)
    return _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
    )


_COVERS_GENRE_DEFAULT_TEMPLATE = "{genre} - Great Covers"
_COVERS_GENRE_DEFAULT_MIN_TRACKS = 12
_COVERS_GENRE_DEFAULT_MAX_TRACKS = 100


def _covers_genre_name_template(cfg: dict[str, Any]) -> str:
    template = str(
        cfg.get("covers_genre_playlists_name_template")
        or _COVERS_GENRE_DEFAULT_TEMPLATE
    ).strip()
    if "{genre}" not in template:
        return _COVERS_GENRE_DEFAULT_TEMPLATE
    return template


def _covers_genre_selection(cfg: dict[str, Any]) -> set[str] | None:
    """Selected main-genre ids; ``None`` means every main genre."""
    raw = cfg.get("covers_genre_playlists_genres")
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = re.split(r"[,;|]+", raw)
    if not isinstance(raw, (list, tuple, set)):
        return None

    from services.playlists.main_genres import (
        classify_main_genre,
        normalize_main_genre_key,
    )

    selected: set[str] = set()
    for value in raw:
        text = str(value or "").strip()
        if not text:
            continue
        resolved = classify_main_genre([text])
        key = normalize_main_genre_key(
            (resolved or {}).get("id") or text
        )
        if key:
            selected.add(key)
    return selected


def _sweep_orphaned_covers_genre_playlists(
    keep_playlist_names: set[str],
    *,
    cfg: dict[str, Any] | None = None,
) -> int:
    """Delete per-genre Great Covers playlists this pass did not produce.

    Ownership is proven by BOTH the configured name template and the playlist
    index (``CURATED``), mirroring the genre-top-tracks sweep. An unavailable
    index deletes nothing.
    """
    if cfg is None:
        try:
            from helpers.config_helpers import get_playlists_config

            cfg = get_playlists_config()
        except Exception:
            cfg = {}

    template = _covers_genre_name_template(cfg)
    sentinel = "__GENRE_SENTINEL__"
    rendered = template.replace("{genre}", sentinel)
    if sentinel not in rendered:
        return 0
    prefix, suffix = rendered.split(sentinel, 1)
    prefix_cf = prefix.casefold()
    suffix_cf = suffix.casefold()
    if not prefix_cf and not suffix_cf:
        return 0

    from services.playlists.playlist_taxonomy import CURATED

    index_types, index_available = _managed_type_map_for_cleanup()
    if not index_available:
        logger.info(
            "Covers genre sweep skipped — ownership index unavailable; "
            "refusing to delete on a name alone"
        )
        return 0

    keep_keys = {
        str(name).strip().casefold()
        for name in keep_playlist_names
        if str(name).strip()
    }
    swept = 0
    for client in _navidrome_clients():
        try:
            playlists = client.fetch_all_playlists() or []
        except Exception as exc:
            logger.debug("Covers genre sweep listing failed", error=str(exc))
            continue
        for playlist in playlists:
            name = str(playlist.get("name") or "").strip()
            name_cf = name.casefold()
            if prefix_cf and not name_cf.startswith(prefix_cf):
                continue
            if suffix_cf and not name_cf.endswith(suffix_cf):
                continue
            if len(name_cf) <= len(prefix_cf) + len(suffix_cf):
                continue
            if name_cf in keep_keys:
                continue
            if index_types.get(name_cf) != CURATED:
                logger.debug(
                    "Covers sweep skipped a non-managed playlist",
                    name=name,
                    managed_type=index_types.get(name_cf) or "unknown",
                )
                continue
            playlist_id = str(playlist.get("id") or "").strip()
            if playlist_id and client.delete_playlist(playlist_id):
                _forget_playlist_push(name)
                swept += 1
                logger.info("Swept orphaned covers genre playlist", name=name)
    if swept:
        log_unified(
            f"🧹 Playlist: swept {swept} orphaned covers genre playlist(s) "
            "from Navidrome"
        )
    return swept


def _create_genre_covers_playlists(
    cfg: dict[str, Any],
    pool: list[dict[str, Any]],
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    only_genres: set[str] | None = None,
) -> int:
    """Create one Great Covers playlist per MAIN genre.

    Only root vocabulary genres are used (Rock, Pop, Punk, Metal, …), never
    subgenres: each cover's genres resolve to their deciding family first, so
    ``Nu Metal`` lands in Metal and ``Grunge`` in Rock.

    Each genre is created/updated only at or above the configured minimum and
    is capped at the configured maximum, mirroring Essential collections: a
    genre whose pool falls below the floor has any existing playlist removed.
    """
    from services.playlists.main_genres import (
        classify_main_genre,
        normalize_main_genre_key,
    )

    template = _covers_genre_name_template(cfg)
    min_tracks = max(1, int(
        cfg.get(
            "covers_genre_playlists_min_tracks",
            _COVERS_GENRE_DEFAULT_MIN_TRACKS,
        ) or _COVERS_GENRE_DEFAULT_MIN_TRACKS
    ))
    max_tracks = max(1, int(
        cfg.get(
            "covers_genre_playlists_max_tracks",
            _COVERS_GENRE_DEFAULT_MAX_TRACKS,
        ) or _COVERS_GENRE_DEFAULT_MAX_TRACKS
    ))
    max_genres = _playlist_pool_genre_limit(cfg)
    selected = _covers_genre_selection(cfg)

    wanted_genres_cf = (
        {str(g).strip().casefold() for g in only_genres if str(g).strip()}
        if only_genres is not None
        else None
    )
    buckets: dict[str, dict[str, Any]] = {}
    for row in pool:
        genres, _owned = _resolve_playlist_genres(row, max_genres=max_genres)
        main = classify_main_genre(genres)
        if not main:
            continue
        genre_id = normalize_main_genre_key(main.get("id"))
        if not genre_id:
            continue
        if selected is not None and genre_id not in selected:
            continue
        display_name = str(main.get("display") or genre_id)
        if wanted_genres_cf is not None and not (
            genre_id.casefold() in wanted_genres_cf
            or display_name.casefold() in wanted_genres_cf
        ):
            continue
        bucket = buckets.setdefault(
            genre_id,
            {"display": display_name, "rows": []},
        )
        bucket["rows"].append(row)

    keep_names: set[str] = set()
    written = 0
    skipped_below_min: list[str] = []
    for genre_id, bucket in sorted(buckets.items()):
        display = str(bucket["display"] or genre_id)
        playlist_name = template.replace("{genre}", display).strip()
        deduped = _dedupe_curated_pool(bucket["rows"])
        if len(deduped) < min_tracks:
            # Mirrors an Essential Collection: no half-empty playlist, and an
            # existing one whose pool fell below the floor is removed.
            _delete_playlist_from_navidrome(playlist_name)
            skipped_below_min.append(f"{display} ({len(deduped)})")
            continue
        keep_names.add(playlist_name)
        try:
            _log_playlist_problems(
                playlist_name,
                _verify_cover_playlist(
                    playlist_name,
                    deduped[:max_tracks] if max_tracks else deduped,
                ),
            )
        except Exception as _verify_exc:
            logger.debug(
                "Cover playlist self-check could not run",
                playlist=playlist_name, error=str(_verify_exc),
            )
        if _sync_single_curated_playlist(
            playlist_name,
            deduped,
            max_tracks=max_tracks,
            cfg=cfg,
            playlist_listing=playlist_listing,
            order_by_reach=True,
            prefer_canonical=True,
        ):
            written += 1

    if skipped_below_min:
        log_unified(
            "📄 Playlist: skipped covers genre(s) below the "
            f"{min_tracks}-track minimum — " + ", ".join(skipped_below_min)
        )

    if only_genres is None:
        _sweep_orphaned_covers_genre_playlists(keep_names, cfg=cfg)
    return written


def _covers_min_stars(cfg: dict[str, Any]) -> int:
    """The star floor the covers ROW FETCH uses.

    ⭐ 4, NOT 3. The old fetch used 3, so a 2-star cover with 39 listeners reached
    the pool — the reported "Let Me Love You (Love and Death), 39 listeners,
    2 stars" and "Shock the Monkey, 312 listeners, 1 star, but final score 95".
    A high score cannot rescue them: that score is the top of their own album, not
    evidence anyone listens to the cover.

    ⭐ ``0`` DISABLES THE FLOOR (`or` would have made it 4 — see the fallback-cap
    bug), which is what the resync uses to re-evaluate everything.
    """
    raw = cfg.get("covers_min_stars", 4)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 4
    return max(0, value)


def _cover_rows_are_credible(
    rows: list[dict[str, Any]],
    *,
    reasons: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Drop rows whose cover verdict cannot be right.

    ⚠️ REPORTED FALSE COVERS, all of which the flag alone admits:

        Marilyn Manson - This Is the New Shit   (genres "Cover", an MTV2 compilation)
        Motörhead - No Class                    (mb_genres "Cover; hard rock; …")
        Limp Bizkit - Take a Look Around (Timbaland remix)  (genres "…; Remix; Cover")

    The first two are an album-level "Cover" tag reaching the track: MusicBrainz
    tags a COVER ALBUM with the genre "cover", and the album blend then writes it
    to every track. It is a fact about the release, not the recording. The third
    is a REMIX — a remix of your own song is not a cover of someone else's.

    ⭐ THE TEST IS PER-TRACK EVIDENCE, which is the only signal that survives.
    A row is kept when the detector recorded the act it covers
    (``original_cover_artist``) OR its own title carries the "(X Cover)" suffix.
    Both are written per recording. A row whose ONLY justification is an
    album-level genre is dropped.

    ⚠️ IT FAILS OPEN. When NEITHER signal exists for ANY row (an older library, a
    detector that had not run), the guard does nothing rather than emptying the
    playlist — the same reasoning as the corroboration gate. It only acts when it
    can tell a per-track verdict from an album-level one.
    """
    if not rows:
        return rows

    def _per_track_signal(row: dict[str, Any]) -> bool:
        if str(row.get("original_cover_artist") or "").strip():
            return True
        return bool(_COVER_SUFFIX_RE.search(str(row.get("title") or "")))

    if not any(_per_track_signal(row) for row in rows):
        return rows

    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for row in rows:
        if _per_track_signal(row):
            kept.append(row)
            continue
        title = str(row.get("title") or "")
        # Only a REMIX or a bare album-level tag is rejected; anything else is
        # kept, because the absence of the two signals is not evidence of a
        # false positive on its own.
        genres = str(row.get("genres") or "").casefold()
        if "remix" in genres or _REMIX_TITLE_RE.search(title):
            removed.append(row)
            continue
        kept.append(row)

    if removed:
        logger.debug(
            "Covers: dropped remix rows with no per-track cover evidence",
            count=len(removed),
            titles=[str(r.get("title") or "") for r in removed][:10],
        )
        if reasons is not None:
            for row in removed:
                reasons.append({
                    "genre": str(row.get("title") or ""),
                    "id": str(row.get("id") or ""),
                    "reason": "COVER_REMIX_WITHOUT_EVIDENCE",
                    "trigger": "genres say Remix",
                })
    return kept


#: The detector's title suffix: "(George Michael Cover)".
_COVER_SUFFIX_RE = re.compile(r"\([^)]*\bcover\)\s*$", re.IGNORECASE)
#: A remix title: "(Timbaland remix)", "[Remix]".
_REMIX_TITLE_RE = re.compile(r"[\(\[]\s*[^)\]]*\bremix\b", re.IGNORECASE)


def _create_covers_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    only_genres: set[str] | None = None,
) -> bool:
    if not bool(cfg.get("covers_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("covers_playlist_name") or "Great Covers").strip() or "Great Covers"
    max_tracks = max(10, int(cfg.get("covers_max_tracks", 150) or 150))
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=_covers_min_stars(cfg))
    if rows is None:
        return False
    # ⚠️ APPLY THE CONFIGURED FLOOR HERE, not only in the fetch. The batch pass
    # shares ONE 3★ pool with the other curated builders, so passing rows in
    # skipped the covers floor entirely — the audit found 148 cover memberships
    # below four stars. ``0`` still disables the floor on purpose.
    _min_stars = _covers_min_stars(cfg)
    if _min_stars > 0:
        rows = [
            row for row in rows
            if int(row.get("stars") or 0) >= _min_stars
        ]
    pool = _cover_rows_are_credible(
        [r for r in rows if int(r.get("is_cover") or 0) == 1]
    )

    # The library-wide playlist remains the default shape; per-genre playlists
    # are ADDITIONAL when the option is enabled.
    synced = _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
        order_by_reach=True,
        prefer_canonical=True,
    )

    if bool(cfg.get("covers_genre_playlists_enabled", False)):
        _create_genre_covers_playlists(
            cfg,
            pool,
            playlist_listing=playlist_listing,
            only_genres=only_genres,
        )
    elif only_genres is None:
        # Split mode is off: remove per-genre playlists a previous run created
        # so switching back cannot leave stale lists behind. A targeted
        # per-genre regenerate must not sweep the other genres away.
        _sweep_orphaned_covers_genre_playlists(set(), cfg=cfg)

    return synced


_ACOUSTIC_RE = re.compile(r"\b(acoustic|unplugged|stripped)\b", re.IGNORECASE)


def _create_acoustic_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> bool:
    if not bool(cfg.get("acoustic_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("acoustic_playlist_name") or "Acoustic Essentials").strip() or "Acoustic Essentials"
    max_tracks = max(10, int(cfg.get("acoustic_max_tracks", 150) or 150))
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return False
    pool = []
    for r in rows:
        if int(r.get("is_acoustic") or 0) == 1:
            pool.append(r)
            continue
        blob = " ".join(
            str(r.get(k) or "")
            for k in ("title", "album", "genres", "lastfm_tags", "musicbrainz_genres")
        )
        if _ACOUSTIC_RE.search(blob):
            pool.append(r)
    return _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
    )


_HIGH_ENERGY_RE = re.compile(
    r"\b(energetic|upbeat|party|dance|club|workout|high[- ]energy|driving|anthem)\b",
    re.IGNORECASE,
)


def _create_high_energy_playlist(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> bool:
    if not bool(cfg.get("high_energy_playlist_enabled", False)):
        return False
    pl_name = str(cfg.get("high_energy_playlist_name") or "High Energy & Upbeat").strip() or "High Energy & Upbeat"
    max_tracks = max(10, int(cfg.get("high_energy_max_tracks", 200) or 200))
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return False
    pool = []
    for r in rows:
        dance = float(r.get("danceability") or 0)
        bpm = float(r.get("bpm") or 0)
        if dance >= 0.65 and bpm >= 115:
            pool.append(r)
            continue
        mood_blob = " ".join(str(r.get(k) or "") for k in ("mood", "genres", "lastfm_tags", "essentia_genres"))
        if _HIGH_ENERGY_RE.search(mood_blob):
            pool.append(r)
    return _sync_single_curated_playlist(
        pl_name,
        pool,
        max_tracks=max_tracks,
        cfg=cfg,
        playlist_listing=playlist_listing,
    )


def _row_mood_tokens(row: dict[str, Any]) -> list[str]:
    """Normalised mood tokens from a track's ``mood`` column (up to 3)."""
    raw_mood = str(row.get("mood") or "").strip()
    if not raw_mood or raw_mood.lower() in ("null", "none", "[]", "{}"):
        return []
    tokens: list[str] = []
    if raw_mood.startswith("["):
        try:
            parsed = json.loads(raw_mood)
            if isinstance(parsed, list):
                tokens = [str(m).strip() for m in parsed if str(m).strip()]
        except Exception:
            pass
    if not tokens:
        tokens = [m.strip() for m in re.split(r"[,;/\\|]+", raw_mood) if m.strip()]
    normalized = []
    for tok in tokens[:3]:
        norm = re.sub(r"[^\w\s-]", "", tok.lower()).strip()
        if norm and len(norm) >= 3:
            normalized.append(norm)
    return normalized


def _row_main_genre_label(row: dict[str, Any]) -> str:
    """Main-genre display name for a track (subgenres fold into their family)."""
    try:
        from services.playlists.main_genres import classify_main_genre

        resolved = classify_main_genre(playlist_membership_genres(row.get("genres")))
        if not resolved:
            return ""
        return str(resolved.get("display") or resolved.get("id") or "").strip()
    except Exception:
        return ""


def _essentia_config_value(cfg: dict[str, Any], key: str, default: Any) -> Any:
    value = cfg.get(key)
    return default if value is None else value


def _essentia_min_stars(cfg: dict[str, Any]) -> int:
    try:
        return max(0, min(5, int(_essentia_config_value(cfg, "essentia_playlists_min_stars", 4))))
    except (TypeError, ValueError):
        return 4


def _create_mood_playlists(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
    only_moods: set[str] | None = None,
) -> int:
    if not bool(cfg.get("mood_playlists_enabled", False)):
        return 0
    template = str(cfg.get("mood_playlists_name_template") or "{mood} - Mix").strip()
    if "{mood}" not in template:
        template = "{mood} - Mix"
    min_tracks = max(5, int(cfg.get("mood_playlists_min_tracks", 40) or 40))
    max_tracks = max(10, int(cfg.get("mood_playlists_max_tracks", 150) or 150))
    genre_scope = (
        str(cfg.get("mood_playlists_scope") or "system").strip().lower() == "genre"
    )

    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=4)
    if rows is None:
        return 0

    pools: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        genre_label = _row_main_genre_label(r) if genre_scope else ""
        if genre_scope and not genre_label:
            continue
        for norm in _row_mood_tokens(r):
            pools[(genre_label, norm)].append(r)

    written = 0
    for genre_label, mood_key in sorted(pools.keys()):
        deduped = _dedupe_curated_pool(pools[(genre_label, mood_key)])
        if len(deduped) < min_tracks:
            continue
        display_mood = _display_genre(mood_key)
        if only_moods is not None and display_mood.casefold() not in only_moods:
            continue
        pl_name = template.replace("{mood}", display_mood).strip()
        if genre_label:
            pl_name = f"{genre_label} - {pl_name}"
        if _sync_single_curated_playlist(
            pl_name,
            deduped,
            max_tracks=max_tracks,
            cfg=cfg,
            playlist_listing=playlist_listing,
        ):
            written += 1
    return written


#: (band label, predicate on the row's bpm / danceability)
_ESSENTIA_TEMPO_BANDS: tuple[tuple[str, Any], ...] = (
    ("Cool Down", lambda bpm, dance: 0.0 < bpm < 95),
    ("Warm Up", lambda bpm, dance: 95 <= bpm < 120),
    ("Peak Hour", lambda bpm, dance: bpm >= 120 and dance >= 0.6),
)

#: (band label, predicate on the row's loudness_lufs)
_ESSENTIA_DYNAMICS_BANDS: tuple[tuple[str, Any], ...] = (
    ("Quiet Wind-down", lambda loudness: loudness is not None and loudness < -16),
    ("Loud & Raw", lambda loudness: loudness is not None and loudness > -8),
)


def _essentia_float(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _create_essentia_playlists(
    cfg: dict[str, Any],
    rows: list[dict[str, Any]] | None = None,
    *,
    playlist_listing: dict[int, list[dict[str, Any]]] | None = None,
) -> int:
    """Essentia audio-feature playlists: tempo/dance bands, loudness dynamics,
    harmonic key and mood-pair mixes.

    Reads the Essentia columns (``bpm``, ``danceability``, ``loudness_lufs``,
    ``musical_key``, ``mood``). Each family has its own toggle, honours
    ``essentia_playlists_min_stars`` (0 = no floor) and
    ``essentia_playlists_scope``:

    * ``system`` — one library-wide playlist per band / pair;
    * ``genre``  — one per main genre, e.g. ``Rock - Peak Hour - Mix``.
    """
    if not bool(cfg.get("essentia_playlists_enabled", False)):
        return 0
    min_stars = _essentia_min_stars(cfg)
    if rows is None:
        rows = _fetch_curated_playlist_rows(min_stars=max(3, min_stars))
    if rows is None:
        return 0
    if min_stars > 0:
        rows = [r for r in rows if int(r.get("stars") or 0) >= min_stars]
    min_tracks = max(5, int(cfg.get("essentia_playlists_min_tracks", 15) or 15))
    max_tracks = max(10, int(cfg.get("essentia_playlists_max_tracks", 150) or 150))
    genre_scope = (
        str(cfg.get("essentia_playlists_scope") or "system").strip().lower() == "genre"
    )

    # Row → main genre label (only needed in genre scope).
    if genre_scope:
        label_by_row: dict[int, str] = {}
        for r in rows:
            label_by_row[id(r)] = _row_main_genre_label(r)
    else:
        label_by_row = {}

    written = 0

    def _emit(name: str, pool: list[dict[str, Any]], genre_label: str = "") -> None:
        nonlocal written
        deduped = _dedupe_curated_pool(pool)
        if len(deduped) < min_tracks:
            return
        pl_name = f"{genre_label} - {name}" if genre_label else name
        if _sync_single_curated_playlist(
            pl_name,
            deduped,
            max_tracks=max_tracks,
            cfg=cfg,
            playlist_listing=playlist_listing,
        ):
            written += 1

    def _groups() -> list[tuple[str, list[dict[str, Any]]]]:
        if not genre_scope:
            return [("", rows)]
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            label = label_by_row.get(id(r)) or ""
            if label:
                grouped[label].append(r)
        return sorted(grouped.items())

    groups = _groups()

    if bool(cfg.get("essentia_tempo_playlists_enabled", False)):
        for genre_label, group_rows in groups:
            for label, predicate in _ESSENTIA_TEMPO_BANDS:
                pool = [
                    r for r in group_rows
                    if predicate(
                        _essentia_float(r.get("bpm")),
                        _essentia_float(r.get("danceability")),
                    )
                ]
                _emit(f"{label} - Mix", pool, genre_label)

    if bool(cfg.get("essentia_dynamics_playlists_enabled", False)):
        for genre_label, group_rows in groups:
            for label, predicate in _ESSENTIA_DYNAMICS_BANDS:
                pool = [
                    r for r in group_rows
                    if predicate(
                        float(r["loudness_lufs"])
                        if r.get("loudness_lufs") not in (None, "")
                        else None
                    )
                ]
                _emit(f"{label} - Mix", pool, genre_label)

    if bool(cfg.get("essentia_harmonic_playlist_enabled", False)):
        for genre_label, group_rows in groups:
            pool = [
                r for r in group_rows
                if str(r.get("musical_key") or "").strip()
            ]
            _emit("Harmonic Key Mix", pool, genre_label)

    if bool(cfg.get("essentia_mood_pair_playlists_enabled", False)):
        for genre_label, group_rows in groups:
            pair_pools: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in group_rows:
                tokens = sorted(set(_row_mood_tokens(r)))
                for i in range(len(tokens)):
                    for j in range(i + 1, len(tokens)):
                        pair_pools[(tokens[i], tokens[j])].append(r)
            for (mood_a, mood_b), pool in sorted(pair_pools.items()):
                _emit(
                    f"{_display_genre(mood_a)} & {_display_genre(mood_b)} - Mix",
                    pool,
                    genre_label,
                )

    return written


def _run_curated_playlists(
    timings: dict[str, float] | None = None,
    *,
    families: set[str] | None = None,
    only_genres: set[str] | None = None,
) -> None:
    """Rebuild curated playlists; ``families`` limits the pass to dirty ones.

    ``families=None`` keeps the full global rebuild. A targeted scan passes the
    subset its mutations can affect, so it no longer reruns every curated
    builder (and the whole per-genre covers family) for one album.
    """
    try:
        from helpers.config_helpers import get_playlists_config
        cfg = get_playlists_config()
    except Exception as exc:
        logger.debug("Curated playlists config read failed", error=str(exc))
        return

    wanted_families = (
        {str(f).strip().lower() for f in families if str(f).strip()}
        if families is not None
        else None
    )
    if wanted_families is not None and not wanted_families:
        return

    entries = (
        ("decade", "decade_playlists_enabled", "decade_playlists", "Decade playlists", _create_decade_playlists),
        ("hit_singles", "hit_singles_playlist_enabled", "curated", "Hit Singles playlist", _create_hit_singles_playlist),
        ("hidden_gems", "hidden_gems_playlist_enabled", "curated", "Hidden Gems playlist", _create_hidden_gems_playlist),
        ("new_releases", "new_releases_playlist_enabled", "curated", "New Releases playlist", _create_new_releases_playlist),
        ("covers", "covers_playlist_enabled", "curated", "Covers playlist", _create_covers_playlist),
        ("acoustic", "acoustic_playlist_enabled", "curated", "Acoustic playlist", _create_acoustic_playlist),
        ("high_energy", "high_energy_playlist_enabled", "curated", "High Energy playlist", _create_high_energy_playlist),
        ("mood", "mood_playlists_enabled", "curated", "Mood playlists", _create_mood_playlists),
        ("essentia", "essentia_playlists_enabled", "curated", "Essentia playlists", _create_essentia_playlists),
    )
    selected = [
        entry
        for entry in entries
        if (wanted_families is None or entry[0] in wanted_families)
        and bool(cfg.get(entry[1], False))
    ]
    if not selected:
        return

    needs_mature = any(entry[4] is not _create_covers_playlist for entry in selected)

    # ── ONE row query for every selected builder ──────────────────────────
    _rows_started = time.monotonic()
    rows_covers = _fetch_curated_playlist_rows(min_stars=3)
    rows_mature: list[dict[str, Any]] | None = None
    if rows_covers is not None and needs_mature:
        rows_mature = []
        for row in rows_covers:
            try:
                if int(row.get("stars") or 0) >= 4:
                    rows_mature.append(row)
            except (TypeError, ValueError):
                continue
    if timings is not None:
        timings["curated_rows"] = time.monotonic() - _rows_started

    # ── ONE playlist listing per server ───────────────────────────────────
    playlist_listing: dict[int, list[dict[str, Any]]] = {}
    for client in _navidrome_clients():
        try:
            playlist_listing[id(client)] = client.fetch_all_playlists() or []
        except Exception as exc:
            logger.debug(
                "Curated playlist listing failed", error=str(exc)
            )

    for family, _flag, timing_key, fn_name, fn in selected:
        rows = (
            rows_covers
            if fn in (_create_covers_playlist, _create_essentia_playlists)
            else rows_mature
        )
        kwargs: dict[str, Any] = {
            "rows": rows,
            "playlist_listing": playlist_listing,
        }
        if fn is _create_covers_playlist and only_genres is not None:
            kwargs["only_genres"] = only_genres
        _started = time.monotonic()
        try:
            fn(cfg, **kwargs)
        except Exception as exc:
            logger.warning(f"{fn_name} generation failed", family=family, error=str(exc))
        finally:
            if timings is not None:
                timings[timing_key] = timings.get(timing_key, 0.0) + (
                    time.monotonic() - _started
                )


def refresh_curated_playlists(
    *,
    reason: str = "scan",
    families: set[str] | None = None,
    only_genres: set[str] | None = None,
) -> dict[str, float]:
    """Rebuild the library-wide curated playlists after a TARGETED scan.

    ⭐ WHY THIS EXISTS. Curated playlists (covers, decades, hit singles, mood
    mixes …) used to be rebuilt only by the global rebuild, which runs at the
    end of a COMPLETE full scan, the daily job and "rebuild all". An artist,
    album or metadata scan therefore changed ``is_cover``/``is_genre``-driven
    membership without ever reconciling those playlists — the reported "the
    covers playlist doesn't update after a scan".

    It is a no-op while the full-scan orchestrator owns the rebuild
    (``global_playlists_deferred``), so a full scan still pays for it exactly
    once. Playlists whose content has not changed are skipped by their push
    signature, so a scan that changes nothing costs no playlist writes.
    """
    try:
        from services.popularity.scan_scope import global_playlists_deferred

        if global_playlists_deferred():
            return {}
    except Exception:
        pass

    timings: dict[str, float] = {}
    try:
        with _playlist_mutation_lock():
            _run_curated_playlists(
                timings=timings, families=families, only_genres=only_genres
            )
    except Exception as exc:
        logger.warning("Curated playlist refresh failed", reason=reason, error=str(exc))
        return timings

    logger.info(
        "[PLAYLISTS] Curated playlists refreshed",
        reason=reason,
        **{key: round(value, 3) for key, value in timings.items()},
    )
    return timings


def _artist_for_essential_playlist(playlist_name: str) -> str:
    """The stored artist whose Essential name is *playlist_name*.

    ``_essential_playlist_name`` normalises the "The " prefix, so the value in
    the playlist name is a DISPLAY form ("Offspring, The") that cannot be
    handed straight to the library query. The reverse lookup is over the
    artist keys the library actually stores.

    ⚠️ IT MUST ACCEPT BOTH SPELLINGS. The list was renamed from the SORT form
    ("Anix, The - Essential Collection") to the DISPLAY form ("The Anix -
    Essential Collection"), and playlists created under the old name still
    exist. Resolving only the current form would make every pre-rename playlist
    unaddressable — it could not be rebuilt, and the orphan cleaner would have
    no owner to match it against.
    """
    wanted = str(playlist_name or "").strip().casefold()
    if not wanted:
        return ""
    try:
        from helpers.normalization_service import (
            essential_artist_key,
            normalize_the_prefix,
        )
    except Exception:  # pragma: no cover - defensive
        normalize_the_prefix = lambda v: v  # noqa: E731
        essential_artist_key = lambda v: str(v or "").strip().casefold()  # noqa: E731

    # The wanted name without its template suffix, for the identity comparison.
    wanted_key = _wanted_artist_key(wanted)
    try:
        with db_session() as session:
            rows = session.execute(
                text(
                    "SELECT DISTINCT COALESCE(NULLIF(album_artist, ''), artist) "
                    "FROM tracks"
                )
            ).fetchall() or []
        for (artist,) in rows:
            artist_name = str(artist or "").strip()
            if not artist_name:
                continue
            candidates = {
                _essential_playlist_name(artist_name).casefold(),
                f"{normalize_the_prefix(artist_name)} - Essential Collection".casefold(),
            }
            if wanted in candidates:
                return artist_name
            if wanted_key and essential_artist_key(artist_name) == wanted_key:
                return artist_name
    except Exception as exc:
        logger.debug("Essential artist reverse lookup failed", error=str(exc))
    return ""


def _wanted_artist_key(playlist_name_casefold: str) -> str:
    """The artist identity a playlist name refers to, under either spelling."""
    try:
        from helpers.normalization_service import essential_artist_key

        stem = str(playlist_name_casefold).split(" - ", 1)[0]
        return essential_artist_key(stem)
    except Exception:
        return ""


def _regenerate_curated_playlist(playlist_name: str, cfg: dict[str, Any]) -> bool:
    """Rebuild the curated builder that OWNS *playlist_name*."""
    original_name = str(playlist_name or "").strip()
    wanted = original_name.casefold()

    # Per-genre Great Covers names come from a TEMPLATE, not a fixed name.
    # Rebuild the library-wide covers list plus ONLY this genre — not the whole
    # per-genre family and not the orphan sweep (which would delete the rest).
    covers_genre_template = _covers_genre_name_template(cfg)
    if "{genre}" in covers_genre_template:
        prefix, suffix = covers_genre_template.split("{genre}", 1)
        prefix_cf = prefix.casefold()
        suffix_cf = suffix.casefold()
        if (
            wanted.startswith(prefix_cf)
            and wanted.endswith(suffix_cf)
            and len(wanted) > len(prefix_cf) + len(suffix_cf)
        ):
            genre_display = original_name[
                len(prefix) : (len(original_name) - len(suffix)) if suffix else len(original_name)
            ].strip()
            return bool(
                _create_covers_playlist(
                    cfg,
                    only_genres={genre_display} if genre_display else None,
                )
            )

    for cfg_key, default_name, builder in (
        ("hit_singles_playlist_name", "Hit Singles", _create_hit_singles_playlist),
        ("hidden_gems_playlist_name", "Hidden Gems", _create_hidden_gems_playlist),
        ("new_releases_playlist_name", "New Releases", _create_new_releases_playlist),
        ("covers_playlist_name", "Great Covers", _create_covers_playlist),
        ("acoustic_playlist_name", "Acoustic Essentials", _create_acoustic_playlist),
        ("high_energy_playlist_name", "High Energy & Upbeat", _create_high_energy_playlist),
    ):
        configured = str(cfg.get(cfg_key) or default_name).strip() or default_name
        if configured.casefold() == wanted:
            return bool(builder(cfg))
    return False


def regenerate_managed_playlist(
    playlist_name: str,
    managed_type: str | None = None,
) -> dict[str, Any]:
    """Rebuild ONE app-managed playlist in place, on demand.

    Used by the playlists page's per-playlist Regenerate button. Ownership is
    proven by ``classify_managed_playlist`` unless the caller supplies the type
    the playlist index recorded; an unrecognised name is refused, so this can
    never overwrite a playlist the user made themselves.

    Never raises: returns ``{"ok", "name", "managed_type", "synced", "message"}``.
    """
    name = str(playlist_name or "").strip()
    if not name:
        return {"ok": False, "name": "", "error": "Playlist name is required"}

    try:
        from helpers.config_helpers import get_playlists_config
        from services.playlists import playlist_taxonomy as taxonomy

        cfg = get_playlists_config() or {}
    except Exception as exc:
        logger.warning("Managed playlist regenerate config read failed", error=str(exc))
        return {"ok": False, "name": name, "error": "Playlist configuration is unreadable"}

    resolved_type = str(managed_type or "").strip().lower()
    if not resolved_type:
        resolved_type = taxonomy.classify_managed_playlist(name, config=cfg) or ""
    if not resolved_type:
        return {
            "ok": False,
            "name": name,
            "error": "This playlist is not generated by Popularr",
        }

    synced = False
    try:
        from helpers import scan_log as _scan_log

        _scan_log.reset_playlist_outcomes()
        _scan_log.set_playlist_batch(False)
    except Exception:
        pass
    try:
        with _playlist_mutation_lock():
            if resolved_type == taxonomy.GENRE:
                genre = taxonomy.managed_name_value(name, taxonomy.GENRE, config=cfg)
                if genre:
                    synced = bool(
                        _create_genre_top_track_playlists(only_genres=[genre])
                    )
            elif resolved_type == taxonomy.DECADE:
                import re as _re

                _match = _re.search(r"\b(19\d0|20\d0)\b", name)
                only_decades = {int(_match.group(1))} if _match else None
                synced = bool(_create_decade_playlists(cfg, only_decades=only_decades))
            elif resolved_type == taxonomy.NEW_MUSIC:
                synced = bool(_create_new_music_playlist())
            elif resolved_type == taxonomy.ESSENTIAL:
                artist = _artist_for_essential_playlist(name)
                if artist:
                    synced = bool(_sync_essential_playlist(artist))
            elif resolved_type == taxonomy.ESSENTIAL_VOCALIST:
                vocalist = _vocalist_for_essential_vocalist_playlist(name)
                if vocalist:
                    synced = bool(_sync_essential_vocalist_collection(vocalist))
            elif resolved_type == taxonomy.FAVOURITES:
                from services.playlists.favourite_playlist_service import (
                    sync_favourite_playlists,
                )

                result = sync_favourite_playlists(force=True) or {}
                synced = bool(result.get("success")) and not result.get("errors")
            elif resolved_type == taxonomy.CURATED:
                synced = _regenerate_curated_playlist(name, cfg)
            elif resolved_type == taxonomy.MOOD:
                import re as _re

                template = str(
                    cfg.get("mood_playlists_name_template") or "{mood} - Mix"
                ).strip()
                if "{mood}" not in template:
                    template = "{mood} - Mix"
                m_prefix, m_suffix = template.split("{mood}", 1)
                m_wanted = name.casefold()
                only_moods = None
                if (
                    m_wanted.startswith(m_prefix.casefold())
                    and m_wanted.endswith(m_suffix.casefold())
                    and len(m_wanted) > len(m_prefix) + len(m_suffix)
                ):
                    display = name[
                        len(m_prefix) : (len(name) - len(m_suffix)) if m_suffix else len(name)
                    ].strip()
                    if display:
                        only_moods = {display.casefold()}
                synced = bool(_create_mood_playlists(cfg, only_moods=only_moods))
    except Exception as exc:
        logger.warning("Managed playlist regenerate failed", name=name, error=str(exc))
        return {"ok": False, "name": name, "managed_type": resolved_type, "error": str(exc)}

    try:
        from helpers import scan_log as _scan_log

        _scan_log.emit_playlist_summary()
    except Exception:
        pass

    return {
        "ok": True,
        "name": name,
        "managed_type": resolved_type,
        "synced": synced,
        "message": (
            "Playlist regenerated."
            if synced
            else "Playlist is already up to date, or has no matching tracks."
        ),
    }


# ---------------------------------------------------------------------------
# Global playlist rebuild coalescing
# ---------------------------------------------------------------------------

_GLOBAL_PLAYLIST_LOCK = threading.Lock()


def _run_global_playlist_rebuild(
    options: dict[str, Any],
    *,
    force: bool = False,
    reason: str = "scan",
) -> dict[str, float]:
    """Rebuild the GLOBAL playlists (genre top-tracks, New Music) + the index.

    This is the AUTHORITATIVE reconciliation pass. It is NOT called by a normal
    artist/album finalise; incremental finalisation refreshes only the affected
    genre playlists. It is used by the end-of-full-scan flush, the daily
    scheduler job and the manual "rebuild all" action.
    """
    marker = "_global_playlists_done"
    timings: dict[str, float] = {
        "genre_playlists": 0.0,
        "decade_playlists": 0.0,
        "new_music": 0.0,
        "curated": 0.0,
        "favourites": 0.0,
        "orphan_cleanup": 0.0,
        "playlist_index": 0.0,
        "navidrome_rescan": 0.0,
        "total": 0.0,
    }
    _total_started = time.monotonic()

    if not force:
        try:
            from services.popularity.scan_scope import global_playlists_deferred

            if global_playlists_deferred():
                return timings
        except Exception:
            pass

    if options.get(marker):
        return timings

    with _GLOBAL_PLAYLIST_LOCK:
        if options.get(marker):
            return timings

        with _playlist_mutation_lock():
            _started = time.monotonic()
            try:
                if _genre_playlists_active():
                    written = _create_genre_top_track_playlists(
                        cleanup_orphans=True, timings=timings
                    )
                    if written:
                        log_unified(f"[FINALISE_STAGE] Genre playlists: {written} playlist(s) synced")
            except Exception as exc:
                logger.warning("Genre playlist generation failed", error=str(exc))
            finally:
                timings["genre_playlists"] = time.monotonic() - _started

            _started = time.monotonic()
            try:
                if _new_music_playlist_enabled():
                    _create_new_music_playlist()
            except Exception as exc:
                logger.warning("New Music playlist generation failed", error=str(exc))
            finally:
                timings["new_music"] = time.monotonic() - _started

            _started = time.monotonic()
            try:
                _run_curated_playlists(timings=timings)
                try:
                    from services.popularity.scan_scope import reset_curated_dirty

                    reset_curated_dirty()
                except Exception:
                    pass
            except Exception as exc:
                logger.warning("Curated playlists generation failed", error=str(exc))
            finally:
                # ``_run_curated_playlists`` accumulates decades and curated
                # separately; this fallback covers an early config failure.
                if timings["curated"] <= 0.0:
                    timings["curated"] = time.monotonic() - _started

            _started = time.monotonic()
            try:
                from helpers.config_helpers import get_favourite_playlists_config

                _fav_cfg = get_favourite_playlists_config()
                if _fav_cfg.get("sync_favourites_from_navidrome"):
                    from services.favourites_service import sync_favourites_for_all_users

                    _fav_sync = sync_favourites_for_all_users()
                    if _fav_sync.get("errors"):
                        logger.warning("Favourite sync reported errors", errors=_fav_sync["errors"])
                if _fav_cfg.get("favourite_playlists_enabled"):
                    from services.playlists.favourite_playlist_service import (
                        sync_favourite_playlists,
                    )

                    _fav_pl = sync_favourite_playlists()
                    if _fav_pl.get("errors"):
                        logger.warning("Favourite playlists reported errors", errors=_fav_pl["errors"])
                    else:
                        log_unified(
                            f"[FINALISE_STAGE] Favourite playlists synced for "
                            f"{len(_fav_pl.get('users') or [])} user(s)"
                        )
            except Exception as exc:
                logger.warning("Favourite playlist sync failed", error=str(exc))
            finally:
                timings["favourites"] = time.monotonic() - _started

            _started = time.monotonic()
            try:
                from services.playlists.playlist_index_service import sync_playlist_index

                _index_stats = sync_playlist_index(_navidrome_clients())
                if (
                    _index_stats.get("changed")
                    or _index_stats.get("pruned")
                    or _index_stats.get("typed")
                ):
                    logger.info("Playlist index synced", **_index_stats)
            except Exception as exc:
                logger.debug("Playlist index sync failed", error=str(exc))
            finally:
                timings["playlist_index"] = time.monotonic() - _started

        try:
            options[marker] = True
        except Exception as exc:
            logger.debug("Could not set global playlist marker", error=str(exc))

    _started = time.monotonic()
    try:
        from services.scanning.navidrome_rescan_service import flush_rescan_if_required

        flush_rescan_if_required("global playlist maintenance")
    except Exception as exc:
        logger.debug("Global rescan flush failed", error=str(exc))
    finally:
        timings["navidrome_rescan"] = time.monotonic() - _started

    timings["total"] = time.monotonic() - _total_started
    logger.info(
        "[GLOBAL_PLAYLIST_TIMING]",
        reason=reason,
        **{key: round(value, 3) for key, value in timings.items()},
    )
    log_unified(
        "[GLOBAL_PLAYLIST_TIMING] "
        f"genre_playlists={timings['genre_playlists']:.2f}s "
        f"decade_playlists={timings['decade_playlists']:.2f}s "
        f"new_music={timings['new_music']:.2f}s "
        f"curated={timings['curated']:.2f}s "
        f"favourites={timings['favourites']:.2f}s "
        f"orphan_cleanup={timings['orphan_cleanup']:.2f}s "
        f"playlist_index={timings['playlist_index']:.2f}s "
        f"navidrome_rescan={timings['navidrome_rescan']:.2f}s "
        f"total={timings['total']:.2f}s ({reason})"
    )
    return timings


def run_global_playlist_rebuild(*, reason: str = "manual") -> dict[str, float]:
    """Public entry point for the daily job and the manual rebuild action."""
    return _run_global_playlist_rebuild({}, force=True, reason=reason)


def refresh_playlist_index() -> dict[str, int]:
    """Sync the playlist index using the SAME server-scoped clients as a scan.

    ⭐ THIS EXISTS SO NON-SCAN CALLERS DO NOT RESOLVE CLIENTS A SECOND WAY.

    The popularity CSV export needs the index to be current, but it must not
    build its own Navidrome clients: playlist operations are server-scoped and
    ``_navidrome_clients`` is the one place that dedupes accounts per server.
    Resolving them twice is how the duplicate-playlist ping-pong started (see
    that function's docstring).

    It also fixes the export-time blank column at the source.
    ``ensure_playlist_index`` used to call ``sync_playlist_index()`` with no
    clients, which enumerated only file-backed playlists and then PRUNED every
    Navidrome playlist out of the index — so the report wiped the data it was
    about to read. Passing the real clients lets the sync see (and preserve) the
    generated playlists.

    Defined AFTER ``_run_global_playlist_rebuild`` on purpose: that function's
    sync call is the wiring the scan tests locate by source position, and this
    helper must not become the first occurrence of the marker.

    Never raises: an unconfigured or unreachable Navidrome must not cost the
    caller its own work (an export, a page render). Failures are logged and an
    empty stats dict is returned.
    """
    try:
        from services.playlists.playlist_index_service import sync_playlist_index
    except Exception as exc:
        logger.debug("Playlist index refresh unavailable", error=str(exc))
        return {}
    try:
        return sync_playlist_index(_navidrome_clients())
    except Exception as exc:
        logger.warning("Playlist index refresh failed", error=str(exc))
        return {}


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

def _sync_isrc_popularity() -> tuple[int, list[dict[str, str]]]:
    """Sync popularity stats across tracks sharing the same ISRC **and title**.

    Preserves existing album-relative ``final_score`` / ``popularity`` on already
    scored albums (only backfilling unscored rows) while syncing recording-level
    raw signals (``raw_score``, ``lastfm_listeners``, ``listenbrainz_listens``,
    and ``is_single``).

    Returns ``(updated_count, affected_albums)``. The album list lets a forced
    scan re-rate exactly the albums whose ISRC-derived inputs changed, instead
    of ending with "will be recalculated next time".
    """
    try:
        from services.popularity.rating_write_lock import rating_write_lock

        with rating_write_lock() as _isrc_lock:
            if not _isrc_lock:
                logger.warning(
                    "ISRC popularity sync skipped — another rating writer is running"
                )
                log_unified(
                    "[FINALISE_STAGE] ISRC popularity sync skipped — another rating writer is running"
                )
                return 0, []
            with db_session() as session:
                result = session.execute(
                    text("""
                    UPDATE tracks AS target
                    SET popularity = CASE
                            WHEN COALESCE(target.popularity, target.final_score, 0) <= 0
                            THEN source.max_score
                            ELSE target.popularity
                        END,
                        final_score = CASE
                            WHEN COALESCE(target.final_score, target.popularity, 0) <= 0
                            THEN source.max_score
                            ELSE target.final_score
                        END,
                        raw_score = CASE
                            WHEN COALESCE(target.raw_score, 0) <= 0 AND source.max_raw_score > 0
                            THEN source.max_raw_score
                            ELSE target.raw_score
                        END,
                        lastfm_listeners = GREATEST(COALESCE(target.lastfm_listeners, 0), source.max_lf),
                        listenbrainz_listens = GREATEST(COALESCE(target.listenbrainz_listens, 0), source.max_lb),
                        is_single = source.max_single_status
                    FROM (
                        SELECT
                            isrc,
                            LOWER(TRIM(title)) AS title_key,
                            MAX(COALESCE(popularity, final_score, 0)) AS max_score,
                            MAX(COALESCE(raw_score, 0)) AS max_raw_score,
                            MAX(COALESCE(lastfm_listeners, 0)) AS max_lf,
                            MAX(COALESCE(listenbrainz_listens, 0)) AS max_lb,
                            BOOL_OR(COALESCE(is_single, FALSE)) AS max_single_status
                        FROM tracks
                        WHERE isrc IS NOT NULL
                          AND TRIM(isrc) <> ''
                        GROUP BY isrc, LOWER(TRIM(title))
                    ) AS source
                    WHERE target.isrc = source.isrc
                      AND LOWER(TRIM(target.title)) = source.title_key
                      AND (
                          (COALESCE(target.final_score, target.popularity, 0) <= 0 AND source.max_score > 0)
                          OR (COALESCE(target.raw_score, 0) <= 0 AND source.max_raw_score > 0)
                          OR COALESCE(target.lastfm_listeners, 0) < source.max_lf
                          OR COALESCE(target.listenbrainz_listens, 0) < source.max_lb
                          OR COALESCE(target.is_single, FALSE)
                              IS DISTINCT FROM source.max_single_status
                      )
                    RETURNING id, album,
                              COALESCE(NULLIF(album_artist, ''), artist) AS artist
                """)
                )
                rows = result.fetchall() or []
                affected: list[dict[str, str]] = []
                for row in rows:
                    mapping = row._mapping
                    artist = str(mapping.get("artist") or "").strip()
                    album = str(mapping.get("album") or "").strip()
                    if artist and album:
                        affected.append({"artist": artist, "album": album})
                return len(rows), affected
    except Exception as exc:
        logger.warning("ISRC popularity sync failed", error=str(exc))
        return 0, []


def finalise_scan(*, results: list[dict[str, Any]], options: dict[str, Any]) -> None:
    """Finalise the scan: assign star ratings, sync to Navidrome, create playlists, log summary."""
    track_count = len(results) if results else 0
    log_unified(f"[FINALISE_STAGE] 🏁 Finalising star ratings — {track_count} tracks processed")

    # ── Rating Engine V2 ────────────────────────────────────────────────
    # Run ONE whole-library V2 pass at the scan boundary. It needs the whole
    # catalogue for age cohorts and artist percentiles, so a per-album call here
    # would be both wrong and expensive. V1 already staged intermediate DB stars
    # during the scan; V2 now owns the final stars, file tags and Navidrome sync.
    _v2_active = True
    _v2_result: dict[str, Any] = {}
    _v2_cfg: dict[str, Any] | None = None
    _v2_deferred_to_scan_end = False

    def _run_v2_with_retry(**kwargs: Any) -> dict[str, Any]:
        from services.popularity.rating_v2.service import run_rating_v2

        result: dict[str, Any] = {}
        for attempt in range(3):
            result = run_rating_v2(**kwargs)
            err = str((result or {}).get("error") if isinstance(result, dict) else "")
            retryable = (
                isinstance(result, dict)
                and result.get("ok") is False
                and any(
                    marker in err.lower()
                    for marker in ("another rating writer", "catalogue mutation", "lock")
                )
            )
            if not retryable or attempt >= 2:
                return result
            import time as _retry_time

            _retry_time.sleep(1.0 * (attempt + 1))
        return result

    try:
        from helpers.config_helpers import get_rating_v2_config, get_star_resync_config

        _v2_cfg = get_rating_v2_config()
        _v2_active = bool(_v2_cfg.get("enabled"))
        if _v2_active:
            try:
                from services.popularity.scan_scope import rating_v2_deferred

                _v2_deferred_to_scan_end = bool(rating_v2_deferred())
            except Exception:
                _v2_deferred_to_scan_end = False
            log_unified(
                "[FINALISE_STAGE] ⭐ Rating engine: V2"
                + (
                    " — whole-library apply deferred to scan end"
                    if _v2_deferred_to_scan_end
                    else ""
                )
            )
        _va_names = {"various artists", "variousartist", "va"}
        _va_scope = str(options.get("artist_filter") or "").strip().casefold() in _va_names
        if not _va_scope and options.get("album_filter") and results:
            _va_scope = all(
                str(r.get("album_artist") or r.get("artist") or "").strip().casefold()
                in _va_names
                for r in results
            )
        if (
            _v2_active
            and not _v2_deferred_to_scan_end
            and _va_scope
            and not options.get("metadata_only")
        ):
            from services.popularity.rating_v2.service import (
                run_rating_v2,
                sync_v2_stars_to_files_and_navidrome,
            )

            log_unified(
                "[FINALISE_STAGE] ⭐ Compilation album — finalising ratings per album"
            )
            _sr_cfg = get_star_resync_config()
            _apply_cfg = _v2_cfg.get("apply") or {}
            _va_artist_scope = str(options.get("artist_filter") or "").strip() or None
            _va_album_scope = str(options.get("album_filter") or "").strip() or None
            if not _va_artist_scope and not _va_album_scope and results:
                _va_artists = {
                    str(r.get("album_artist") or r.get("artist") or "").strip()
                    for r in results
                    if str(r.get("album_artist") or r.get("artist") or "").strip()
                }
                _va_albums = {
                    str(r.get("album") or "").strip()
                    for r in results
                    if str(r.get("album") or "").strip()
                }
                if len(_va_artists) == 1:
                    _va_artist_scope = next(iter(_va_artists))
                elif len(_va_albums) == 1:
                    _va_album_scope = next(iter(_va_albums))
            _pending_by_artist = options.get("_rating_v2_pending_albums") or {}
            _flushed = 0
            for _pending_artist, _pending_albums in list(_pending_by_artist.items()):
                if _va_artist_scope and _pending_artist != _va_artist_scope:
                    continue
                _flush = [
                    _album
                    for _album in _pending_albums
                    if not _va_album_scope or _album == _va_album_scope
                ]
                if not _flush:
                    continue
                _va_flush_result = _run_v2_with_retry(
                    artist=_pending_artist,
                    albums=_flush,
                    apply=True,
                    write_file_tags=False,
                    sync_navidrome=False,
                    persist_diagnostics=False,
                    quiet=True,
                    reconciled=True,
                )
                if isinstance(_va_flush_result, dict) and _va_flush_result.get("ok") is False:
                    log_unified(
                        "[FINALISE_STAGE] Rating V2 VA flush deferred: "
                        f"{_va_flush_result.get('error') or 'unknown error'}"
                    )
                    continue
                _pending_by_artist[_pending_artist] = [
                    _album for _album in _pending_albums if _album not in _flush
                ]
                _flushed += len(_flush)
            if _flushed:
                log_unified(
                    f"[FINALISE_STAGE] Rating V2: finalised {_flushed} pending "
                    "VA album(s) before file/Navidrome sync"
                )
            _va_result = sync_v2_stars_to_files_and_navidrome(
                artist=_va_artist_scope,
                album=_va_album_scope,
                write_file_tags=bool(
                    _apply_cfg.get("write_file_tags", _sr_cfg.get("write_file_tags"))
                ),
                sync_navidrome=bool(
                    _apply_cfg.get("sync_navidrome", _sr_cfg.get("sync_navidrome"))
                ),
            )
            if not isinstance(_va_result, dict):
                _va_result = {}
            if _va_result.get("ok") is False:
                log_unified(
                    "[FINALISE_STAGE] Rating V2 skipped syncing committed VA stars: "
                    f"{_va_result.get('error') or 'unknown error'}"
                )
            else:
                log_unified(
                    "[FINALISE_STAGE] Rating V2: synced committed VA stars to files/Nav "
                    f"once — files={_va_result.get('files', 0)}, "
                    f"navidrome={_va_result.get('navidrome', 0)}, "
                    f"queued={_va_result.get('navidrome_queued', 0)}, "
                    f"backlog={_va_result.get('navidrome_backlog', 0)}"
                )
        if (
            _v2_active
            and not _v2_deferred_to_scan_end
            and not options.get("metadata_only")
            and not _va_scope
        ):
            from services.popularity.rating_v2.service import run_rating_v2

            # Scope the WRITE half to what this scan processed, while
            # ``run_rating_v2`` still loads the whole library for age cohorts
            # and artist percentiles. A single-album scan would otherwise
            # rewrite every diagnostic row and retag unrelated tracks.
            #
            # ⚠️ A RESUMED scan can have ZERO new results (every artist before
            # the resume point is skipped). V1 must not be the only engine that
            # then writes stars, so V2 still runs — scoped from the scan options
            # when there are no results, and library-wide when there is no
            # explicit scope either.
            _v2_scope_artist: str | None = None
            _v2_scope_album: str | None = None
            if results:
                _v2_pairs = {
                    (
                        str(r.get("album_artist") or r.get("artist") or "").strip(),
                        str(r.get("album") or "").strip(),
                    )
                    for r in results
                }
                _v2_artists = {artist for artist, _album in _v2_pairs if artist}
                _v2_albums = {album for _artist, album in _v2_pairs if album}
                _v2_scope_artist = (
                    next(iter(_v2_artists)) if len(_v2_artists) == 1 else None
                )
                _v2_scope_album = (
                    next(iter(_v2_albums)) if len(_v2_albums) == 1 else None
                )
            else:
                _v2_scope_artist = str(options.get("artist_filter") or "").strip() or None
                _v2_scope_album = str(options.get("album_filter") or "").strip() or None
                log_unified(
                    "[FINALISE_STAGE] No new tracks in this pass (resumed scan) — "
                    "Rating V2 still owns the final stars"
                )
            _sr_cfg = get_star_resync_config()
            _apply_cfg = _v2_cfg.get("apply") or {}
            _v2_result = _run_v2_with_retry(
                artist=_v2_scope_artist,
                album=_v2_scope_album,
                apply=True,
                write_file_tags=bool(
                    _apply_cfg.get("write_file_tags", _sr_cfg.get("write_file_tags"))
                ),
                sync_navidrome=bool(
                    _apply_cfg.get("sync_navidrome", _sr_cfg.get("sync_navidrome"))
                ),
                config=_v2_cfg,
                persist_diagnostics=bool(
                    _apply_cfg.get("persist_diagnostics", True)
                ),
            )
            if not isinstance(_v2_result, dict):
                _v2_result = {"ok": False, "error": "Rating V2 returned no result"}
            _v2_files = _v2_result.get("file_tags") or {}
            if _v2_result.get("ok") is False:
                log_unified(
                    "[FINALISE_STAGE] Rating V2 skipped: "
                    f"{_v2_result.get('error') or 'unknown error'}"
                )
            else:
                log_unified(
                    "[FINALISE_STAGE] Rating V2: "
                    f"{_v2_result.get('changed', 0)} rating(s) changed across "
                    f"{_v2_result.get('tracks', 0)} track(s); "
                    f"files={_v2_files.get('files', 0)}, "
                    f"navidrome={_v2_files.get('navidrome', 0)}, "
                    f"queued={_v2_files.get('navidrome_queued', 0)}, "
                    f"backlog={_v2_files.get('navidrome_backlog', 0)}"
                )
    except Exception as _v2_exc:
        # ⚠️ DO NOT fall back to V1 when V2 is enabled. Falling back made a V2
        # failure invisible: V1 re-rated the album and the scan table looked
        # like V2 was simply off. Keep V1 gated and surface the real error.
        logger.error(
            "Rating V2 scan pass failed; V1 fallback is disabled",
            error=str(_v2_exc),
            exc_info=True,
        )
        log_unified(
            f"[FINALISE_STAGE] Rating V2 FAILED — V1 fallback disabled: {_v2_exc}"
        )

    try:
        from helpers.config_helpers import get_config
        from services.popularity.popularity_config import get_single_organic_floor
        _floor_score, _floor_listeners = get_single_organic_floor()
        _standout_cfg = get_standout_config() or {}
        _lz = _safe_float(_standout_cfg.get("listener_5star_z_threshold"), 1.0)
        _lz_source = "config" if "listener_5star_z_threshold" in _standout_cfg else "defaults"
        _sd_cfg = (get_config() or {}).get("single_detection") or {}
        _floor_source = "config" if isinstance(_sd_cfg, dict) and "single_organic_floor_score" in _sd_cfg else "defaults"
        if not _v2_active:
            log_unified(
                f"🧪 STAR CONFIG: organic_floor={_floor_score:g} (listeners {_floor_listeners:g}, {_floor_source}) | "
                f"listener_5star_z={_lz:g} ({_lz_source})"
            )
            _lr = _live_album_rules()
            log_unified(
                f"🎤 LIVE CONFIG: mode={_lr['mode']}, max={int(_lr['max_stars'])}★, "
                f"artist_z 5★≥{float(_lr['artist_z_star5']):.2f}/4★≥{float(_lr['artist_z_star4']):.2f}, "
                f"album_z gate={float(_lr['album_z_gate']):.2f} "
                f"({'config' if _live_album_scaling_configured() else 'defaults'})"
            )
    except Exception as exc:
        logger.debug("Star config banner failed", error=str(exc))

    if not results:
        try:
            if _essential_playlists_enabled(options) and options.get("_essential_playlists_done"):
                log_unified(
                    f"[FINALISE_STAGE] Essential collections refreshed during scan: "
                    f"{len(options['_essential_playlists_done'])} artist(s)"
                )
            # NO global playlist rebuild here. A finalise pass that produced no
            # tracks has nothing incremental to apply; the daily/manual global
            # reconciliation owns library-wide consistency.
            try:
                from services.popularity.scan_scope import global_playlists_deferred

                if not global_playlists_deferred():
                    from services.scanning.navidrome_rescan_service import (
                        flush_rescan_if_required,
                    )

                    flush_rescan_if_required("scan finalise")
            except Exception as rescan_exc:
                logger.debug("Finalise rescan flush failed", error=str(rescan_exc))
        except Exception as exc:
            logger.error("Finalisation failed on empty results", error=str(exc))
        return

    by_artist: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        artist = str(r.get("album_artist") or r.get("artist") or r.get("canonical_artist") or "Unknown")
        by_artist[artist].append(r)

    total_star_ratings = 0
    navidrome_synced = 0
    per_album_posted = bool(options.get("_per_album_posted"))

    raw_posted_keys = options.get("_per_album_posted_keys") or set()
    posted_keys = {
        (
            str(key[0]).strip().casefold(),
            str(key[1]).strip().casefold(),
        )
        for key in raw_posted_keys
        if isinstance(key, (tuple, list)) and len(key) >= 2
    }

    _featured_rows = options.get("_essential_featured_rows")
    if _featured_rows is None and _essential_playlists_enabled(options) and _essential_include_featured_enabled():
        _featured_rows = _fetch_essential_featured_rows()

    try:
        for artist, artist_results in by_artist.items():
            _artist_started = time.monotonic()
            _artist_timings: dict[str, float] = defaultdict(float)
            _artist_updated_albums: list[str] = []
            _artist_previous_genres: dict[str, set[str]] = {}
            _, _artist_max_genres = _genre_refresh_config()

            scanned_keys = {
                (
                    str(r.get("album") or "").strip().casefold(),
                    _normalise_essential_title(str(r.get("title") or "")),
                )
                for r in artist_results
            }

            artist_scores = compute_artist_scores(
                artist,
                [
                    float(r.get("popularity_score") or r.get("final_score") or 0)
                    for r in artist_results
                    if float(r.get("popularity_score") or r.get("final_score") or 0) > 0
                    and not bool(r.get("exclude_from_stats"))
                ],
                scanned_keys=scanned_keys,
            )

            try:
                _valid_scores = [float(s) for s in artist_scores if float(s or 0) > 0]
                if _valid_scores:
                    _med = median(_valid_scores)
                    _mads = [abs(s - _med) for s in _valid_scores]
                    _mad = median(_mads) if _mads else 0.0
                    _album_names = {
                        str(r.get("album") or "").strip().casefold()
                        for r in artist_results
                        if str(r.get("album") or "").strip()
                    }
                    _artist_id = _resolve_navidrome_artist_id(artist) or artist

                    with db_session() as session:
                        _db_albums = session.execute(
                            text(
                                "SELECT DISTINCT LOWER(TRIM(album)) FROM tracks "
                                "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                                "  AND album IS NOT NULL AND TRIM(album) <> ''"
                            ),
                            {"artist": artist},
                        ).fetchall() or []
                        for _row in _db_albums:
                            if _row and _row[0]:
                                _album_names.add(str(_row[0]))

                        _album_count = len(_album_names)
                        session.execute(
                            text("""
                                INSERT INTO artist_stats
                                    (artist_id, artist_name, album_count, track_count, last_updated,
                                     mean_popularity, median_popularity, popularity_stddev, popularity_mad)
                                VALUES (:artist_id, :artist_name, :album_count, :track_count, :last_updated,
                                        :mean, :median, :stddev, :mad)
                                ON CONFLICT (artist_id) DO UPDATE SET
                                    artist_name = EXCLUDED.artist_name,
                                    album_count = EXCLUDED.album_count,
                                    track_count = EXCLUDED.track_count,
                                    last_updated = EXCLUDED.last_updated,
                                    mean_popularity = EXCLUDED.mean_popularity,
                                    median_popularity = EXCLUDED.median_popularity,
                                    popularity_stddev = EXCLUDED.popularity_stddev,
                                    popularity_mad = EXCLUDED.popularity_mad
                            """),
                            {
                                "artist_id": _artist_id,
                                "artist_name": artist,
                                "album_count": _album_count,
                                "track_count": len(_valid_scores),
                                "last_updated": datetime.now().isoformat(),
                                "mean": mean(_valid_scores),
                                "median": _med,
                                "stddev": stdev(_valid_scores) if len(_valid_scores) > 1 else 0.0,
                                "mad": _mad,
                            },
                        )
                    _stats_log = logger.debug if _v2_active else logger.info
                    _stats_log(
                        "artist_stats updated",
                        artist=artist, track_count=len(_valid_scores), median=_med,
                    )
            except Exception as exc:
                logger.warning("artist_stats persist failed", artist=artist, error=str(exc))

            by_album: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in artist_results:
                album = str(r.get("album") or "Unknown")
                by_album[album].append(r)

            for album, album_results in by_album.items():
                if (artist.strip().casefold(), album.strip().casefold()) in posted_keys:
                    continue
                # The in-memory rows still carry the genres as LOADED (the genre
                # writers update the database), so this is the previous state
                # used to union old and new genres.
                _artist_previous_genres[album] = _playlist_genres_from_rows(
                    album_results, max_genres=_artist_max_genres
                )
                if _v2_active:
                    # V2 already rated this scan. Keep the album in the playlist
                    # refresh set, but do not run V1's rating rules over it.
                    _artist_updated_albums.append(album)
                    continue
                _posted = post_album_star_ratings(
                    album_results=album_results,
                    artist=artist,
                    artist_scores=artist_scores,
                    options=options,
                )
                total_star_ratings += _posted.get("star_ratings", 0)
                navidrome_synced += _posted.get("navidrome_synced", 0)
                for _timing_key, _timing_value in (_posted.get("timings") or {}).items():
                    _artist_timings[_timing_key] += float(_timing_value or 0.0)
                if int(_posted.get("star_ratings") or 0) > 0:
                    _artist_updated_albums.append(album)

            if _essential_playlists_enabled(options):
                _done_artists = {
                    str(value).strip().casefold()
                    for value in (options.get("_essential_playlists_done") or set())
                }
                if artist.strip().casefold() not in _done_artists:
                    _essential_started = time.monotonic()
                    _sync_essential_playlist(
                        artist,
                        artist_scores=artist_scores,
                        featured_rows=_featured_rows,
                    )
                    _artist_timings["essential_playlist"] += (
                        time.monotonic() - _essential_started
                    )

            if _artist_updated_albums and _genre_playlists_active():
                refresh_genre_playlists_for_albums(
                    artist,
                    _artist_updated_albums,
                    previous_genres_by_album=_artist_previous_genres,
                    timings=_artist_timings,
                )

            _artist_timings["total"] = time.monotonic() - _artist_started
            logger.info(
                "[FINALISE_TIMING]",
                artist=artist,
                **{key: round(value, 3) for key, value in _artist_timings.items()},
            )
            log_scan_detail(
                f"[FINALISE_TIMING] artist='{artist}' "
                f"ratings={_artist_timings.get('ratings', 0.0):.2f}s "
                f"persistence={_artist_timings.get('persistence', 0.0):.2f}s "
                f"file_tags={_artist_timings.get('file_tags', 0.0):.2f}s "
                f"navidrome_ratings={_artist_timings.get('navidrome_ratings', 0.0):.2f}s "
                f"essential_playlist={_artist_timings.get('essential_playlist', 0.0):.2f}s "
                f"affected_genres={_artist_timings.get('affected_genres', 0.0):.2f}s "
                f"genre_playlist_refresh={_artist_timings.get('genre_playlist_refresh', 0.0):.2f}s "
                f"total={_artist_timings['total']:.2f}s"
            )

        try:
            from services.popularity.scan_scope import global_playlists_deferred

            if not global_playlists_deferred():
                _isrc_updated, _isrc_affected = _sync_isrc_popularity()
                if _isrc_updated:
                    invalidate_genre_playlist_rows()
                    if (
                        options.get("force")
                        and not options.get("metadata_only")
                        and _isrc_affected
                    ):
                        _isrc_keys = {
                            (str(item.get("artist") or "").strip(),
                             str(item.get("album") or "").strip())
                            for item in _isrc_affected
                            if str(item.get("artist") or "").strip()
                            and str(item.get("album") or "").strip()
                        }
                        log_unified(
                            f"ISRC metadata changed for {_isrc_updated} track(s); "
                            f"recalculating {len(_isrc_keys)} affected album(s)…"
                        )
                        _recalculated = 0
                        _failed = 0
                        try:
                            from services.popularity.star_resync_service import (
                                resync_star_ratings,
                            )

                            for _isrc_artist, _isrc_album in sorted(_isrc_keys):
                                try:
                                    _res = resync_star_ratings(
                                        artist=_isrc_artist,
                                        album=_isrc_album,
                                        write_file_tags=options.get("write_file_tags"),
                                        sync_navidrome=options.get("sync_navidrome", True),
                                    )
                                    if _res.get("ok"):
                                        _recalculated += int(
                                            _res.get("changed") or 0
                                        ) or 1
                                    else:
                                        _failed += 1
                                except Exception as _isrc_rr_exc:
                                    _failed += 1
                                    logger.warning(
                                        "ISRC forced re-rating failed",
                                        artist=_isrc_artist,
                                        album=_isrc_album,
                                        error=str(_isrc_rr_exc),
                                    )
                        except Exception as _isrc_resync_exc:
                            logger.warning(
                                "ISRC forced re-rating unavailable",
                                error=str(_isrc_resync_exc),
                            )
                        if _failed:
                            log_unified(
                                f"ISRC recalculation incomplete: "
                                f"{_recalculated} recalculated, {_failed} failed"
                            )
                        else:
                            log_unified(
                                f"ISRC recalculation complete: "
                                f"{_isrc_updated} track(s), "
                                f"{len(_isrc_keys)} album(s) re-rated"
                            )
                    else:
                        log_unified(
                            f"[FINALISE_STAGE] ISRC sync: {_isrc_updated} track(s) updated; "
                            f"affected star ratings will be recalculated during the next rating pass"
                        )
                # Vocalist collections span projects, so they are reconciled
                # once per scan (not per artist) and only for a real pass.
                if results:
                    try:
                        _refresh_all_essential_vocalist_collections()
                    except Exception as vocalist_exc:
                        logger.debug(
                            "Essential vocalist refresh failed",
                            error=str(vocalist_exc),
                        )
        except Exception as exc:
            logger.warning("ISRC sync commit failed", error=str(exc))

        # Normal finalisation ends here. Library-wide playlist reconciliation
        # belongs to the daily/manual global rebuild — not to every artist.
        try:
            from services.popularity.scan_scope import global_playlists_deferred

            if not global_playlists_deferred():
                from services.scanning.navidrome_rescan_service import (
                    flush_rescan_if_required,
                )

                flush_rescan_if_required("scan finalise")
        except Exception as rescan_exc:
            logger.debug("Finalise rescan flush failed", error=str(rescan_exc))

    except Exception as exc:
        logger.error("Finalisation loop failed", error=str(exc))
        log_unified(f"[FINALISE_STAGE] Finalisation loop failed ({exc})")

    if per_album_posted:
        total_star_ratings = sum(1 for r in results if (r.get("stars") or 0) > 0)

    if _v2_active:
        if _v2_result.get("ok") is False:
            log_unified(
                "[FINALISE_STAGE] Rating V2 summary — SKIPPED: "
                f"{_v2_result.get('error') or 'unknown error'}"
            )
        elif not _v2_result:
            log_unified(
                "[FINALISE_STAGE] Rating V2 summary — not run (no rating work this pass)"
            )
        else:
            _v2_files = _v2_result.get("file_tags") or {}
            _v2_hist = (_v2_result.get("star_histogram") or {}).get("after") or {}
            _v2_diag = _v2_result.get("diagnostic_counts") or {}
            _v2_preserved = sum(
                int(_v2_diag.get(_key, 0) or 0)
                for _key in (
                    "NO_LB_DATA", "LOW_LB_COVERAGE", "LB_VERSION_COLLISION",
                    "OVERRIDE_MANUAL",
                )
            )
            log_unified(
                "[FINALISE_STAGE] Rating V2 summary — "
                f"changed={_v2_result.get('changed', 0)}, "
                f"tracks={_v2_result.get('tracks', 0)}, "
                f"preserved={_v2_preserved}, "
                f"5★: {_v2_hist.get(5, 0)}, 4★: {_v2_hist.get(4, 0)}, "
                f"3★: {_v2_hist.get(3, 0)}, 2★: {_v2_hist.get(2, 0)}, "
                f"1★: {_v2_hist.get(1, 0)}, "
                f"files={_v2_files.get('files', 0)}, "
                f"navidrome={_v2_files.get('navidrome', 0)}"
            )
    else:
        log_unified(f"[FINALISE_STAGE] Star ratings assigned: {total_star_ratings}")
        log_unified(f"[FINALISE_STAGE] Navidrome syncs: {navidrome_synced}")

        star_counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
        for r in results:
            s = r.get("stars", 0) or 0
            if 1 <= s <= 5:
                star_counts[s] += 1

        log_unified(
            f"[FINALISE_STAGE] Star distribution — 5★: {star_counts[5]}, 4★: {star_counts[4]}, 3★: {star_counts[3]}, 2★: {star_counts[2]}, 1★: {star_counts[1]}",
        )
    return None

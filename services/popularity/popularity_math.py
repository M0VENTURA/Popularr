"""Pure popularity scoring and statistics helpers.

This module should not import API clients or database modules.
"""

from __future__ import annotations

import bisect
import math
import re
from datetime import datetime
from statistics import mean, median, stdev
from typing import Any

from services.popularity.popularity_config import resolve_weights

Z_SCORE_MIDPOINT = 50.0
Z_SCORE_TO_POPULARITY_SCALE = 16.7
# Minimum album spread (MAD*1.4826) when re-mapping a track's raw score to an
# album-relative popularity.
ALBUM_RELATIVE_MIN_SPREAD = 8.0
# Minimum number of valid album scores needed before album-relative re-mapping.
ALBUM_RELATIVE_MIN_ALBUM_TRACKS = 3


# -- Shared fuzzy string similarity -----------------------------------------
try:  # C-speed token-set matching; difflib fallback keeps CI working
    from rapidfuzz import fuzz as _fuzz  # type: ignore[import-untyped]
    _HAVE_RAPIDFUZZ = True
    _fuzz = _fuzz
except Exception:
    _HAVE_RAPIDFUZZ = False
    _fuzz = None
from difflib import SequenceMatcher as _SequenceMatcher


def fuzzy_match_score(str1: str, str2: str) -> float:
    """Token-aware string similarity on a 0-1 scale (shared helper)."""
    if not str1 or not str2:
        return 0.0
    if str1 == str2:
        return 1.0
    if _HAVE_RAPIDFUZZ:
        return _fuzz.token_set_ratio(str1, str2) / 100.0
    return _SequenceMatcher(None, str1, str2).ratio()


ADAPTIVE_MIN_SPREAD_FRACTION = 0.10
Z_SCORE_LOGISTIC_K = Z_SCORE_TO_POPULARITY_SCALE / 25.0
LOG_SCALE_MULTIPLIER = 16.0

#: Listener count that reaches Last.fm score 100 on the ABSOLUTE curve.
#:
#: The old curve (``16 * log10(n)``) saturated at ~1.78M listeners, so every
#: track from a 1.8M-listener album track to a 64M-listener global hit scored
#: exactly 100 — the reported "The Unforgiven II / Just Like Heaven /
#: Comfortably Numb → LF: 100.0" rows. Extending the reference to 100M keeps
#: the whole top of the catalogue ordered and leaves headroom above 1M.
LASTFM_SCORE_LISTENER_CEILING = 100_000_000
_LASTFM_SCORE_LOG_DENOMINATOR = math.log10(LASTFM_SCORE_LISTENER_CEILING)

#: A Last.fm result with listeners but NO playcount is lower-confidence: it can
#: still rank, but it cannot claim the full-confidence ceiling.
LISTENER_ONLY_LASTFM_CEILING = 85.0


#: Log-space noise floors for the robust listener z.  On a UNIFORM album (all
#: counts near-identical) the MAD collapses toward zero, so tiny scrobble gaps
#: would otherwise become enormous z values.  Mirrors
#: ``popularity_zscore.LOG_LISTENER_Z_MIN_SIGMA`` / ``_RELATIVE_SIGMA``.
LOG_LISTENER_Z_MIN_SPREAD = 0.05
LOG_LISTENER_Z_RELATIVE_SPREAD = 0.02
SINGLE_BOOST_FADE_START = 60.0
SINGLE_BOOST_FADE_END = 92.0
LOG_RATIO_DIVERGENCE_THRESHOLD = 0.85
LOG_RATIO_MIN_ALBUM_TRACKS = 3
LOG_RATIO_REJECT_LF_MIN_LB = 50
LOG_RATIO_REJECT_LB_MIN_LF = 100


def fmt_count(count: Any) -> str:
    """Format a listener/listen count compactly (14201 -> '14.2k')."""
    try:
        value = float(count or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return f"{value:.0f}"


def single_boost_fade(score: float) -> float:
    """Return the boost multiplier taper for a raw combined score."""
    if score <= SINGLE_BOOST_FADE_START:
        return 1.0
    if score >= SINGLE_BOOST_FADE_END:
        return 0.0
    return 1.0 - (score - SINGLE_BOOST_FADE_START) / (SINGLE_BOOST_FADE_END - SINGLE_BOOST_FADE_START)


def calculate_track_zscore(score: float, mean_value: float, stddev: float) -> float:
    """Calculate z-score for a track relative to a reference distribution."""
    if stddev and stddev > 0:
        return (score - mean_value) / stddev
    return 0.0


def zscore_to_popularity(z_score: float) -> float:
    """Convert z-score to a 0-100 popularity score with a soft ceiling."""
    if z_score <= 0:
        return min(100.0, max(0.0, Z_SCORE_MIDPOINT + (z_score * Z_SCORE_TO_POPULARITY_SCALE)))
    score = 100.0 / (1.0 + math.exp(-Z_SCORE_LOGISTIC_K * z_score))
    return min(100.0, max(0.0, score))


def calculate_robust_zscore(
    score: float,
    reference_scores: list[float],
    min_count: int = ALBUM_RELATIVE_MIN_ALBUM_TRACKS,
    min_spread: float = ALBUM_RELATIVE_MIN_SPREAD,
) -> tuple[float, float]:
    """Robust z-score (median + scaled-MAD) against a reference distribution."""
    valid = [float(s) for s in (reference_scores or []) if float(s or 0) > 0]
    if len(valid) < min_count:
        return 0.0, 0.0
    ref_median = median(valid)
    mad = median([abs(v - ref_median) for v in valid])
    spread = max(mad * 1.4826, min_spread, ADAPTIVE_MIN_SPREAD_FRACTION * ref_median)
    if spread <= 0:
        return 0.0, 0.0
    return (float(score) - ref_median) / spread, spread


def calculate_robust_log_zscore(count: float, counts: list[float]) -> float:
    """Outlier-resistant z-score of a listener/listen count within its album.

    ⭐⭐ WHY MEDIAN + MAD IN LOG SPACE, NOT MEAN + STDEV.

    Listener counts are heavy-tailed: one runaway hit swamps its album.  With a
    mean/stdev reference a 2,000,000-listener single against ~30,000-listener
    album tracks raises the mean to ~200,000 and the standard deviation to
    ~550,000, so EVERY other track lands at z ≈ -0.3 and is scored below the
    midpoint no matter how popular it actually is ("Barbie Girl throws the
    z-score off for the rest of the album").  The median and the MAD do not
    move with a single extreme value, so the album's typical track stays at
    z ≈ 0 and the tracks around it keep their real differences.

    ``log1p`` keeps the scale proportional (4x listeners is a fixed distance,
    not an ever-growing one) and the floors stop a near-uniform album from
    turning measurement noise into a huge z.  Fewer than three positive counts
    carry no distribution — return 0.0.
    """
    logs = [math.log1p(float(c)) for c in (counts or []) if float(c or 0) > 0]
    if len(logs) < 3:
        return 0.0
    center = median(logs)
    mad = median([abs(value - center) for value in logs])
    if mad <= 0:
        # A perfectly uniform album has no outlier signal at all.
        return 0.0
    spread = max(
        mad * 1.4826,
        LOG_LISTENER_Z_MIN_SPREAD,
        LOG_LISTENER_Z_RELATIVE_SPREAD * abs(center),
    )
    if spread <= 0:
        return 0.0
    return (math.log1p(float(count or 0)) - center) / spread


def _remap_relative_popularity(raw_score: float, reference_scores: list[float]) -> float:
    """Shared robust-z re-map of a raw score against a reference distribution."""
    if raw_score is None or float(raw_score) <= 0:
        return float(raw_score or 0)
    valid = [float(s) for s in (reference_scores or []) if float(s or 0) > 0]
    if len(valid) < ALBUM_RELATIVE_MIN_ALBUM_TRACKS:
        return float(raw_score)
    reference_median = median(valid)
    mad = median([abs(v - reference_median) for v in valid])
    spread = max(mad * 1.4826, ALBUM_RELATIVE_MIN_SPREAD)
    if spread <= 0:
        return float(raw_score)
    z = (float(raw_score) - reference_median) / spread
    return zscore_to_popularity(z)


def apply_album_relative_popularity(raw_score: float, album_scores: list[float]) -> float:
    """Re-map a raw popularity score relative to its ALBUM's distribution."""
    return _remap_relative_popularity(raw_score, album_scores)


def apply_track_artist_relative_popularity(raw_score: float, artist_scores: list[float]) -> float:
    """Re-map a raw popularity score relative to a TRACK ARTIST's distribution."""
    return _remap_relative_popularity(raw_score, artist_scores)


def reanchor_scores_to_album_relative(rows: list[tuple[str, float]]) -> list[float]:
    """Re-anchor stored ``(album, score)`` rows onto the album-relative scale.

    NOTE: the annotation previously read ``list[tuple[str, str, float]]`` while
    the body unpacks two-tuples, matching what ``compute_artist_scores`` in the
    finalise stage actually passes. The annotation is corrected here; behaviour
    is unchanged.
    """
    by_album: dict[str, list[float]] = {}
    for _album, _score in (rows or []):
        _s = float(_score or 0)
        if _s > 0:
            by_album.setdefault(str(_album or ""), []).append(_s)
    reanchored: list[float] = []
    for _album, _score in (rows or []):
        _s = float(_score or 0)
        if _s <= 0:
            continue
        reanchored.append(
            apply_album_relative_popularity(_s, by_album.get(str(_album or "")) or [])
        )
    return reanchored


# ---------------------------------------------------------------------------
# 3-step album scaling model (M_peak -> A_skew -> R_eff)
# ---------------------------------------------------------------------------

def age_skew_multiplier(
    album_year: float | int | None,
    current_year: int,
    peak_year: float | int | None = None,
) -> float:
    """Return the age-skew multiplier ``A_skew`` for an album."""
    y_album = float(album_year or 0)
    if y_album <= 0 or current_year <= 0:
        return 1.0
    y_peak = float(peak_year or 0)
    if y_peak > 0:
        if y_album > y_peak:
            years_since = max(1, int(current_year) - int(y_album))
            return 1.0 + 0.35 * math.log2(1.0 + 3.0 / years_since)
        if y_album < y_peak:
            return 1.0 + 0.15 * min(1.0, (y_peak - y_album) / 20.0)
    return 1.0


def effective_album_ratio(effective_median: float, m_peak: float) -> float:
    """Return ``R_eff`` -- where the album sits on the artist's career curve."""
    if not m_peak or float(m_peak) <= 0:
        return 1.0
    return min(1.0, max(0.0, float(effective_median) / float(m_peak)))


# ---------------------------------------------------------------------------
# Album standout RATIOS (shape-of-popularity test for 5★)
# ---------------------------------------------------------------------------
#
# Why ratios rather than z-scores or raw counts
# ---------------------------------------------
# A z-score answers "how many standard deviations above the mean is this
# track?" -- and on a SMALL, FLAT album it answers that misleadingly, because
# the spread (sigma/MAD) also shrinks. A 3-listener gap on an album whose
# counts are 8..14 produces a perfectly respectable z-score even though the
# listener numbers are indistinguishable from noise and the "top" track is
# only 7% ahead of the runner-up.
#
# Ratios (multipliers) measure the SHAPE of the album's popularity and are
# scale-free: "is #1 three times the median?" means the same thing whether the
# artist has 100 listeners or 10 million. A genuine standout eclipses the rest
# of the album; a flat album has no standout at any magnitude.
#
# Three independent multipliers, each answering a different question:
#
#   1. Runner-up gap  (top / #2)      -- is #1 separated from its nearest rival?
#      A true standout typically sits 1.5x-2.0x clear of the runner-up.
#      Near 1.0x means the top two are a tie (no standout).
#
#   2. Baseline       (top / median)  -- how far above the album's "standard
#      fare" is it? A genuine hit usually runs 3x-5x the album median.
#
#   3. Spread         (top / bottom)  -- total dynamic range of the album. On a
#      studio album with a hit and unpopular deep cuts this is routinely
#      10x-50x; on a uniformly-unlistened album it collapses toward 1x.
#
# Reference case (Anti-Flag, acoustic album; counts 14, 13, 13, ~11 median, 8):
#   runner-up 14/13 = 1.07x   baseline 14/11 = 1.27x   spread 14/8 = 1.75x
#   -> all three fail, correctly: that album has no standout.


#: Minimum usable counts before the ratio test is meaningful at all. Below
#: this the gate is INCONCLUSIVE and must not block a rating.
ALBUM_RATIO_MIN_COUNTS = 3


def album_standout_ratios(
    counts: list[float] | list[int] | None,
) -> dict[str, float]:
    """Return the three standout multipliers for one album's listener counts.

    Returns an empty dict when fewer than ``ALBUM_RATIO_MIN_COUNTS`` positive
    counts are available — the caller must treat that as "inconclusive" and
    NOT as a failure, so thin data can never suppress a rating.

    Keys:
        ``top``/``runner_up``/``median``/``floor``  the raw counts behind each
        ratio, so a log line can show the actual numbers a decision used.
        ``runner_up_ratio``/``median_ratio``/``floor_ratio``  the multipliers.
    """
    valid = sorted(
        (float(c) for c in (counts or []) if float(c or 0) > 0),
        reverse=True,
    )
    if len(valid) < ALBUM_RATIO_MIN_COUNTS:
        return {}

    top = valid[0]
    runner_up = valid[1]
    med = float(median(valid))
    floor = valid[-1]

    return {
        "top": top,
        "runner_up": runner_up,
        "median": med,
        "floor": floor,
        "n": float(len(valid)),
        "runner_up_ratio": (top / runner_up) if runner_up > 0 else 0.0,
        "median_ratio": (top / med) if med > 0 else 0.0,
        "floor_ratio": (top / floor) if floor > 0 else 0.0,
    }


def album_ratio_standout(
    count: float,
    counts: list[float] | list[int] | None,
    *,
    runner_up_min: float = 1.5,
    median_min: float = 3.0,
    floor_min: float = 10.0,
    min_passed: int = 3,
) -> tuple[bool, str, dict[str, float]]:
    """Is ``count`` a RATIO standout within ``counts``?

    The candidate must BE the album's top track: the multipliers describe the
    distance between #1 and the rest, so any other track is ineligible by
    definition. (This is also what stops a flat album from minting several
    5★ tracks — only one track can be the top.)

    ``min_passed`` is how many of the three multipliers must be satisfied;
    ``3`` (the default) means all of them. It exists so the three tests can be
    relaxed independently without adding three separate switches.

    Returns ``(ok, reason, ratios)``. ``ok`` is True when the data is
    INCONCLUSIVE (fewer than three counts), so a short album is never
    penalised for lacking a distribution to measure.
    """
    ratios = album_standout_ratios(counts)
    if not ratios:
        return True, "ratio_inconclusive(too_few_counts)", {}

    try:
        cand = float(count or 0)
    except (TypeError, ValueError):
        return True, "ratio_inconclusive(bad_count)", ratios

    top = float(ratios.get("top") or 0)
    if cand <= 0 or top <= 0:
        return True, "ratio_inconclusive(no_counts)", ratios

    # The ratios are a property of the album's #1 track.
    if cand < top:
        return False, f"ratio_not_album_top({cand:.0f}<{top:.0f})", ratios

    checks = (
        ("runner_up", float(ratios["runner_up_ratio"]), float(runner_up_min)),
        ("median", float(ratios["median_ratio"]), float(median_min)),
        ("floor", float(ratios["floor_ratio"]), float(floor_min)),
    )
    passed = [name for name, value, minimum in checks if value >= minimum]
    needed = max(1, min(int(min_passed or 1), len(checks)))

    detail = ", ".join(
        f"{name}={value:.2f}x/{minimum:.2f}x" for name, value, minimum in checks
    )

    if len(passed) >= needed:
        return True, f"ratio_standout({detail})", ratios
    failed = [name for name, value, minimum in checks if value < minimum]
    return False, f"ratio_flat({len(passed)}/{needed} passed; failed={','.join(failed)}; {detail})", ratios


def calculate_lastfm_popularity_score(listeners: int, artist_max_listeners: int = 0) -> float:
    """Calculate normalized Last.fm popularity from listener count.

    The absolute curve reaches 100 at ``LASTFM_SCORE_LISTENER_CEILING`` (100M)
    rather than the old ~1.78M, so very popular tracks keep their ordering
    instead of all tying at 100.
    """
    if listeners is None or listeners <= 0:
        return 0.0
    if artist_max_listeners and artist_max_listeners > 0:
        return min(100.0, max(0.0, (listeners / artist_max_listeners) * 100.0))
    return min(
        100.0,
        max(
            0.0,
            100.0 * math.log10(listeners + 1) / _LASTFM_SCORE_LOG_DENOMINATOR,
        ),
    )


def calculate_lastfm_zscore_popularity(
    listeners: int,
    playcount: int,
    album_listeners_list: list[int],
    album_playcounts_list: list[int],
) -> float:
    """Last.fm popularity from the track's standing within its album.

    The album reference is a ROBUST (median + MAD) z in log space, so a
    runaway hit does not widen the spread enough to push every sibling below
    the midpoint.  A two-track album has no robust distribution; it keeps the
    symmetric mean/stdev z, and a single-track album uses the absolute log
    scale.
    """
    valid_listeners = [int(x or 0) for x in album_listeners_list if x is not None and int(x or 0) > 0]
    if not valid_listeners:
        return calculate_lastfm_popularity_score(listeners)
    if len(valid_listeners) < 2:
        return calculate_lastfm_popularity_score(listeners, max(valid_listeners))
    if len(valid_listeners) >= 3:
        # ⭐ Robust (median + MAD, log space): one runaway hit must not widen the
        # reference so far that every sibling is pushed below the midpoint.
        z = calculate_robust_log_zscore(float(listeners or 0), valid_listeners)
        return zscore_to_popularity(z)
    # Two tracks are not a distribution to be robust about; the symmetric
    # mean/stdev z is the honest answer and maps them to ~38 / ~62.
    listener_mean = mean(valid_listeners)
    listener_std = stdev(valid_listeners)
    z = calculate_track_zscore(float(listeners or 0), listener_mean, listener_std)
    return zscore_to_popularity(z)


def calculate_listenbrainz_popularity_score(listen_count: int) -> float:
    """Calculate normalized ListenBrainz popularity from global listen count."""
    if listen_count is None or listen_count <= 0:
        return 0.0
    return min(100.0, math.log10(listen_count + 1) * LOG_SCALE_MULTIPLIER)


def reconcile_listenbrainz_score(
    listenbrainz_listens: int | float | None,
    listenbrainz_score: float | None,
) -> float:
    """Make a stored ListenBrainz (listens, score) pair self-consistent.

    ⭐⭐ A SCORE OF ZERO BESIDE A REAL LISTEN COUNT IS A CONTRADICTION.
    ``listenbrainz_score`` is a pure function of ``listenbrainz_listens``
    (``16 * log10(n + 1)``, capped at 100), so the two columns cannot disagree
    unless they were written at different times. They were: the score is
    computed during scoring, and a later pass (the album-tracklist prefetch)
    can backfill the listen count — after which ``popularity_frozen`` stops any
    rescore, and the contradiction is permanent.

    Measured on "Triple J's Hottest 100 (1996)": Bush's "Comedown" stored
    500,794 listens with score **0.0**, and "Swallowed" 545,750 with **0.0**,
    while the other 16 rows carrying a count matched the formula exactly. Each
    of those two lost ListenBrainz's whole 30% weight from its blend.

    This RECOMPUTES the score from the count rather than discarding the record.
    The count is the real measurement; throwing away 500k listens to "reject a
    malformed row" would lose more signal than it protects. A score that is
    already positive, or a row with no listen count at all, is returned
    unchanged — so this can only ever repair, never lower, a score.
    """
    listens = int(listenbrainz_listens or 0)
    score = float(listenbrainz_score or 0)
    if listens <= 0 or score > 0:
        return score
    return round(calculate_listenbrainz_popularity_score(listens), 3)


def album_prominence_score(
    lastfm_listeners: int,
    listenbrainz_listens: int,
    *,
    lf_weight: float = 0.55,
    lb_weight: float = 0.45,
) -> float:
    """Return a log-scaled 0-100 prominence score for an album/track."""
    lf = int(lastfm_listeners or 0)
    lb = int(listenbrainz_listens or 0)
    if lf <= 0 and lb <= 0:
        return 0.0
    lf_score = calculate_lastfm_popularity_score(lf, 0)
    lb_score = calculate_listenbrainz_popularity_score(lb)
    if lf_score <= 0 and lb_score <= 0:
        return 0.0
    total_w = 0.0
    weighted = 0.0
    if lf_score > 0:
        weighted += lf_score * lf_weight
        total_w += lf_weight
    if lb_score > 0:
        weighted += lb_score * lb_weight
        total_w += lb_weight
    if total_w <= 0:
        return 0.0
    return min(100.0, max(0.0, weighted / total_w))


def playlist_popularity_score(
    lastfm_listeners: int,
    listenbrainz_listens: int,
) -> float:
    """Cross-album popularity score for ORDERING a playlist, most popular first.

    ⭐⭐ WHY THIS IS NOT ``album_prominence_score``
    ----------------------------------------------
    ``album_prominence_score`` is the era BENCHMARK measure, and both of its
    defining properties are wrong for ordering. Both were MEASURED as defects in
    the genre playlists:

    1. **It renormalises the weights over whichever signals are present, which
       rewards MISSING data.** An absent signal is dropped (no penalty) while a
       present-but-low one is averaged in (a penalty), so a track with MORE
       listens on BOTH sources ranked BELOW one with less: 5,000,000 LF with no
       ListenBrainz scored 100.0, while 9,000,000 LF + 10,000 LB scored only
       **83.8**; and 200,000 LF + 5,000 LB (73.3) ranked below 200,000 LF with
       no LB data (84.8).
    2. **Its 0-100 clamp saturates.** ``log10(n+1) * 16`` reaches 100 at about
       1.78M Last.fm listeners, so every mainstream track tied at exactly
       100.0 and the order among them fell through to the album-relative
       ``stars``/stored score and then the TITLE — reintroducing the very
       album-context ranking the prominence mode exists to remove.

    This function takes the **maximum** of the two UNBOUNDED log scores, which
    is the strongest evidence either source gives about the track:

    * **monotonic** — if A >= B on both sources then score(A) >= score(B), so a
      more popular track can never sort below a less popular one;
    * **non-saturating** — the log is never clamped, so there is no mass tie;
    * **imputation-free** — an absent signal contributes 0, so it can neither
      lift a track above its known signal (the renormalisation bug) nor drag it
      below it.

    The two platforms cover different populations, so a track that is huge on
    either one is popular; ``max`` also means a weak count on one source can
    never outvote a strong count on the other for the SAME track.

    Returns 0.0 when neither source has a count, so the caller can fall back to
    the stored score instead of sinking the track.
    """
    lf = int(lastfm_listeners or 0)
    lb = int(listenbrainz_listens or 0)
    if lf <= 0 and lb <= 0:
        return 0.0
    lf_score = math.log10(lf + 1) * LOG_SCALE_MULTIPLIER if lf > 0 else 0.0
    lb_score = math.log10(lb + 1) * LOG_SCALE_MULTIPLIER if lb > 0 else 0.0
    return max(lf_score, lb_score)


def cross_album_track_score(row: Any) -> float:
    """The cross-album popularity a row SORTS on: listeners, else stored score.

    ``playlist_popularity_score`` answers "how popular is this recording in the
    wider world?" and returns 0.0 when neither provider has a count. 0.0 is not
    a score — it means NO MEASUREMENT — so it must fall through to the stored
    score rather than sink the track to the bottom of its star tier. The stored
    chain mirrors ``finalise_stage._effective_order_score``'s fallback so the
    artist page and the generated playlists cannot disagree about it.
    """
    prominence = playlist_popularity_score(
        int(_as_number(row_get(row, "lastfm_listeners"))),
        int(_as_number(row_get(row, "listenbrainz_listens"))),
    )
    if prominence > 0:
        return prominence
    return max(
        _as_number(row_get(row, "popularity_score")),
        _as_number(row_get(row, "final_score")),
        _as_number(row_get(row, "score")),
    )


def artist_catalogue_percentile(score: float, artist_scores: list[float]) -> float:
    """Where *score* sits in the artist's WHOLE catalogue, as 0.0-1.0.

    ⭐ WHY NOT THE ALBUM. ``apply_album_relative_popularity`` normalises within
    one album, which is the right scale for "which track carried this release"
    but the wrong one for "is this one of the act's hits". A deep cut on a
    famous album outranks a genuine hit on an obscure one, because every
    album-relative score is measured against its own record's mean.

    Ranking against the artist's whole catalogue asks the question a Top Tracks
    playlist actually poses: how does this recording compare to everything else
    this act has released?

    Returns 0.0 when there is nothing to compare against, which callers must
    treat as "unknown", never as "bottom of the catalogue".

    ⚠️ THIS IS O(n) IN THE COHORT, so it must not be called in a hot loop over
    a whole library. ``artist_catalogue_percentiles`` below answers the same
    question for many tracks in one pass; prefer it when scoring a playlist.
    """
    valid = [float(s) for s in (artist_scores or []) if float(s or 0) > 0]
    if not valid:
        return 0.0
    try:
        value = float(score or 0)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    below_or_equal = sum(1 for s in valid if s <= value)
    return below_or_equal / len(valid)


def artist_catalogue_percentiles(
    scores: list[float], artist_scores: list[float]
) -> list[float]:
    """``artist_catalogue_percentile`` for MANY scores against one cohort.

    ⭐ SORTED-ONCE, BINARY-SEARCHED. The single-score version rebuilds and
    rescans the cohort on every call, which measured 309x the cost of the work
    it replaced when applied per track-genre across a library (~15 s per 60k
    tracks). Bisecting a pre-sorted cohort makes it ``O((n+m) log n)`` for n
    cohort entries and m queries.

    Returns one percentile per input, in the SAME order. Entries with no usable
    score return 0.0 ("unknown"), matching the single-score function.
    """
    valid = sorted(float(s) for s in (artist_scores or []) if float(s or 0) > 0)
    if not valid:
        return [0.0] * len(scores or [])

    out: list[float] = []
    total = len(valid)
    for score in scores or []:
        try:
            value = float(score or 0)
        except (TypeError, ValueError):
            out.append(0.0)
            continue
        if value <= 0:
            out.append(0.0)
            continue
        # ``bisect_right`` counts entries <= value, matching the single-score
        # definition exactly (including ties).
        out.append(bisect.bisect_right(valid, value) / total)
    return out


#: A track released within this many months has not yet earned the right to
#: outrank an established hit on recency alone.
NEW_TRACK_GRACE_MONTHS = 12


def recency_boost_cap(
    release_year: int | float | None,
    current_year: int,
    *,
    grace_months: int = NEW_TRACK_GRACE_MONTHS,
) -> float:
    """The MOST a track younger than the grace window may gain. 0.0 = none.

    ⭐⭐ A NEW RELEASE MUST NOT OUTRANK THE CATALOGUE ON NOVELTY.

    The recency term exists so a brand-new single is not buried by decades-old
    catalogue numbers, but it was unbounded: anything from this year could lead
    a playlist before a single listener had heard it. The rule the collection
    asked for is that a track less than ``grace_months`` old must not score
    above the act's established hits UNLESS its listener count supports it.

    So this returns a CAP, not a bonus: the recency path is clamped to it, and a
    genuinely popular new release still wins on listeners — it simply cannot win
    on being new.
    """
    try:
        year = int(release_year or 0)
    except (TypeError, ValueError):
        year = 0
    if year <= 0 or current_year <= 0:
        return 0.0
    months_old = max(0, (int(current_year) - year)) * 12
    if months_old < 12:
        # Released this year: no recency credit at all. Whatever it scores must
        # come from listeners.
        return 0.0
    if months_old < max(1, int(grace_months)):
        # Inside the grace window: a small, hard ceiling.
        return 5.0
    return 0.0


#: Title markers that mean "this is not the canonical recording". Each carries a
#: score MULTIPLIER — the value is how much of its score the version KEEPS.
#:
#: ⚠️ These are penalties, not exclusions. A demo or a remix can still be the
#: best thing an artist ever recorded, so it is demoted rather than banned; a
#: caller that wants them gone entirely should exclude them outright (the
#: eligibility filter already drops live takes).
_VERSION_PENALTIES: tuple[tuple[str, float], ...] = (
    # Re-recordings and "reinterpretations" of the act's own material.
    (r"\bre-?interpreted\b|\breinterprets?\b|\bre-?imagined\b|\breimagined\b", 0.55),
    (r"\bre-?record(?:ed|ing)\b|\bre-record\b|\bnew recording\b", 0.70),
    # Demos and early takes.
    (r"\bdemo\b|\bearly version\b|\bwork[- ]in[- ]progress\b|\brough mix\b", 0.45),
    # Remixes and alternate mixes.
    (r"\bremix(?:ed)?\b|\bre-?mix\b|\balternate (?:mix|take)\b|\bdub\b", 0.70),
    # Instrumentals and karaoke: real recordings, but not the song as released.
    (r"\binstrumental\b|\bkaraoke\b|\bbacking track\b", 0.75),
    # Reboots / reissues of the same performance.
    (r"\breboot\b|\brework(?:ed)?\b", 0.60),
)


def version_penalty(title: str) -> float:
    """Score MULTIPLIER for a non-canonical version of a track. 1.0 = canonical.

    Reported as "lower the score of demos, remixes, reboots, instrumentals and
    'reinterpreted' versions, or exclude them from Top Tracks". The multipliers
    are deliberately gentle: this demotes a demo behind the released recording
    of the same song without pretending the demo is worthless.

    The LOWEST matching multiplier wins, so a "demo remix" is treated as a demo
    rather than as only a remix.
    """
    text = str(title or "").strip()
    if not text:
        return 1.0
    multiplier = 1.0
    for pattern, keep in _VERSION_PENALTIES:
        if re.search(pattern, text, re.IGNORECASE):
            multiplier = min(multiplier, keep)
    return multiplier


def star_then_popularity_order_key(row: Any) -> tuple[Any, ...]:
    """Sort key ranking a track list ACROSS albums, most preferred first.

    Star tier LEADS, then cross-album popularity, then the stored score, then
    the title (so the order is deterministic and repeatable).

    ⭐ WHY THE TIER LEADS — the same reason ``finalise_stage._playlist_order_key``
    puts it first: stars are the signal the user curated and the number every
    surface displays, so the artist page's "Top 20" and a generated playlist
    must not disagree about what "top" means.

    ⭐⭐ WHY NOT ``artist_z_score`` (the previous key). A z-score is measured
    against the ALBUM's own spread, so a 3-track live album with uniformly
    small counts produces a perfectly respectable z for a track nobody has
    listened to. That is the documented defect behind "the live album's peak
    ranked #1 above the artist's actual global hit" — the ordering has to be
    cross-album, which ``playlist_popularity_score`` is and a z-score is not.

    ⭐⭐ WHY NOT RAW LISTENER TOTALS. Last.fm reports unique LISTENERS and
    ListenBrainz reports LISTENS — different units roughly 30x apart for the
    same recording — so summing them makes the rank ≈97% a ListenBrainz
    metric. Live coverage is also ListenBrainz-only (measured on the Anti-Flag
    report: 29 of 29 LB-only rows are live takes), so a summed rank would put
    every live cut above the studio recording it covers. Taking the MAX of the
    two log scores, as ``playlist_popularity_score`` does, keeps one provider
    per track and cannot be won by a missing signal.
    """
    return (
        -int(_as_number(row_get(row, "stars"))),
        -cross_album_track_score(row),
        -max(
            _as_number(row_get(row, "popularity_score")),
            _as_number(row_get(row, "final_score")),
            _as_number(row_get(row, "score")),
        ),
        str(row_get(row, "title") or "").casefold(),
    )


def album_prominence_median(track_rows: list[dict[str, Any]]) -> float:
    """Median album-prominence score across a set of track rows."""
    scores = [
        album_prominence_score(
            int(row_get_lf(row) or 0),
            int(row_get_lb(row) or 0),
        )
        for row in (track_rows or [])
    ]
    valid = [s for s in scores if s > 0]
    if not valid:
        return 0.0
    return median(valid)


def row_get(row: Any, key: str, default: Any = None) -> Any:
    """Best-effort column read from a dict, a mapping or a SQLAlchemy ``Row``.

    One reader for every shape, so an ordering helper cannot silently see
    ``None`` for a column the caller did supply (a ``Row`` answers ``_mapping``
    only; a plain dict does not).
    """
    if row is None:
        return default
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        try:
            return mapping[key]
        except Exception:
            return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except Exception:
        return default


def _as_number(value: Any) -> float:
    """Coerce a possibly-text column value to float (DB rows are loosely typed)."""
    try:
        if value in (None, ""):
            return 0.0
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def row_get_lf(row: Any) -> Any:
    """Best-effort ``lastfm_listeners`` read from a dict/SQLAlchemy row."""
    return row_get(row, "lastfm_listeners", 0)


def row_get_lb(row: Any) -> Any:
    """Best-effort ``listenbrainz_listens`` read from a dict/SQLAlchemy row."""
    if row is None:
        return 0
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        try:
            return mapping["listenbrainz_listens"]
        except Exception:
            return 0
    if isinstance(row, dict):
        return row.get("listenbrainz_listens", 0)
    return 0


def calculate_listenbrainz_percentile(lb_listens: int, album_lb_listens: list[int]) -> float:
    """Calculate percentile of a track within album ListenBrainz distribution."""
    if lb_listens is None or lb_listens <= 0:
        return 0.0
    valid = [x for x in (album_lb_listens or []) if x is not None and x > 0]
    if not valid:
        return 0.0
    below = sum(1 for x in valid if x < lb_listens)
    equal = sum(1 for x in valid if x == lb_listens)
    return (below + equal / 2.0) / len(valid)


def evaluate_listenbrainz_validity(
    *,
    listenbrainz_listens: int = 0,
    lastfm_listeners: int = 0,
    album_lb_listens: list[int] | None = None,
    album_lf_lb_pairs: list[tuple[int, int]] | None = None,
    is_single: bool = False,
) -> tuple[bool, list[str]]:
    """Decide whether a track's ListenBrainz count is realistic for its album."""
    if is_single:
        return True, []
    lb = int(listenbrainz_listens or 0)
    if lb <= 0:
        return True, []
    reasons: list[str] = []

    valid = [int(x) for x in (album_lb_listens or []) if int(x or 0) > 0]
    if len(valid) >= 5:
        med = median(valid)
        mad = median([abs(v - med) for v in valid])
        spread = mad * 1.4826
        if spread > 0 and lb < med - 2 * spread:
            reasons.append("lb_far_below_album_median")

    lf = int(lastfm_listeners or 0)
    if lf > 0 and not reasons:
        ratios = [
            int(a) / int(b)
            for a, b in (album_lf_lb_pairs or [])
            if int(a or 0) > 0 and int(b or 0) > 0
        ]
        if len(ratios) >= 5:
            med_ratio = median(ratios)
            if med_ratio > 0 and (lf / lb) > 10 * med_ratio:
                reasons.append("lf_lb_ratio_outlier")

    return not reasons, reasons


# -- Log-Ratio Median Deviation (Log-MAD) audit ------------------------------

def evaluate_log_ratio_deviation(
    *,
    lastfm_listeners: int = 0,
    listenbrainz_listens: int = 0,
    album_lf_lb_pairs: list[tuple[int, int]] | None = None,
    divergence_threshold: float = LOG_RATIO_DIVERGENCE_THRESHOLD,
    min_album_tracks: int = LOG_RATIO_MIN_ALBUM_TRACKS,
    reject_lf_min_lb: int = LOG_RATIO_REJECT_LF_MIN_LB,
    reject_lb_min_lf: int = LOG_RATIO_REJECT_LB_MIN_LF,
) -> str:
    """Return the Log-MAD verdict for one track against its album.

    CAVEAT: this compares a track against its album's MEDIAN log-ratio, so it
    assumes the majority of the album's provider data is accurate. When most
    tracks on a release carry cross-version-contaminated Last.fm counts, the
    median is itself contaminated and the CORRECTLY matched tracks become the
    statistical outliers. Fix provider contamination at the source rather than
    relying on this audit to catch it.
    """
    pairs = [
        (int(a or 0), int(b or 0))
        for a, b in (album_lf_lb_pairs or [])
        if int(a or 0) > 0 and int(b or 0) > 0
    ]
    if len(pairs) < min_album_tracks:
        return "VALID"
    log_ratios = [math.log10((lf + 1) / (lb + 1)) for lf, lb in pairs]
    album_median_ratio = median(log_ratios)

    lf = int(lastfm_listeners or 0)
    lb = int(listenbrainz_listens or 0)
    track_ratio = math.log10((lf + 1) / (lb + 1))
    delta = track_ratio - album_median_ratio

    if delta < -divergence_threshold and lb > reject_lf_min_lb:
        return "REJECT_LF"
    if delta > divergence_threshold and lf > reject_lb_min_lf:
        return "REJECT_LB"
    return "VALID"


def audit_album_playcounts(
    tracks: list[Any],
    divergence_threshold: float = LOG_RATIO_DIVERGENCE_THRESHOLD,
) -> list[tuple[Any, str]]:
    """Log-MAD audit of an album's Last.fm / ListenBrainz counts."""
    def _lf(t: Any) -> int:
        if isinstance(t, dict):
            return int(t.get("lastfm_listeners") or 0)
        return int(getattr(t, "lf", 0) or 0)

    def _lb(t: Any) -> int:
        if isinstance(t, dict):
            return int(t.get("listenbrainz_listens") or 0)
        return int(getattr(t, "lb", 0) or 0)

    tracks = list(tracks or [])
    if len(tracks) < LOG_RATIO_MIN_ALBUM_TRACKS:
        return [(t, "VALID") for t in tracks]

    log_ratios = [math.log10((_lf(t) + 1) / (_lb(t) + 1)) for t in tracks]
    album_median_ratio = median(log_ratios)

    results = []
    for t in tracks:
        lf, lb = _lf(t), _lb(t)
        delta = math.log10((lf + 1) / (lb + 1)) - album_median_ratio
        if delta < -divergence_threshold and lb > LOG_RATIO_REJECT_LF_MIN_LB:
            verdict = "REJECT_LF"
        elif delta > divergence_threshold and lf > LOG_RATIO_REJECT_LB_MIN_LF:
            verdict = "REJECT_LB"
        else:
            verdict = "VALID"
        results.append((t, verdict))
    return results


def apply_log_ratio_audit_to_stored_score(
    *,
    lastfm_listeners: int = 0,
    listenbrainz_listens: int = 0,
    album_lf_lb_pairs: list[tuple[int, int]] | None = None,
    lastfm_score: float = 0.0,
    listenbrainz_score: float = 0.0,
    age_score: float = 0.0,
    divergence_threshold: float = LOG_RATIO_DIVERGENCE_THRESHOLD,
) -> tuple[str, dict[str, float] | None]:
    """Re-blend a STORED popularity score through the Log-MAD audit."""
    verdict = evaluate_log_ratio_deviation(
        lastfm_listeners=lastfm_listeners,
        listenbrainz_listens=listenbrainz_listens,
        album_lf_lb_pairs=album_lf_lb_pairs,
        divergence_threshold=divergence_threshold,
    )
    if verdict == "VALID":
        return verdict, None

    if verdict == "REJECT_LF":
        lf_w, lb_w, age_w = 0.0, 0.90, 0.10
    else:  # REJECT_LB
        lf_w, lb_w, age_w = 1.0, 0.0, 0.0

    scores: list[float] = []
    weights: list[float] = []
    if float(lastfm_score or 0) > 0 and lf_w > 0:
        scores.append(float(lastfm_score))
        weights.append(lf_w)
    if float(listenbrainz_score or 0) > 0 and lb_w > 0:
        scores.append(float(listenbrainz_score))
        weights.append(lb_w)
    if float(age_score or 0) > 0 and age_w > 0:
        scores.append(float(age_score))
        weights.append(age_w)

    if scores and weights:
        combined = sum(s * w for s, w in zip(scores, weights)) / sum(weights)
    else:
        combined = 0.0

    return verdict, {
        "combined_score": round(min(100.0, max(0.0, combined)), 3),
        "lastfm_score": round(float(lastfm_score or 0), 3),
        "listenbrainz_score": round(float(listenbrainz_score or 0), 3),
        "age_score": round(float(age_score or 0), 3),
    }


def score_by_age(playcount: int | float, release_str: str) -> tuple[float, int]:
    """Apply age decay to a playcount-like metric."""
    try:
        if len(release_str) == 4 and release_str.isdigit():
            release_date = datetime.strptime(release_str, "%Y")
        else:
            release_date = datetime.strptime(release_str, "%Y-%m-%d")
        days_since = max((datetime.now() - release_date).days, 30)
        capped_days = min(days_since, 5 * 365)
        return playcount * (1 / math.log2(capped_days + 2)), days_since
    except Exception:
        return 0.0, 9999


def calculate_combined_popularity_score(
    *,
    lastfm_listeners: int = 0,
    lastfm_artist_max_listeners: int = 0,
    listenbrainz_listens: int = 0,
    album_lb_listens: list[int] | None = None,
    album_lf_listeners: list[int] | None = None,
    age_source_value: float = 0.0,
    release_date: str | None = None,
    is_single: bool = False,
    has_metadata: bool = False,
    is_featured_track: bool = False,
    is_live_track: bool = False,
    is_instrumental_track: bool = False,
    lastfm_playcount_available: bool = True,
    lastfm_weight_override: float | None = None,
    source_audit: str = "VALID",
    single_boost: float = 1.15,
    metadata_score_floor: float = 5.0,
    live_weight_penalty: float = 0.5,
    instrumental_weight_penalty: float = 0.8,
    age_score_cap: float = 0.0,
    velocity_score: float = 0.0,
    velocity_weight: float = 0.0,
    collision_multiplier: float = 1.0,
) -> dict[str, float]:
    """Blend Last.fm + ListenBrainz + age into one weighted popularity score.

    ``velocity_score`` / ``velocity_weight`` add an optional AGE-ADJUSTED term
    (listens per year, normalised 0-100 against the artist's fastest track), and
    ``collision_multiplier`` damps a track whose ListenBrainz pair is shared with
    a different song. Both default to a no-op, so a caller that does not supply
    them gets exactly the previous behaviour.
    """
    lastfm_log = calculate_lastfm_popularity_score(lastfm_listeners, 0)
    lb_log = calculate_listenbrainz_popularity_score(listenbrainz_listens)

    # Album context is present when the caller supplied an album-level listener
    # distribution to normalise against. This gates the absolute-floor override
    # further down -- see the comment there.
    has_album_context = bool(album_lf_listeners) or bool(album_lb_listens)

    if album_lf_listeners:
        relative_lf = calculate_lastfm_zscore_popularity(
            lastfm_listeners,
            lastfm_listeners,
            album_lf_listeners,
            album_lf_listeners,
        )
        # ⭐ THE ABSOLUTE CURVE IS THE CEILING. The album-relative z handed the
        # top track of EVERY album a score near/at 100, regardless of audience:
        # a 16k-listener album lead and a 4M-listener single both logged
        # "LF: 100.0". Capping at the absolute curve keeps the within-album
        # ordering but stops a small album's lead from claiming global-hit
        # confidence.
        lastfm_score = (
            min(relative_lf, lastfm_log) if lastfm_log > 0 else relative_lf
        )
    else:
        lastfm_score = lastfm_log

    if int(lastfm_listeners or 0) <= 0:
        # No listener evidence: the album-relative z can still return a
        # non-zero "relative" value for a zero count; it is not evidence.
        lastfm_score = 0.0

    if not lastfm_playcount_available:
        # Listeners-only evidence: lower confidence, never the full ceiling.
        lastfm_score = min(lastfm_score, LISTENER_ONLY_LASTFM_CEILING)

    lb_score = lb_log

    if album_lb_listens:
        lb_percentile = calculate_listenbrainz_percentile(listenbrainz_listens, album_lb_listens)
        lb_score = max(lb_log, lb_percentile * 100.0)
    age_score = 0.0
    if release_date and age_source_value:
        aged, days_old = score_by_age(age_source_value, release_date)
        age_score = calculate_listenbrainz_popularity_score(int(aged or 0))
        # ⭐ A BRAND-NEW TRACK MAY NOT WIN ON NOVELTY.
        #
        # ``score_by_age`` divides by log2(days+2), so a release from last week
        # keeps almost all of its playcount while a five-year-old one keeps
        # roughly a third. That IS the recency boost, and it was unbounded: a
        # track nobody has heard could outrank an established hit purely for
        # being new.
        #
        # A track inside the grace window is therefore scored as though it were
        # EXACTLY ``NEW_TRACK_GRACE_MONTHS`` old. Its age component can no
        # longer beat an established release's, but its listener count is
        # untouched — so a genuinely popular new single still wins, on
        # listeners rather than on freshness.
        grace_days = int(NEW_TRACK_GRACE_MONTHS) * 30
        if 0 < days_old < grace_days:
            # The score this track would have if it were exactly grace-period
            # old. ``score_by_age`` divides the playcount by log2(days+2), so
            # the boundary value is that same division at ``grace_days``.
            _at_grace = float(age_source_value) / math.log2(grace_days + 2)
            age_score = min(
                age_score,
                calculate_listenbrainz_popularity_score(int(_at_grace or 0)),
            )
        if age_score_cap:
            age_score = min(age_score, age_score_cap)

    has_mismatch = is_source_mismatch(lastfm_listeners, listenbrainz_listens)
    is_unreliable = is_lastfm_unreliable(lastfm_listeners, listenbrainz_listens)
    _audit = str(source_audit or "VALID")

    _live_lf_w, _live_lb_w, _live_age_w = resolve_weights()
    _lf_active = _live_lf_w > 0
    _inst_penalty = max(0.0, min(1.0, instrumental_weight_penalty))
    effective_lf_weight = lastfm_weight_override

    if effective_lf_weight is None:
        effective_lf_weight = _live_lf_w
        if is_live_track:
            effective_lf_weight = _live_lf_w * max(0.0, min(1.0, live_weight_penalty))
        elif is_instrumental_track:
            effective_lf_weight = _live_lf_w * _inst_penalty
    if not _lf_active:
        effective_lf_weight = 0.0
        lastfm_score = 0.0

    active_scores: list[float] = []
    active_weights: list[float] = []

    if has_mismatch or is_unreliable or _audit != "VALID":
        lf_weight, lb_weight = adjust_weights(
            lastfm_listeners,
            listenbrainz_listens,
            is_featured_track=is_featured_track,
            metadata_confirmed=has_metadata,
        )
        if _audit == "REJECT_LF":
            lf_weight, lb_weight = 0.0, 1.0
        elif _audit == "REJECT_LB":
            lf_weight, lb_weight = 1.0, 0.0
        if not _lf_active:
            lf_weight = 0.0

        if is_live_track:
            lf_weight = lf_weight * max(0.0, min(1.0, live_weight_penalty))
        elif is_instrumental_track:
            lf_weight = lf_weight * _inst_penalty

        if lastfm_score > 0 and lf_weight > 0:
            active_scores.append(lastfm_score)
            active_weights.append(lf_weight)
        if lb_score > 0 and lb_weight > 0:
            active_scores.append(lb_score)
            active_weights.append(lb_weight)
    else:
        if lastfm_score > 0 and effective_lf_weight > 0:
            active_scores.append(lastfm_score)
            active_weights.append(effective_lf_weight)
        if lb_score > 0:
            active_scores.append(lb_score)
            active_weights.append(_live_lb_w)

    if age_score > 0 and _audit != "REJECT_LB":
        active_scores.append(age_score)
        active_weights.append(_live_age_w)

    # ⭐ AGE-ADJUSTED VELOCITY (opt-in).
    #
    # A raw listen count rewards AGE: a 1994 single and a 2024 single with the
    # same listeners are not equally popular today. ``velocity_score`` is
    # listens-per-year normalised against the artist's fastest track, so adding
    # it re-weights the blend toward what is being listened to NOW. The weight is
    # withheld from the other components proportionally, so the result stays on
    # the same 0-100 scale rather than being inflated by the extra term.
    _vel_w = max(0.0, min(1.0, float(velocity_weight or 0.0)))
    if _vel_w > 0 and float(velocity_score or 0) > 0:
        active_scores.append(float(velocity_score))
        active_weights.append(_vel_w)

    if active_scores and active_weights:
        total_weight = sum(active_weights)
        combined = sum(s * w for s, w in zip(active_scores, active_weights)) / total_weight

        # FIXED: this absolute-component floor previously ran unconditionally.
        # ``lastfm_log``/``lb_log`` are RAW log-scale absolutes -- they carry no
        # album context at all -- so taking max() of them and overwriting the
        # weighted blend discarded every album-relative signal that had just
        # been computed (the z-normalised LF score, the LB percentile, the
        # configured LF/LB/Age weights, and any Log-MAD re-weighting).
        #
        # Because log10(n)*16 saturates hard (100k -> 80, 1M -> 96), an 11x
        # listener range collapsed into ~6 score points, every track on an
        # album landed in the low-to-mid 90s, and the downstream robust z had
        # almost no dispersion left to work with.
        #
        # The floor is still useful when there is NO album context to normalise
        # against -- a standalone track with no sibling distribution would
        # otherwise be scored against nothing -- so it is retained for that
        # case only.
        if not has_album_context:
            absolute_components = [
                s
                for s in (
                    (lastfm_log if _lf_active else 0.0),
                    lb_log,
                    age_score,
                )
                if s > 0
            ]
            if len(absolute_components) >= 2:
                strongest = max(absolute_components)
                if strongest > combined:
                    combined = strongest
    else:
        combined = 0.0

    if has_metadata and 0.0 < combined < metadata_score_floor:
        combined = metadata_score_floor

    # ⭐ COLLISION DAMPENING (opt-in, 1.0 by default).
    #
    # Applied AFTER the metadata floor: the floor exists so a track with metadata
    # but no source evidence is not scored as unlistened, and it must not undo a
    # damping that says "these two songs cannot both have these numbers".
    _collision = float(collision_multiplier if collision_multiplier is not None else 1.0)
    if combined > 0 and 0.0 < _collision < 1.0:
        combined *= _collision

    if is_single and combined > 0:
        combined *= 1.0 + (single_boost - 1.0) * single_boost_fade(combined)

    return {
        "combined_score": round(min(100.0, max(0.0, combined)), 3),
        "lastfm_score": round(lastfm_score, 3),
        # ⭐⭐ THE ABSOLUTE LOG SCORE, NOT ``lb_score``.
        #
        # ``lb_score`` above may have been raised to the ALBUM PERCENTILE
        # (``max(lb_log, lb_percentile * 100)``), which is scale-free: it
        # answers "how does this sit within the album", not "how popular is it".
        # Persisting THAT under ``listenbrainz_score`` made one column mean two
        # different things depending on the album's size —
        #
        #   * "In the Shadow of Your Shadow" (Cult of Luna, 2-track album):
        #     438 listens -> percentile 0.75 -> stored score **75.0**, while
        #     the log score for the same 438 listens is **42.28**;
        #   * every other track in the collection stores the log score.
        #
        # The percentile still drives the BLEND (that is what it is for — a
        # small album's best track deserves its standing), but the REPORTED and
        # PERSISTED component is now always the absolute log score, so the
        # column is comparable across albums and rows.
        "listenbrainz_score": round(lb_log, 3),
        "age_score": round(age_score, 3),
    }


def is_source_mismatch(lastfm_listeners: int, lb_listens: int) -> bool:
    """Detect large mismatch between Last.fm and ListenBrainz popularity."""
    lastfm_listeners = int(lastfm_listeners or 0)
    lb_listens = int(lb_listens or 0)
    if lastfm_listeners == 0 or lb_listens == 0:
        return False
    return lb_listens >= max(100, lastfm_listeners * 3) or lastfm_listeners >= max(100, lb_listens * 5)


def is_lastfm_unreliable(lastfm_listeners: int, lb_listens: int) -> bool:
    """Flag Last.fm as unreliable when LF is very low but LB is strong."""
    return int(lastfm_listeners or 0) <= 20 and int(lb_listens or 0) >= 75


# ---------------------------------------------------------------------------
# Age-adjusted velocity + ListenBrainz collision dampening
# ---------------------------------------------------------------------------
#
# Both answer a question the blend above cannot, because it only ever looks at
# ONE track's counts:
#
# * a raw listen count rewards AGE. A 1994 single and a 2024 single with the
#   same listeners are not equally popular today -- the older one accumulated
#   its total over three more decades.
# * two DIFFERENT songs sharing an identical (listens, score) pair above 50k is
#   not a coincidence. ``listenbrainz_score`` is a pure function of the listen
#   count, so an exact tie means the same recording was counted twice (a
#   recording/MBID resolution miss). The reported examples were "Jealous"
#   inheriting "Ironic"'s numbers and "Mama Said" tying "The Memory Remains",
#   which let an unmatched duplicate outrank a genuine hit.

#: A listen count below this cannot be a collision: small counts tie by luck.
VELOCITY_COLLISION_MIN_LISTENS = 50_000

#: Multiplier applied to a track whose (listens, score) pair is shared.
VELOCITY_COLLISION_DAMPING = 0.88

#: The age denominator is floored so a track released this year cannot divide by
#: ~0 and manufacture an enormous "velocity" out of a modest play count.
VELOCITY_MIN_AGE_YEARS = 1.5


def age_adjusted_velocity(
    listen_count: int | float | None,
    effective_year: int | float | None,
    *,
    current_year: int,
    min_age_years: float = VELOCITY_MIN_AGE_YEARS,
) -> float:
    """Listens per year of the track's life — the recency-neutral popularity.

    ``effective_year`` is the EARLIEST release of this song (the studio original,
    not a later compilation), so a greatest-hits reissue cannot claim to be new
    and inherit a velocity its recording never earned.

    Returns 0.0 when there is no listen count or no usable year — an unknown age
    is not evidence of velocity.
    """
    try:
        listens = float(listen_count or 0)
    except (TypeError, ValueError):
        return 0.0
    if listens <= 0:
        return 0.0
    try:
        year = int(effective_year or 0)
    except (TypeError, ValueError):
        return 0.0
    if year <= 0 or int(current_year or 0) <= 0:
        return 0.0
    age = float(current_year) - float(year) + 1.0
    return listens / max(float(min_age_years), age)


def normalise_velocity(
    velocity: float,
    artist_max_velocity: float,
) -> float:
    """One track's velocity on a 0-100 scale, against the artist's fastest.

    ⚠️ LOG-SCALED, because velocity is unbounded: a viral single can be three
    orders of magnitude above the rest of its catalogue, and a linear ratio
    would push every other track to ~0 and reproduce the "one hit, nothing else"
    problem the blend already suffers from.
    """
    try:
        v = float(velocity or 0)
        top = float(artist_max_velocity or 0)
    except (TypeError, ValueError):
        return 0.0
    if v <= 0 or top <= 0:
        return 0.0
    return max(0.0, min(100.0, 100.0 * math.log1p(v) / math.log1p(top)))


def find_collision_keys(
    rows: list[dict[str, Any]],
    *,
    min_listens: int = VELOCITY_COLLISION_MIN_LISTENS,
) -> set[tuple[float, float]]:
    """The ``(listens, score)`` pairs shared by MORE THAN ONE song.

    ``rows`` are one artist's tracks, each carrying ``listenbrainz_listens``,
    ``listenbrainz_score`` and a title field (``title`` or ``norm_title``).
    Distinct titles are what matters: the same song appearing on an album and a
    compilation is NOT a collision, but two different songs on identical numbers
    always are.
    """
    by_pair: dict[tuple[float, float], set[str]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            listens = float(row.get("listenbrainz_listens") or 0)
            score = float(row.get("listenbrainz_score") or 0)
        except (TypeError, ValueError):
            continue
        if listens < float(min_listens) or score <= 0:
            continue
        title = str(
            row.get("norm_title") or row.get("title") or ""
        ).strip().casefold()
        if not title:
            continue
        by_pair.setdefault((listens, score), set()).add(title)
    return {pair for pair, titles in by_pair.items() if len(titles) > 1}


def collision_damping(
    listen_count: int | float | None,
    listenbrainz_score: int | float | None,
    collision_keys: set[tuple[float, float]] | None,
    *,
    damping: float = VELOCITY_COLLISION_DAMPING,
) -> float:
    """The multiplier to apply for a shared ``(listens, score)`` pair.

    Returns 1.0 when the track is not part of a collision, so a caller can
    multiply unconditionally.
    """
    if not collision_keys:
        return 1.0
    try:
        pair = (float(listen_count or 0), float(listenbrainz_score or 0))
    except (TypeError, ValueError):
        return 1.0
    return float(damping) if pair in collision_keys else 1.0


def adjust_weights(
    lastfm_listeners: int,
    lb_listens: int,
    is_featured_track: bool = False,
    metadata_confirmed: bool = False
) -> tuple[float, float]:
    """Adjust Last.fm / ListenBrainz weights when sources are mismatched."""
    lastfm_listeners = int(lastfm_listeners or 0)
    lb_listens = int(lb_listens or 0)
    if lastfm_listeners < 20:
        lf_weight = 0.0
    elif lb_listens > lastfm_listeners * 2:
        lf_weight = 0.4
    else:
        lf_weight = 0.6

    if is_featured_track:
        lf_weight = min(lf_weight, 0.35)
    if metadata_confirmed:
        lf_weight = max(lf_weight, 0.25)

    lb_weight = 1.0 - lf_weight
    return lf_weight, lb_weight


# -- Short-interlude ListenBrainz outlier filter -----------------------------

INTERLUDE_LB_MAX_DURATION_S = 180.0
INTERLUDE_LB_RATIO_FACTOR = 3.0
INTERLUDE_LB_MIN_COUNT = 500


def is_interlude_lb_outlier(
    *,
    duration_seconds: float | None,
    lastfm_listeners: int,
    listenbrainz_listens: int,
    album_lf_lb_pairs: list[tuple[int, int]] | None = None,
    album_lb_listens: list[int] | None = None,
    max_duration_s: float = INTERLUDE_LB_MAX_DURATION_S,
    ratio_factor: float = INTERLUDE_LB_RATIO_FACTOR,
    min_lb: int = INTERLUDE_LB_MIN_COUNT,
) -> bool:
    """True when a SHORT interlude carries an anomalously inflated LB count.

    ⭐⭐ LISTENBRAINZ ONLY. The check used to compare the track's LB/Last.fm
    ratio with the album's median LB/LF ratio, which made it depend on Last.fm
    being healthy for BOTH counts. Rating V2 uses ListenBrainz alone, so a
    track with a stale or broken Last.fm count could never be flagged.

    The test is now the same question asked against one provider: is this short
    track's LB count far above what the rest of its album gets? ``album_lb_listens``
    is the album's LB counts; the track is an outlier when its own count exceeds
    the album median by ``ratio_factor`` and clears ``min_lb``.

    The old LF/LB signature is still accepted so existing callers and tests keep
    working; when only ``album_lf_lb_pairs`` is supplied the legacy ratio test is
    used.
    """
    try:
        duration = float(duration_seconds or 0)
    except (TypeError, ValueError):
        return False

    if duration <= 0 or duration > float(max_duration_s):
        return False

    lb = int(listenbrainz_listens or 0)
    lf = int(lastfm_listeners or 0)
    if lb < int(min_lb):
        return False

    # ── ListenBrainz-only test (preferred) ──────────────────────────────
    lb_counts = [int(v or 0) for v in (album_lb_listens or []) if int(v or 0) > 0]
    if lb_counts:
        if len(lb_counts) < LOG_RATIO_MIN_ALBUM_TRACKS:
            return False
        album_median_lb = median(lb_counts)
        if album_median_lb <= 0:
            return False
        return lb > album_median_lb * float(ratio_factor)

    # ── Legacy LF/LB ratio test (kept for existing callers) ─────────────
    if lf <= 0:
        return False

    ratios: list[float] = []
    for a, b in (album_lf_lb_pairs or []):
        a_i = int(a or 0)
        b_i = int(b or 0)
        if a_i > 0 and b_i > 0:
            ratios.append(b_i / a_i)

    if len(ratios) < LOG_RATIO_MIN_ALBUM_TRACKS:
        return False

    album_median_ratio = median(ratios)
    if album_median_ratio <= 0:
        return False

    track_ratio = lb / lf
    return track_ratio > album_median_ratio * float(ratio_factor)


# -- Live-album star rating (artist-z driven) --------------------------------
#
# Album-relative z is self-referential: every album is z-scored against its OWN
# tracks, so the strongest cut on a mediocre live record scores exactly like the
# strongest cut on a landmark studio album. For live releases that is the wrong
# question. What matters is "is this track notable within the artist's whole
# catalogue", which is precisely what artist-z measures.
#
# Because live recordings genuinely draw fewer listeners than their studio
# counterparts, most live tracks land at NEGATIVE artist-z and naturally fall
# into the 1-3 bands with no artificial compression needed. Tracks that were
# real singles (e.g. Metallica's "No Leaf Clover" from S&M) carry catalogue-
# level listener counts and rise on their own merit.

LIVE_MODE_ARTIST_Z = "artist_z"
LIVE_MODE_ARTIST_AND_ALBUM = "artist_and_album"

# Artist-z band boundaries used for tracks on a LIVE album. These are
# deliberately stricter than the studio artist-z thresholds: a live track has
# to be genuinely notable across the artist's catalogue to clear 4 stars.
LIVE_ARTIST_Z_STAR5 = 1.50
LIVE_ARTIST_Z_STAR4 = 1.00
LIVE_ARTIST_Z_STAR3 = -0.25
LIVE_ARTIST_Z_STAR2 = -1.20

# In "artist_and_album" mode a track must also clear this album-z before it is
# allowed to reach 4 or 5 stars. It is ALSO the promotion threshold: a track
# at or above it that is respectable catalogue-wide is lifted to 4 stars.
LIVE_ALBUM_Z_GATE = 2.00

# Minimum artist-z required before the album-z promotion path may fire. Stops
# a track that is merely the least-weak cut on a poor live album from being
# promoted purely on album-relative standing.
LIVE_PROMOTE_ARTIST_Z_MIN = 0.50

# Minimum catalogue size before artist-z is trustworthy enough to band on.
LIVE_ARTIST_Z_MIN_CATALOGUE = 8

LIVE_ALBUM_MAX_STARS = 3            # ceiling for an ordinary live track
LIVE_ALBUM_MAX_5STAR_SLOTS = 1
LIVE_ALBUM_MAX_4STAR_SLOTS = 2
LIVE_ALBUM_TRACK_FRACTION = 0.60    # share of live tracks that marks a release


def live_album_star_from_artist_z(
    artist_z: float,
    album_z: float = 0.0,
    *,
    mode: str = LIVE_MODE_ARTIST_AND_ALBUM,
    single_confidence: str = "low",
    organic: bool = False,
    star5_z: float = LIVE_ARTIST_Z_STAR5,
    star4_z: float = LIVE_ARTIST_Z_STAR4,
    star3_z: float = LIVE_ARTIST_Z_STAR3,
    star2_z: float = LIVE_ARTIST_Z_STAR2,
    album_z_gate: float = LIVE_ALBUM_Z_GATE,
    promote_artist_z_min: float = LIVE_PROMOTE_ARTIST_Z_MIN,
    default_max: int = LIVE_ALBUM_MAX_STARS,
    epsilon_z: float = 0.0,
) -> tuple[int, str]:
    """Return ``(stars, reason)`` for one track on a LIVE album.

    Banding is on ARTIST-z. Album-z is never used to lift a rating on its own
    merit alone; it acts in two specific roles:

    - as a GATE, when artist-z already wants 4-5 stars (``artist_and_album``
      mode only), so a weak-catalogue artist cannot mint a full row of 5-star
      tracks simply because the live album beats their own low median; and
    - as a PROMOTION path, when a track is a decisive standout within its own
      live release AND respectable catalogue-wide. This is the case pure
      artist-z misses: a live single whose studio sibling dominates the
      catalogue never clears the artist-z 4 threshold on its own, yet is
      unmistakably the peak of the live record.

    A user override always returns 5. A verified single (high/medium
    confidence with organic support) is floored at 4 and reaches 5 when it
    also clears the artist-z 5 band.
    """
    try:
        a_z = float(artist_z or 0.0)
        alb_z = float(album_z or 0.0)
    except (TypeError, ValueError):
        a_z = alb_z = 0.0

    conf = str(single_confidence or "low").strip().casefold()
    eps = max(0.0, float(epsilon_z or 0.0))
    combined_mode = str(mode or "").strip().casefold() == LIVE_MODE_ARTIST_AND_ALBUM

    if conf == "user":
        return 5, "user_override"

    verified_single = conf in ("high", "medium") and bool(organic)

    # ---- 1. Raw artist-z band -------------------------------------------
    if a_z >= float(star5_z) - eps:
        band = 5
    elif a_z >= float(star4_z) - eps:
        band = 4
    elif a_z >= float(star3_z) - eps:
        band = 3
    elif a_z >= float(star2_z) - eps:
        band = 2
    else:
        band = 1

    reason = f"artist_z_band({a_z:+.2f})"

    # ---- 2. Album-z gate on an already-high artist-z ---------------------
    if band > int(default_max) and not verified_single and combined_mode:
        if alb_z < float(album_z_gate):
            band = int(default_max)
            reason = f"album_z_gate_failed(album_z={alb_z:+.2f} < {float(album_z_gate):.2f})"
        else:
            reason = f"artist_z+album_z({a_z:+.2f}/{alb_z:+.2f})"

    # ---- 3. Album-z PROMOTION path ---------------------------------------
    if band < 4 and alb_z >= float(album_z_gate) and a_z >= float(promote_artist_z_min):
        band = 4
        reason = f"album_z_promotion(album_z={alb_z:+.2f}, artist_z={a_z:+.2f})"

    # ---- 4. Verified-single floor ----------------------------------------
    if verified_single:
        floor = 5 if a_z >= float(star5_z) - eps else 4
        if band < floor:
            band = floor
            reason = f"verified_single_floor(artist_z={a_z:+.2f})"

    return band, reason


def is_live_album_context(
    tracks: list[dict[str, Any]] | None,
    album_type: str = "",
    fraction: float = LIVE_ALBUM_TRACK_FRACTION,
) -> bool:
    """True when a RELEASE is a live album (not just one live track).

    A studio album carrying a single bonus live cut must NOT be treated as a
    live album, so this requires either an explicit live album type or a
    supermajority of tracks carrying a live flag.

    NOTE: the per-track ``is_live``/``album_context_live`` flags are commonly
    derived from TITLE markers, and a live release frequently ships plainly
    titled tracks ("Enter Sandman" on S&M). In that case ``live_count`` is 0
    and this falls back entirely on ``album_type`` -- so callers must pass a
    trustworthy, release-level album type here rather than relying on the
    track-fraction heuristic to notice.
    """
    if "live" in str(album_type or "").strip().casefold():
        return True

    rows = list(tracks or [])
    if len(rows) < 2:
        return False

    live_count = sum(
        1 for t in rows
        if bool(t.get("album_context_live")) or bool(t.get("is_live"))
    )
    threshold = max(2, math.ceil(len(rows) * max(0.0, min(1.0, float(fraction)))))
    return live_count >= threshold


# -- Percentile-based star ratings (artist / genre "top songs") --------------
#
# One generic function buckets a score into 1-5 stars AND returns the raw
# percentile against whatever reference cohort you pass in. The percentile
# is what "top songs" lists should actually sort/limit on -- star is a coarse
# display bucket, and many tracks tie within the same star tier.

def calculate_percentile_star_rating(
    track_score: float, reference_scores: list[float]
) -> tuple[int, float]:
    """1-5 star rating + raw percentile against any reference cohort.

    Brackets:
      - Top 10% (percentile >= 0.90): 5*
      - Top 20% (percentile >= 0.80): 4*
      - Top 30% (percentile >= 0.70): 3*
      - Top 50% (percentile >= 0.50): 2*
      - Rest (< 0.50): 1*
    """
    valid = [float(s) for s in (reference_scores or []) if float(s or 0) > 0]
    if not valid or track_score is None or float(track_score) <= 0:
        return 1, 0.0

    val = float(track_score)
    below_or_equal = sum(1 for s in valid if s <= val)
    percentile = below_or_equal / len(valid)

    if percentile >= 0.90:
        stars = 5
    elif percentile >= 0.80:
        stars = 4
    elif percentile >= 0.70:
        stars = 3
    elif percentile >= 0.50:
        stars = 2
    else:
        stars = 1
    return stars, percentile


def calculate_artist_percentile_star_rating(track_score: float, artist_scores: list[float]) -> int:
    """1-5 star rating for a track against its OWN artist's catalog.

    Thin, backward-compatible wrapper around ``calculate_percentile_star_rating``
    for callers that only need the star bucket, not the raw percentile.
    """
    stars, _percentile = calculate_percentile_star_rating(track_score, artist_scores)
    return stars


def calculate_genre_percentile_star_rating(track_score: float, genre_scores: list[float]) -> int:
    """1-5 star rating for a track against a GENRE-wide cohort (all artists)."""
    stars, _percentile = calculate_percentile_star_rating(track_score, genre_scores)
    return stars


def _rank_5star_then_4star(rated: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    """Shared ordering: 5-star tier first, backfilled with 4-star, each tier
    sorted by percentile (raw score breaks ties within a percentile bucket)."""
    def _sorted(tier: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(tier, key=lambda t: (t["percentile"], t["combined_score"]), reverse=True)

    five_star = _sorted([t for t in rated if t["stars"] == 5])
    four_star = _sorted([t for t in rated if t["stars"] == 4])

    ordered = five_star + four_star
    return ordered[:limit] if limit else ordered


MIN_ESSENTIAL_ARTIST_TRACKS = 8


def top_songs_by_artist(
    tracks: list[dict[str, Any]],
    artist_reference_scores: list[float],
    limit: int | None = None,
    min_qualifying_tracks: int = MIN_ESSENTIAL_ARTIST_TRACKS,
) -> list[dict[str, Any]]:
    """5-star tracks first, backfilled with 4-star, ranked within each tier.

    Scored against the artist's OWN distribution, so a decent track on a
    weak album can still rank above a merely-good track on a stronger one.

    Returns [] if the artist doesn't clear ``min_qualifying_tracks`` (>= --
    at least that many 4-star-or-better tracks, not strictly more). This is
    a pass/fail gate for "Essential Artist" eligibility, not a cutoff on how
    many songs make the final list -- use ``limit`` for that.

    ``tracks`` items need at least {"combined_score": float, ...}.
    """
    rated = []
    for track in tracks:
        score = float(track.get("combined_score") or 0)
        stars, percentile = calculate_percentile_star_rating(score, artist_reference_scores)
        if stars >= 4:
            rated.append({**track, "stars": stars, "percentile": percentile})

    if len(rated) < min_qualifying_tracks:
        return []

    return _rank_5star_then_4star(rated, limit)


def top_songs_by_genre(
    tracks: list[dict[str, Any]],
    genre_reference_scores: list[float],
    limit: int = 50,
) -> list[dict[str, Any]]:
    """5-star tracks first, backfilled with 4-star, ranked within each tier.

    Scored against a GENRE-wide cohort (all artists tagged with that genre),
    so this is naturally comparable across different artists -- unlike an
    already album-relative-remapped score, which is only meaningful within
    one album's own distribution.

    ``tracks`` items need at least {"combined_score": float, ...}.
    """
    rated = []
    for track in tracks:
        score = float(track.get("combined_score") or 0)
        stars, percentile = calculate_percentile_star_rating(score, genre_reference_scores)
        if stars >= 4:
            rated.append({**track, "stars": stars, "percentile": percentile})

    return _rank_5star_then_4star(rated, limit)


def build_essential_artist_playlists(
    all_tracks: list[dict[str, Any]],
    min_qualifying_tracks: int = MIN_ESSENTIAL_ARTIST_TRACKS,
    limit_per_artist: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group by artist, gate, and order -- one call for the whole library.

    ``all_tracks`` items need at least {"artist": str, "combined_score": float}.
    Artists that don't meet the gate are simply absent from the result.
    """
    from collections import defaultdict

    by_artist: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for track in all_tracks:
        by_artist[str(track.get("artist") or "")].append(track)

    playlists: dict[str, list[dict[str, Any]]] = {}
    for artist, artist_tracks in by_artist.items():
        if not artist:
            continue
        reference_scores = [float(t.get("combined_score") or 0) for t in artist_tracks]
        songs = top_songs_by_artist(
            artist_tracks, reference_scores,
            limit=limit_per_artist, min_qualifying_tracks=min_qualifying_tracks,
        )
        if songs:
            playlists[artist] = songs
    return playlists

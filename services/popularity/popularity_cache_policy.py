"""Popularity cache policy helpers.

Determines when cached popularity data can be reused vs.
requiring a fresh API lookup. Uses age-based rules:
- Tracks older than *mature_track_min_age_years* (configurable, default 2)
  with existing scores are frozen.
- Recently looked-up tracks reuse cached Spotify scores.

Reduces API calls during repeated scans.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any


_COVER_SUFFIX_RE = re.compile(r"\(([^)]+?)\s+cover\)\s*$", re.IGNORECASE)


def _get_mature_cutoff_years() -> int:
    """Read the mature-track freeze cutoff from config, default 2 years."""
    try:
        from helpers.config_helpers import get_feature
        return max(1, int(get_feature("mature_track_min_age_years", 2)))
    except Exception:
        return 2


def is_track_older_than_years(year: Any, years: int | None = None) -> bool:
    """Return True when a release year is at least *years* old.

    If *years* is None, reads from the ``mature_track_min_age_years``
    config key (default 2).

    ``year`` is stored as TEXT and may be ``"1995"`` or a full date like
    ``"1995-06-01"`` — the leading 4-digit year is parsed defensively.
    """
    if years is None:
        years = _get_mature_cutoff_years()
    if not year:
        return False
    try:
        if isinstance(year, int):
            release_year = year
        else:
            text_year = str(year).strip()
            if text_year[:4].isdigit():
                release_year = int(text_year[:4])
            else:
                return False
    except (TypeError, ValueError):
        return False
    return (datetime.now().year - release_year) >= years


def should_freeze_track(track: dict[str, Any]) -> bool:
    """Return True when a mature track with existing score should skip refresh.

    The minimum age threshold is read from config key
    ``features.mature_track_min_age_years`` (default 2 years).

    A track whose popularity sources were never all consulted is NOT frozen:
    freezing it would preserve a partial score (for example a legacy Spotify
    score with no Last.fm/ListenBrainz evidence) forever instead of letting the
    scan fill the missing source once.
    """
    cutoff = _get_mature_cutoff_years()
    return (
        is_track_older_than_years(track.get("year"), cutoff)
        and track.get("final_score")
        and popularity_sources_are_complete(track)
    )


def _as_datetime(value):
    """Coerce a stored timestamp (datetime or ISO string) to a tz-aware datetime, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return dt


# =============================================================================
# CACHE FRESHNESS POLICY
# =============================================================================

#: A completed "not a single" verdict is the STABLE half of the distribution
#: (see ``singles_detection_is_fresh``): it outlives the base TTL ladder by
#: this factor. Config-level tuning knob by constant, like the other cache
#: TTLs in this module.
_SINGLE_NEGATIVE_TTL_MULTIPLIER = 3


def should_use_cached_score(track):
    """Return True when a cached score is fresh enough to reuse.

    Spotify lookups were removed from the popularity pipeline, so the legacy
    ``last_spotify_lookup`` column is never written. This checks the real
    per-source freshness timestamps (``lastfm_last_updated`` /
    ``listenbrainz_last_updated``) that ``track_stage`` writes, and treats the
    whole score as reusable when either source was refreshed inside the window
    ``get_cache_duration_hours`` allows for a release of that age.

    ⚠️⚠️ THE WINDOW IS AGE-BASED, AND USED TO BE A HARDCODED 7 DAYS.

    ``get_cache_duration_hours`` existed, documented three age bands, and had no
    caller on this path — so a 25-year-old album and last week's single were both
    re-queried weekly. Measured on the reviewed collection the overwhelming
    majority of the library is 3+ years old, which made that the largest block of
    repeat spend, and the Last.fm API is moving to paid.

    Reading the policy here makes the two agree by construction: the documented
    bands are now the bands actually applied, and a future change to them lands
    in one place.
    """
    now = datetime.now().astimezone()
    window = timedelta(hours=get_cache_duration_hours(track.get("year")))
    for key in ("lastfm_last_updated", "listenbrainz_last_updated"):
        ts = _as_datetime(track.get(key))
        if ts is not None and (now - ts) < window:
            return True
    return False


def popularity_sources_are_complete(
    track: dict[str, Any], *, include_lastfm: bool | None = None
) -> bool:
    """True when every popularity source that is MISSING was actually ASKED.

    A score cached while one source was zero freezes that source forever: the
    OTHER source can be large enough to make the whole score look credible
    (``_has_credible_data``), so ``should_use_cached_score`` alone reuses the
    stale ``final_score`` and the zeroed source is never re-queried. Reported as
    a track showing ``LB: 0.0`` on every scan despite a healthy Last.fm count.

    ⚠️⚠️ "NEVER ASKED" AND "ASKED, GOT ZERO" ARE DIFFERENT, AND THE OLD TEST
    COULD NOT TELL THEM APART.

    It required ``lastfm_listeners > 0 AND listenbrainz_listens > 0``. A track
    with no ListenBrainz presence can never satisfy that, so it was permanently
    "incomplete", the cached path was always declined, and Last.fm was
    re-queried for it on EVERY scan — forever, for a fact that cannot change.
    Measured on the 66,127-track export: 20,624 tracks have no Last.fm count and
    a large share also have none from ListenBrainz, and each re-query is 3–6 API
    calls. That is the single largest avoidable Last.fm cost, and it is exactly
    the kind of repeat spend that matters now the API is being metered.

    Both stages stamp ``*_last_updated`` when the provider was consulted and
    returned a result — including a genuine zero (``track_stage`` writes it when
    the source did not error). So a missing source with a timestamp has been
    ASKED and may be reused; a missing source with NO timestamp has never been
    asked and must still be fetched.

    ``5`` and ``True`` coerce through ``int()`` like the scoring path, so a
    count stored as a string is judged the same way.

    When Last.fm is disabled in config it is not an active source and is not
    required here — only ListenBrainz needs to have been asked.
    """
    try:
        if include_lastfm is None:
            try:
                from services.popularity.popularity_config import (
                    lastfm_integration_enabled,
                )

                include_lastfm = lastfm_integration_enabled()
            except Exception:
                include_lastfm = True
        sources = [("listenbrainz_listens", "listenbrainz_last_updated")]
        if include_lastfm:
            sources.insert(0, ("lastfm_listeners", "lastfm_last_updated"))
        for count_key, stamp_key in sources:
            if int(track.get(count_key) or 0) > 0:
                continue  # has evidence
            if _as_datetime(track.get(stamp_key)) is None:
                return False  # never asked -> must fetch
        return True
    except (TypeError, ValueError):
        return False


#: How long a popularity verdict may be reused, by how old the RELEASE is.
#:
#: Longer for older material because the underlying numbers move slower: a
#: 1998 album's Last.fm listener count shifts by a rounding error in a month,
#: while last week's single can double. Costs are now metered (the Last.fm API
#: is moving to paid), so re-asking a static back catalogue weekly was spending
#: the daily budget to re-learn a number that had not moved.
#:
#: ⚠️ THIS IS ONLY SAFE BECAUSE ``popularity_sources_are_complete`` IS CHECKED
#: SEPARATELY. A cached score with a source that was NEVER ASKED is refused
#: regardless of age, so a longer window cannot freeze a stale zero — the
#: failure mode a naive TTL increase would introduce.
#:
#: Mature (>3y):  720h = 30 days. A back-catalogue track is re-read about once
#:                a month, which is still far more often than it changes.
#: Middling (1-3y): 168h = 7 days. Still moving, but not fast.
#: New (<1y or unknown): 24h. A new release can move daily; an unknown year gets
#:                the conservative answer because there is no evidence to relax it.
_MATURE_CACHE_HOURS = 720
_RECENT_CACHE_HOURS = 168
_UNKNOWN_CACHE_HOURS = 24


def get_cache_duration_hours(track_year: int | None = None) -> int:
    """Return cache TTL in hours based on track release age.

    Older releases change less frequently, so they can be cached longer:
    - 3+ years old: 720 hours (30 days)
    - 1-3 years old: 168 hours (7 days)
    - < 1 year or unknown: 24 hours (conservative)

    See the ``_*_CACHE_HOURS`` constants for why the mature window is 30 days
    rather than 7, and why that is safe.
    """
    if not track_year:
        return _UNKNOWN_CACHE_HOURS
    try:
        age_years = datetime.now().year - int(track_year)
        if age_years >= 3:
            return _MATURE_CACHE_HOURS
        elif age_years >= 1:
            return _RECENT_CACHE_HOURS
        else:
            return _UNKNOWN_CACHE_HOURS
    except (ValueError, TypeError):
        return _UNKNOWN_CACHE_HOURS


def singles_detection_is_fresh(track: dict[str, Any], *, now: datetime | None = None) -> bool:
    """True when this track's singles verdict may be reused instead of re-derived.

    ``single_detection_last_updated`` is written ONLY by the singles block in
    ``track_stage`` (and cleared by the track page's "clear single detection"),
    so its presence means detection actually COMPLETED — whatever it concluded.
    The TTL is :func:`get_cache_duration_hours`, the same window the rest of
    this module uses.

    ⚠️ THE BUG THIS REPLACES: the freshness check ALSO required positive
    evidence — ``is_single`` or a matched source. That made "no" the one
    verdict that could never be cached: every NON-single was re-assessed on
    every pass, so Discogs and MusicBrainz ran again for each of them even
    though the answer could not change inside the TTL. On an already-scanned
    album that was tens of seconds of repeat network work *per track* (the
    reported "4 minutes for one album that had all recent scan data"), and it
    also disagreed with the album-level "unchanged" gate, which has always
    asked only whether the timestamp exists.

    An ERROR never stamps the timestamp, so a failed detection still retries.

    Definitive negatives live longer (audit G5): a stamped row with
    ``is_single`` falsy is a COMPLETED "not a single" verdict, and a track's
    release history does not change — re-running the full arm battery (up to
    ~4 MusicBrainz calls + Last.fm + Discogs per track) at the positive
    cadence for old deep cuts was the dominant singles-pass cost of a full
    scan. Positive verdicts keep the base ladder.
    """
    raw = track.get("single_detection_last_updated")
    if not raw:
        return False

    ts = raw
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    ttl_hours = get_cache_duration_hours(track.get("year") or track.get("release_year"))
    if not track.get("is_single"):
        ttl_hours *= _SINGLE_NEGATIVE_TTL_MULTIPLIER
    return (ref - ts).total_seconds() < ttl_hours * 3600


#: A confirmed COVER is reused only when its stored evidence is consistent.
#:
#: The deep album pass decides that itself: weak or contradictory positives are
#: re-checked, while a scanner-written verdict whose title suffix matches the
#: stored original honors the configured window. ``cover_detector_impl`` uses
#: the same configurable window for its own ``_checked_fresh``; sharing the
#: getter keeps the two from disagreeing.
COVER_RECHECK_DAYS = 90


def _feature_days(key: str, default: int) -> int:
    """Read a non-negative day-window feature; malformed config falls back."""
    try:
        from helpers.config_helpers import get_feature

        raw = get_feature(key, default)
        value = int(default if raw is None else raw)
        return max(0, value)
    except Exception:
        return max(0, int(default))


def cover_recheck_days() -> int:
    """Configurable days a completed cover verdict is reused (0 = always check)."""
    return _feature_days("cover_detection_recheck_days", COVER_RECHECK_DAYS)


def musicbrainz_genre_window_days() -> int:
    """Days before MusicBrainz genres are queried again (0 = always query)."""
    return _feature_days("musicbrainz_genre_skip_days", 30)


def discogs_genre_window_days() -> int:
    """Days before Discogs genres are queried again (0 = always query)."""
    return _feature_days("discogs_genre_skip_days", 30)


def provider_lookup_is_fresh(
    timestamp: Any,
    days: int | None,
    *,
    now: datetime | None = None,
) -> bool:
    """True when a provider lookup timestamp is inside the configured window."""
    try:
        window_days = int(days if days is not None else 0)
    except (TypeError, ValueError):
        window_days = 0
    if window_days <= 0 or not timestamp:
        return False
    ts = timestamp
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(ts, datetime):
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return (ref - ts).total_seconds() < window_days * 86400


def _cover_suffix_artist(title: Any) -> str:
    match = _COVER_SUFFIX_RE.search(str(title or ""))
    return str(match.group(1)).strip() if match else ""


def _same_artist_name(left: str, right: str) -> bool:
    try:
        from helpers.normalization_service import (
            names_match,
            normalize_string,
            normalize_unicode_punctuation,
        )

        if names_match(left, right):
            return True
        return (
            normalize_string(normalize_unicode_punctuation(left))
            == normalize_string(normalize_unicode_punctuation(right))
        )
    except Exception:
        return str(left or "").strip().casefold() == str(right or "").strip().casefold()


def cover_verdict_is_complete(track: dict[str, Any]) -> bool:
    """True when cover detection has a successfully completed verdict.

    ``cover_last_checked`` is only stamped after a completed assessment (and is
    deliberately left unset when the pass was incomplete). A positive verdict
    also needs its stored original and matching ``"(X Cover)"`` title suffix,
    so a half-written or contradictory flag is not treated as settled.
    """
    if not isinstance(track, dict):
        return False
    if track.get("cover_manual_override"):
        return True
    if not track.get("cover_last_checked"):
        return False

    raw_flag = track.get("is_cover")
    if isinstance(raw_flag, str):
        flagged = raw_flag.strip().lower() not in ("", "0", "false", "no")
    else:
        flagged = bool(raw_flag)
    original = str(track.get("original_cover_artist") or "").strip()
    if not flagged:
        return not original

    try:
        from helpers.normalization_service import is_track_artist_placeholder
    except Exception:
        is_track_artist_placeholder = lambda value: not str(value or "").strip()

    if not original or is_track_artist_placeholder(original):
        return False
    performer = str(track.get("artist") or "").strip()
    if (
        performer
        and not is_track_artist_placeholder(performer)
        and _same_artist_name(original, performer)
    ):
        return False
    suffix = _cover_suffix_artist(track.get("title"))
    return bool(suffix) and _same_artist_name(suffix, original)


def cover_verdict_is_fresh(track: dict[str, Any], *, now: datetime | None = None) -> bool:
    """Legacy time-window check for a negative cover verdict.

    Production cover gates use :func:`cover_verdict_is_complete`: non-forced
    scans only run cover detection on tracks with no successfully completed
    verdict, regardless of the verdict's age. This helper remains for callers
    and compatibility tests that still ask whether a negative stamp is inside
    the configured day window.
    """
    if track.get("cover_manual_override"):
        # A human decided; never spend a request to second-guess it.
        return True
    if bool(track.get("is_cover")) or bool(track.get("original_cover_artist")):
        # Positives are re-verified by the deep pass on purpose.
        return False

    return provider_lookup_is_fresh(
        track.get("cover_last_checked"), cover_recheck_days(), now=now
    )
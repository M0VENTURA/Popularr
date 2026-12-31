"""Single detection service (Enhanced 8-Stage Algorithm).

Single detection is metadata/enrichment classification, not popularity math.
Implements the comprehensive 8-stage detection algorithm:

1. Pre-filter & validation
2. Z-score threshold gate (artist + album)
3. Discogs confirmation
4. MusicBrainz confirmation + compilation check
5. Radio edit / single marker detection
6. Title normalization & duration matching
7. Last.fm album track count check
8. Final hybrid confidence decision

Popularity scans call this service; the result is a classification signal.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from statistics import median as stat_median
from typing import Any

import structlog

try:
    from rapidfuzz import fuzz as _fuzz  # type: ignore[import-untyped]
    _HAVE_RAPIDFUZZ = True
except ImportError:
    from difflib import SequenceMatcher as _difflib_matcher
    _HAVE_RAPIDFUZZ = False

from services.popularity.popularity_zscore import composite_listener_z
from services.catalog.album_classification_service import is_instrumental_track_title
from helpers.normalization_service import (
    strip_single_release_suffix,
    normalize_title_for_lookup,
    normalize_title_for_lucene_query,
    strip_remaster_suffix,
    strip_remaster_qualifier,
    has_remaster_marker,
    is_remastered_only_variant,
    strip_featured_artist,
    strip_featured_guest_suffix,
    edition_annotations_compatible,
)

from api_clients.musicbrainz_http import escape_lucene_special_chars

logger = structlog.get_logger(__name__)

# =============================================================================
# THREAD-SAFE MEMORY CACHES
# =============================================================================

_CACHE_LOCK = threading.Lock()
_lb_artist_context_cache: dict[str, dict[str, Any]] = {}
_mb_single_rg_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_mb_single_rg_inflight: dict[str, threading.Event] = {}
_MB_SINGLE_RG_CACHE_MAX = 4000
_MB_SINGLE_RG_CACHE_TTL_SECONDS = 6 * 60 * 60
_album_track_count_cache: dict[tuple[str, str], int] = {}
_album_title_track_cache: dict[tuple[str, str], bool] = {}
# Per (artist, album) memo for the release-year SELECT, which otherwise runs
# once per TRACK in the release-date check (audit G4).
_album_year_memo: dict[tuple[str, str], int | None] = {}

# Recording/ISRC-scoped NEGATIVE verdict cache. A negative single verdict is
# metadata-derived (a recording that is not on a single release does not become
# one because it appears on another album), so duplicate copies across
# compilations can reuse it instead of re-querying Discogs/MusicBrainz.
_NEGATIVE_VERDICT_CACHE: dict[str, float] = {}
_NEGATIVE_VERDICT_PENDING: set[str] = set()
_NEGATIVE_VERDICT_LOADED = False
_NEGATIVE_VERDICT_FLUSH_THRESHOLD = 200
_NEGATIVE_VERDICT_CACHE_MAX = 100_000

# ── Constants ──────────────────────────────────────────────────────────────

IGNORE_SINGLE_KEYWORDS = frozenset({
    "intro", "outro", "jam",
    "live", "unplugged",
    "remix", "edit", "mix",
    "acoustic", "orchestral",
    "demo", "instrumental", "karaoke",
})

_IGNORE_KEYWORD_RE = re.compile(
    r"\b(?:" + "|".join(
        re.escape(kw) + r"(?:es|s)?" for kw in sorted(IGNORE_SINGLE_KEYWORDS, key=len, reverse=True)
    ) + r")\b",
    re.IGNORECASE,
)

_STRIPPABLE_SUFFIXES = [
    "radio edit", "single edit", "edit",
    "single version", "radio version", "radio mix",
]
_SEPARATORS = [" - ", " (", " ["]

_COMPILATION_KEYWORDS = [
    "greatest hits", "best of", "the very best", "anthology",
    "singles", "collection", "ultimate", "gold", "platinum",
]
_SPECIAL_EDITION_KEYWORDS = [
    "deluxe", "expanded", "reissue", "anniversary", "bonus",
    "special edition", "extended edition", "tour edition",
    "limited edition", "collector's edition", "remastered",
]

_METHOD_FAIL_THRESHOLD = 3


# ── Stage 0: Title normalisation helpers ──────────────────────────────────

def normalize_title_strict(title: str) -> str:
    t = strip_release_variant_suffix(title or "")
    preserved = ""
    m = re.search(r'([!+?]+)\s*$', t)
    if m:
        preserved = m.group(1)
        t = t[:m.start()]
    roman = ""
    m = re.search(r'\s+(I{1,3}|IV|V|VI{0,3}|IX|X{1,3}|XI{0,3}|XIV|XV|XVI{0,3}|XIX|XX)\s*$', t, re.IGNORECASE)
    if m:
        roman = " " + m.group(1).lower()
        t = t[:m.start()]
    t = re.sub(r'\s*[\(\[].*?[\)\]]', '', t)
    t = re.sub(r'[^\w\s]', '', t)
    t = t.lower().strip()
    t = re.sub(r'^(?:a|an|the)\s+', '', t)
    t = re.sub(r'\s+', ' ', t)
    if roman:
        t += roman
    if preserved:
        t += preserved
    return t


def strip_release_variant_suffix(title: str) -> str:
    if not title:
        return title
    for sep in _SEPARATORS:
        for suffix in _STRIPPABLE_SUFFIXES:
            m = re.search(re.escape(sep) + r'\s*' + re.escape(suffix) + r'\s*$', title, re.IGNORECASE)
            if m:
                return title[:m.start()].rstrip()
    return title


def single_match_key(title: str) -> str:
    """The key a track title is MATCHED on against a single-release title.

    ⭐ A remaster is the SAME performance as the original, so the remaster
    qualifier must not stop the match. MusicBrainz and Discogs file singles
    under the plain title ("Higher", "With Arms Wide Open"), while the library
    copy may carry the mastering pass in its own title ("Higher (remastered
    2024)"). Comparing those two titles literally missed the single
    entirely — the reported ``is_single = False`` on a remastered studio
    single.

    Only the REMASTER half is removed: a compound qualifier keeps its other
    half ("Higher (radio edit / remastered 2024)" matches "Higher (radio
    edit)", not "Higher"), because a radio edit is a different release.
    """
    return strip_remaster_qualifier(title or "").lower().strip()


def is_non_canonical_version_strict(title: str) -> bool:
    t = strip_remaster_suffix(title or "").lower()
    for pat in [r'\(radio\s+edit\s*\)', r'\(single\s*\)']:
        t = re.sub(pat, '', t)
    markers = [r'\bremix\b', r'\bacoustic\b', r'\blive\b', r'\bunplugged\b',
               r'\borchestral\b', r'\bsymphonic\b', r'\bdemo\b', r'\binstrumental\b',
               r'\bedit\b', r'\bextended\b', r'\bversion\b', r'\balt\b', r'\balternate\b']
    return any(re.search(p, t) for p in markers)


def has_single_or_radio_edit_marker(title: str) -> bool:
    return bool(re.search(r'\b(?:radio\s+(?:edit|mix|version)|single\s+(?:version|edit|mix))\b',
                          title or "", re.IGNORECASE))


# ── Stage 0: Album-type helpers ───────────────────────────────────────────

def is_compilation_album(album_type: str | None, album_title: str) -> bool:
    if album_type and ("compilation" in album_type.lower() or "soundtrack" in album_type.lower()):
        return True
    t = (album_title or "").lower()
    if "various artists" in t:
        return True
    return any(kw in t for kw in _COMPILATION_KEYWORDS)


def is_special_edition_album(album_title: str) -> bool:
    t = (album_title or "").lower()
    if any(kw in t for kw in _SPECIAL_EDITION_KEYWORDS):
        return True
    if ":" in t:
        parts = t.split(":", 1)
        if len(parts) > 1 and "edition" in parts[1]:
            return True
    return False


# ── Stage 1: Pre-filter ───────────────────────────────────────────────────

def should_skip_single_detection(title: str, album_type: str | None = None) -> bool:
    # Safely exempt true radio/single edits from being ignored by "mix"/"edit" keywords
    if has_single_or_radio_edit_marker(title):
        return False
        
    t = (title or "").lower()
    at = (album_type or "").lower()
    if _IGNORE_KEYWORD_RE.search(t):
        return True
    if "live" in at:
        return True
    return False


def _is_live_single_candidate(title: str, album_type: str | None) -> bool:
    """True for a live title/album that may be an original live single.

    ``should_skip_single_detection`` still skips ordinary live cuts; this only
    unlocks the narrow recording-scoped check for tracks such as Metallica's
    "No Leaf Clover (Live)" (released as a single from the live album S&M).
    """
    t = (title or "").lower()
    at = (album_type or "").lower()
    if "live" in at:
        return True
    return bool(
        re.search(r"[\(\[]\s*live\b", t)
        or re.search(r"\s[-–—]\s*live\b", t)
    )


def _live_recording_single_result(
    *,
    title: str,
    artist: str,
    recording_mbid: str | None,
    isrc: str | None,
    album_release_date: str | None,
    mb_client: Any,
) -> dict[str, Any] | None:
    """Confirm a live recording is itself issued on a MusicBrainz single/EP.

    ONLY the recording's own release list is consulted. A known recording MBID
    is fetched directly first; ISRC is only a fallback when there is no MBID or
    the direct lookup returned no release data. A title lookup would match the
    studio single for a live rendition of a studio song; that is exactly the
    false positive this path must avoid.
    """
    rec_mbid = str(recording_mbid or "").strip()
    isrc_value = str(isrc or "").strip()
    if not rec_mbid and not isrc_value:
        return None
    if mb_client is None:
        try:
            from services.enrichment.musicbrainz_service import get_shared_mb_client
            mb_client = get_shared_mb_client()
        except Exception:
            return None

    recordings: list[dict[str, Any]] = []
    if rec_mbid and hasattr(mb_client, "get_recording"):
        try:
            recording = mb_client.get_recording(rec_mbid)
            if recording:
                recordings = [recording]
        except Exception as exc:
            logger.debug("Live single recording lookup failed", recording_mbid=rec_mbid, error=str(exc))
    direct_has_releases = bool(
        recordings and (recordings[0] or {}).get("releases")
    )
    if (
        not direct_has_releases
        and isrc_value
        and hasattr(mb_client, "lookup_by_isrc")
    ):
        try:
            recordings = list(mb_client.lookup_by_isrc(isrc_value, inc="releases") or [])
        except Exception as exc:
            logger.debug("Live single ISRC lookup failed", isrc=isrc_value, error=str(exc))

    matched = False
    resolved_mbid = rec_mbid
    release_date: str | None = None
    for recording in recordings:
        if not isinstance(recording, dict):
            continue
        for release in recording.get("releases") or []:
            if not isinstance(release, dict):
                continue
            group = release.get("release-group") or {}
            primary = str(
                group.get("primary-type") or group.get("primary_type") or ""
            ).strip().lower()
            if primary not in ("single", "ep"):
                continue
            matched = True
            resolved_mbid = str(recording.get("id") or resolved_mbid).strip()
            release_date = str(
                release.get("date") or group.get("first-release-date") or ""
            ).strip() or None
            break
        if matched:
            break

    if not matched:
        return None

    try:
        from helpers.config_helpers import get_rating_v2_config
        from services.enrichment.single_evidence import score_single_evidence
        from services.popularity.rating_v2.evidence import (
            campaign_confidence,
            single_class,
            single_timing_class,
        )

        v2cfg = get_rating_v2_config()
        evidence = score_single_evidence(
            musicbrainz_exact_single_rg=True,
            same_recording_mbid=bool(resolved_mbid),
            cfg=v2cfg,
        )
        timing = single_timing_class(release_date, album_release_date, v2cfg)
        campaign = campaign_confidence(timing)
        klass = single_class(
            evidence["identity_confidence"],
            campaign,
            timing,
            v2cfg,
            legacy_confidence="high",
        )
        return {
            "is_single": True,
            "confidence": "high",
            "confidence_score": 1.0,
            "sources": [
                {
                    "source": "musicbrainz",
                    "matched": True,
                    "confidence": 0.9,
                    "metadata": {
                        "match_quality": "recording_single_release",
                        "recording_mbid": resolved_mbid,
                    },
                }
            ],
            "reasons": ["live_recording_single"],
            "single_status": "high",
            "single_identity_confidence": evidence["identity_confidence"],
            "single_campaign_confidence": campaign,
            "single_timing_class": timing.value,
            "single_confidence_class": klass.value,
            "single_match_type": evidence["match_type"],
            "single_release_date": release_date or "",
            **({"recording_mbid": resolved_mbid} if resolved_mbid else {}),
        }
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Live single evidence scoring failed", error=str(exc))
        return None


def _persist_single_result(track_repo: Any, track_id: str, result: dict[str, Any]) -> None:
    if not track_repo or not track_id:
        return
    try:
        track_repo.update_track_single_status(
            track_id,
            result["is_single"],
            result["confidence"],
            extra={
                "single_identity_confidence": result.get("single_identity_confidence"),
                "single_campaign_confidence": result.get("single_campaign_confidence"),
                "single_timing_class": result.get("single_timing_class"),
                "single_confidence_class": result.get("single_confidence_class"),
                "single_match_type": result.get("single_match_type"),
                "single_release_date": result.get("single_release_date"),
            },
        )
    except Exception as exc:
        logger.debug("Persistence failed", track_id=track_id, error=str(exc))


def _negative_verdict_cache_keys(
    recording_mbid: str | None, isrc: str | None
) -> list[str]:
    keys: list[str] = []
    mbid = str(recording_mbid or "").strip().lower()
    if mbid:
        keys.append(f"mbid:{mbid}")
    code = re.sub(r"\s+", "", str(isrc or "")).upper()
    if code:
        keys.append(f"isrc:{code}")
    return keys


def _negative_verdict_ttl_seconds() -> float:
    """Freshness window for persisted negative verdicts.

    Uses the shared prefetch cache window with the same 3x extension as the
    per-track negative single verdict cache — a recording's single-release
    history does not change quickly.
    """
    try:
        from helpers.config_helpers import get_feature

        days = float(get_feature("prefetch_cache_days", 7) or 0)
    except Exception:
        days = 7.0
    if days <= 0:
        return 0.0
    return days * 24.0 * 3600.0 * 3.0


def _parse_cache_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _ensure_negative_verdict_cache_loaded() -> None:
    global _NEGATIVE_VERDICT_LOADED
    if _NEGATIVE_VERDICT_LOADED:
        return
    with _CACHE_LOCK:
        if _NEGATIVE_VERDICT_LOADED:
            return
        _NEGATIVE_VERDICT_LOADED = True
    ttl = _negative_verdict_ttl_seconds()
    if ttl <= 0:
        return
    try:
        from sqlalchemy import text as _text
        from db.engine import db_session

        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=ttl)
        with db_session() as session:
            rows = session.execute(
                _text("SELECT cache_key, updated_at FROM single_verdict_cache")
            ).fetchall() or []
        fresh: dict[str, float] = {}
        for row in rows:
            key = str(row[0] or "")
            ts = _parse_cache_timestamp(row[1])
            if key and ts is not None and ts >= cutoff:
                fresh[key] = ts.timestamp() + ttl
        if fresh:
            with _CACHE_LOCK:
                _NEGATIVE_VERDICT_CACHE.update(fresh)
                while len(_NEGATIVE_VERDICT_CACHE) > _NEGATIVE_VERDICT_CACHE_MAX:
                    _NEGATIVE_VERDICT_CACHE.pop(next(iter(_NEGATIVE_VERDICT_CACHE)))
    except Exception as exc:
        # Table missing in a minimal test DB or transient outage: cache misses
        # simply fall through to normal detection.
        logger.debug("Negative single verdict cache load skipped", error=str(exc))


def _cached_negative_single_result(
    recording_mbid: str | None, isrc: str | None
) -> dict[str, Any] | None:
    keys = _negative_verdict_cache_keys(recording_mbid, isrc)
    ttl = _negative_verdict_ttl_seconds()
    if not keys or ttl <= 0:
        return None
    _ensure_negative_verdict_cache_loaded()
    now = time.time()
    with _CACHE_LOCK:
        if not any(
            _NEGATIVE_VERDICT_CACHE.get(key, 0.0) > now for key in keys
        ):
            return None
    mbid = str(recording_mbid or "").strip()
    return {
        "is_single": False,
        "confidence": "low",
        "confidence_score": 0.0,
        "sources": [],
        "reasons": ["cached_negative_single_verdict"],
        "single_status": "none",
        "single_identity_confidence": 0.2,
        "single_campaign_confidence": 0.0,
        "single_timing_class": "UNKNOWN",
        "single_confidence_class": "LOW",
        "single_match_type": "",
        "single_release_date": "",
        **({"recording_mbid": mbid} if mbid else {}),
        "decision": {
            "album_z": 0.0,
            "artist_z": 0.0,
            "z_composite": 0.0,
            "z_low": False,
            "high_sources": 0,
            "medium_sources": 0,
            "is_title_track": False,
            "z_standout": False,
            "source_levels": {},
        },
    }


def flush_negative_single_verdict_cache(*, force: bool = False) -> int:
    """Write pending negative verdict keys to the shared cache table.

    Batched so a full-library first pass does not issue one INSERT per track;
    called automatically once the pending buffer fills and at scan end.
    """
    with _CACHE_LOCK:
        if not _NEGATIVE_VERDICT_PENDING:
            return 0
        if not force and len(_NEGATIVE_VERDICT_PENDING) < _NEGATIVE_VERDICT_FLUSH_THRESHOLD:
            return 0
        batch = list(_NEGATIVE_VERDICT_PENDING)
        _NEGATIVE_VERDICT_PENDING.clear()
    if not batch:
        return 0
    try:
        from sqlalchemy import text as _text
        from db.engine import db_session

        with db_session() as session:
            session.execute(
                _text(
                    "INSERT INTO single_verdict_cache (cache_key, updated_at) "
                    "VALUES (:cache_key, CURRENT_TIMESTAMP) "
                    "ON CONFLICT (cache_key) DO UPDATE SET updated_at = CURRENT_TIMESTAMP"
                ),
                [{"cache_key": key} for key in batch],
            )
            session.commit()
        return len(batch)
    except Exception as exc:
        logger.debug(
            "Negative single verdict cache write failed",
            count=len(batch),
            error=str(exc),
        )
        return 0


def _remember_negative_single_verdict(
    recording_mbid: str | None, isrc: str | None
) -> None:
    keys = _negative_verdict_cache_keys(recording_mbid, isrc)
    ttl = _negative_verdict_ttl_seconds()
    if not keys or ttl <= 0:
        return
    expires = time.time() + ttl
    with _CACHE_LOCK:
        _NEGATIVE_VERDICT_CACHE.update({key: expires for key in keys})
        _NEGATIVE_VERDICT_PENDING.update(keys)
        while len(_NEGATIVE_VERDICT_CACHE) > _NEGATIVE_VERDICT_CACHE_MAX:
            _NEGATIVE_VERDICT_CACHE.pop(next(iter(_NEGATIVE_VERDICT_CACHE)))
    flush_negative_single_verdict_cache(force=False)


def reset_negative_single_verdict_cache() -> None:
    """Clear in-process verdict cache state (tests / cache refresh)."""
    global _NEGATIVE_VERDICT_LOADED
    with _CACHE_LOCK:
        _NEGATIVE_VERDICT_CACHE.clear()
        _NEGATIVE_VERDICT_PENDING.clear()
        _NEGATIVE_VERDICT_LOADED = False


def _is_negative_verdict_cacheable(result: dict[str, Any]) -> bool:
    if result.get("is_single"):
        return False
    reasons = [str(r or "") for r in (result.get("reasons") or [])]
    if any("unavailable" in reason for reason in reasons):
        return False
    for source in result.get("sources") or []:
        if not isinstance(source, dict):
            continue
        if source.get("error") or source.get("matched"):
            return False
    return True


# ── Stage 2: Z-score calculation (median + MAD) ───────────────────────────

def calculate_z_score_strict(popularity: float, pop_median: float, pop_mad_scaled: float) -> float:
    if pop_mad_scaled == 0:
        return 0.0
    return (popularity - pop_median) / pop_mad_scaled


def _parse_release_year(value: Any) -> int | None:
    if not value:
        return None
    try:
        match = re.search(r"(?<!\d)(\d{4})(?!\d)", str(value).strip())
        return int(match.group(1)) if match else None
    except Exception:
        return None


_ALBUM_YEAR_MEMO_TTL_SECONDS = 6 * 60 * 60


def _album_release_year(artist: str, album: str | None) -> int | None:
    """MIN(release_year) of the album's tracks — memoised per album per process.

    Called per TRACK by the release-date check; without the memo an album of
    12 tracks ran the identical SELECT 12 times per detection pass (audit G4).
    """
    if not album:
        return None
    memo_key = (str(artist or "").casefold().strip(), str(album).casefold().strip())
    now = time.monotonic()
    with _CACHE_LOCK:
        if memo_key in _album_year_memo:
            cached = _album_year_memo[memo_key]
            if isinstance(cached, tuple) and len(cached) == 2:
                cached_at, cached_year = cached
                if now - float(cached_at or 0.0) < _ALBUM_YEAR_MEMO_TTL_SECONDS:
                    return cached_year
            _album_year_memo.pop(memo_key, None)
    year: int | None = None
    try:
        from sqlalchemy import text as _text
        from db.engine import db_session
        with db_session() as session:
            row = session.execute(
                _text(
                    "SELECT MIN(release_year) AS y FROM tracks "
                    "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                    "AND album = :album AND release_year IS NOT NULL"
                ),
                {"artist": artist, "album": album},
            ).first()
            raw_year = row._mapping.get("y") if row else None
        year = int(raw_year) if raw_year else None
    except Exception:
        year = None
    # The NEGATIVE answer is memoised with a TTL so a stale missing year does
    # not live forever.
    with _CACHE_LOCK:
        _album_year_memo[memo_key] = (time.monotonic(), year)
        while len(_album_year_memo) > 20000:
            try:
                _album_year_memo.pop(next(iter(_album_year_memo)))
            except (StopIteration, KeyError):
                break
    return year


SINGLE_RELEASE_LEAD_YEARS = 1


def get_dynamic_z_threshold(track_count: int, release_year: int | None = None, is_compilation: bool = False) -> float:
    if track_count < 5:
        threshold = 1.5
    elif track_count < 10:
        threshold = 1.7
    elif track_count < 50:
        threshold = 1.8
    elif track_count < 200:
        threshold = 1.7
    else:
        threshold = 1.6
        
    if release_year and release_year < 2000:
        reduction = min(0.3, (2000 - release_year) * 0.02)
        threshold = max(1.2, threshold - reduction)
        
    if is_compilation:
        threshold = min(threshold + 0.2, 2.5)
    return threshold


# ── Stage 3-4: Source confidence ──────────────────────────────────────────

def _source_confidence_levels() -> dict[str, str]:
    feats: dict[str, Any] = {}
    try:
        from helpers.config_helpers import get_config
        cfg = get_config()
        feats = cfg.get("features", {}) or {}
    except Exception:
        feats = {}
        
    defaults = {
        "discogs": "high",
        "musicbrainz": "medium",
        "discogs_video": "medium",
        "lastfm": "medium",
        "radio_edit": "medium",
    }
    keys = {
        "discogs": "source_discogs_confidence",
        "musicbrainz": "source_musicbrainz_confidence",
        "discogs_video": "source_discogs_video_confidence",
        "lastfm": "source_lastfm_confidence",
        "radio_edit": "source_radio_edit_confidence",
    }
    
    result: dict[str, str] = {}
    for src, default in defaults.items():
        val = str(feats.get(keys[src], default) or default).lower()
        result[src] = val if val in ("high", "medium", "low") else default
    return result


def _always_check_discogs_video() -> bool:
    try:
        from helpers.config_helpers import get_config
        cfg = get_config() or {}
        sd = cfg.get("single_detection", {}) or {}
        return bool(sd.get("always_check_discogs_video", False))
    except Exception:
        return False


# ── Stage 5-7: Source detection methods ───────────────────────────────────

def _get_lb_artist_context_cached(artist_mbid: str) -> dict[str, Any]:
    if not artist_mbid:
        return {"threshold": 0, "total": 0}
        
    with _CACHE_LOCK:
        if artist_mbid in _lb_artist_context_cache:
            return _lb_artist_context_cache[artist_mbid]
            
    try:
        from services.enrichment.single_detection_context_service import get_artist_listenbrainz_context
        ctx = get_artist_listenbrainz_context(artist_mbid)
        cacheable = isinstance(ctx, dict) and ("threshold" in ctx or "total" in ctx)
    except Exception:
        ctx = {"threshold": 0, "total": 0}
        cacheable = False
        
    if cacheable:
        with _CACHE_LOCK:
            _lb_artist_context_cache[artist_mbid] = ctx
    return ctx


def _is_promo_only_group(group: dict[str, Any], mb_client: Any = None) -> bool:
    """True when every MusicBrainz release in this release group is Promotion.

    The search index sometimes omits nested release statuses, so a matched
    group without statuses is resolved through its release-group detail
    (``inc=releases``) before deciding. Promo-only singles still count for
    single detection, but are capped at medium confidence downstream.
    """
    if not isinstance(group, dict):
        return False
    try:
        from services.enrichment.musicbrainz_service import (
            release_group_is_promotion_only,
            release_group_statuses,
        )

        if release_group_statuses(group):
            return release_group_is_promotion_only(group)
        group_id = str(group.get("id") or "").strip()
        getter = getattr(mb_client, "get_release_group", None) if mb_client else None
        if group_id and callable(getter):
            try:
                detail = getter(group_id, inc="releases")
            except TypeError:
                try:
                    detail = getter(group_id, inc="releases", timeout=10.0)
                except Exception:
                    detail = {}
            except Exception:
                detail = {}
            if isinstance(detail, dict) and release_group_statuses(detail):
                return release_group_is_promotion_only(detail)
    except Exception:
        pass
    releases = group.get("releases") or []
    statuses = [
        str(r.get("status") or "").strip().lower()
        for r in releases
        if isinstance(r, dict) and r.get("status")
    ]
    return bool(statuses) and all(s == "promotion" for s in statuses)


def _release_is_promo_only(release: Any, mb_client: Any = None) -> bool:
    if not isinstance(release, dict):
        return False
    status = str(release.get("status") or "").strip().lower()
    if status:
        return status == "promotion"
    group = release.get("release-group") or {}
    if isinstance(group, dict) and group:
        return _is_promo_only_group(group, mb_client)
    return False


def _release_group_is_single_or_ep(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    primary = str(
        group.get("primary-type") or group.get("primary_type") or ""
    ).strip().casefold()
    return primary in {"single", "ep"}


def _mb_search_cache_is_clean(drops_before: int) -> bool:
    try:
        from api_clients import musicbrainz_http as _mb

        if int(_mb.circuit_drop_count() or 0) != int(drops_before):
            return False
        if float(_mb.circuit_remaining_seconds() or 0.0) > 0.0:
            return False
    except Exception:
        return True
    return True


def _cached_mb_release_group_search(query: str, limit: int, mb_client: Any) -> list[dict[str, Any]]:
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _mb_single_rg_cache.get(query)
        if cached is not None:
            cached_at, found = cached
            if now - cached_at < _MB_SINGLE_RG_CACHE_TTL_SECONDS:
                return [dict(item) for item in found if isinstance(item, dict)]
            _mb_single_rg_cache.pop(query, None)
        inflight = _mb_single_rg_inflight.get(query)
        if inflight is None:
            inflight = threading.Event()
            _mb_single_rg_inflight[query] = inflight
            leader = True
        else:
            leader = False

    if not leader:
        # Another thread/request is already asking MusicBrainz the same
        # question; wait for its answer instead of stacking a duplicate row.
        inflight.wait(timeout=60.0)
        with _CACHE_LOCK:
            cached = _mb_single_rg_cache.get(query)
            if cached is not None:
                return [dict(item) for item in cached[1] if isinstance(item, dict)]
        return []

    try:
        try:
            from api_clients import musicbrainz_http as _mb

            drops_before = int(_mb.circuit_drop_count() or 0)
        except Exception:
            drops_before = 0

        try:
            found = mb_client.search_release_groups(query, limit=limit) or []
        except Exception:
            return []

        if not _mb_search_cache_is_clean(drops_before):
            return found

        stored = [dict(item) for item in found if isinstance(item, dict)]
        with _CACHE_LOCK:
            _mb_single_rg_cache[query] = (time.monotonic(), stored)
            while len(_mb_single_rg_cache) >= _MB_SINGLE_RG_CACHE_MAX:
                try:
                    _mb_single_rg_cache.pop(next(iter(_mb_single_rg_cache)))
                except (StopIteration, KeyError):
                    break
        return stored
    finally:
        with _CACHE_LOCK:
            _mb_single_rg_inflight.pop(query, None)
        inflight.set()


def _match_cached_single_title(
    title: str,
    cached_singles: set[str] | None,
    cached_promos: set[str] | None = None,
) -> dict[str, Any] | None:
    """Match a track title against the artist's pre-fetched MusicBrainz single titles.

    Mirrors the release-group search-result comparison — edition-annotation
    compatible, exact or fuzzy >= 0.85 — without paying a per-track
    ``arid:… AND releasegroup:"title"`` MusicBrainz search. The titles come from
    the artist prefetch (``release_cache_service``), a lowercased set.
    Returns the match metadata (``match_quality`` / ``is_promo``) or None.
    """
    if not cached_singles:
        return None
    cleaned = strip_featured_guest_suffix(
        strip_remaster_qualifier(strip_single_release_suffix(title) or title)
    )
    target = normalize_title_for_lookup(cleaned)
    if not target:
        return None
    promo_keys = {single_match_key(t) for t in (cached_promos or set())}
    best_title: str | None = None
    best_quality: str | None = None
    for candidate in cached_singles:
        cand = str(candidate or "").strip()
        if not cand:
            continue
        if not edition_annotations_compatible(title, cand):
            continue
        norm = normalize_title_for_lookup(
            strip_single_release_suffix(cand) or cand
        )
        if not norm:
            continue
        if norm == target:
            best_title, best_quality = cand, "exact"
            break
        if _HAVE_RAPIDFUZZ:
            match = (_fuzz.token_set_ratio(norm, target) / 100.0) >= 0.85
        else:
            from difflib import SequenceMatcher as _SM

            match = _SM(None, norm, target).ratio() >= 0.85
        if match and best_quality != "exact":
            best_title, best_quality = cand, "fuzzy"
    if best_quality is None:
        return None
    metadata: dict[str, Any] = {"match_quality": best_quality}
    if best_title is not None and promo_keys and single_match_key(best_title) in promo_keys:
        metadata["is_promo"] = True
    return metadata


def _detect_musicbrainz(title: str, artist: str, artist_mbid: str | None,
                        album_track_count: int | None, mb_client: Any = None,
                        mb_cached_singles: set[str] | None = None,
                        mb_cached_promos: set[str] | None = None,
                        recording_mbid: str | None = None,
                        duration: float | None = None,
                        mb_cache_complete: bool = False) -> dict[str, Any]:
                        
    if mb_cached_singles:
        normalized = single_match_key(title)
        if normalized in {single_match_key(t) for t in mb_cached_singles}:
            is_promo = normalized in {
                single_match_key(t) for t in (mb_cached_promos or set())
            }
            metadata = {"match_quality": "exact"}
            if is_promo:
                metadata["is_promo"] = True
            return {"source": "musicbrainz", "matched": True, "confidence": 0.9,
                    "metadata": metadata, "cached": True}
        # ⭐ The prefetched artist single list is a superset of what a per-track
        # release-group search could answer: try a local fuzzy match first.
        _cached_match = _match_cached_single_title(
            title, mb_cached_singles, mb_cached_promos
        )
        if _cached_match is not None:
            return {"source": "musicbrainz", "matched": True, "confidence": 0.9,
                    "metadata": _cached_match, "cached": True}
    try:
        if mb_client is None:
            from services.enrichment.musicbrainz_service import get_shared_mb_client
            mb_client = get_shared_mb_client()

        import time as _time
        _MB_BUDGET_S = 45.0
        _mb_deadline = _time.monotonic() + _MB_BUDGET_S
        try:
            from api_clients import musicbrainz_http as _mb

            _mb_drops_before = int(_mb.circuit_drop_count() or 0)
        except Exception:
            _mb_drops_before = 0

        def _within_budget() -> bool:
            return _time.monotonic() < _mb_deadline

        matched = False
        promo_only = False
        match_quality: str | None = None

        # ⭐ The remaster qualifier comes off BEFORE the single lookup: the
        # single releases are filed under the plain title ("Higher"), and the
        # library copy may say "Higher (remastered 2024)". The mastering pass
        # says nothing about whether the song was a single.
        clean_title = strip_featured_guest_suffix(
            strip_remaster_qualifier(strip_single_release_suffix(title) or title)
        )

        # A singles-only scan skips the metadata stage that normally resolves
        # the recording MBID, so MusicBrainz only had a text search to work
        # with. Resolve the recording here and reuse it for the release-group
        # check; the caller persists the ID when it was previously missing.
        if not recording_mbid and _within_budget():
            try:
                from services.enrichment.musicbrainz_service import get_shared_mb_service

                _mb_service = get_shared_mb_service()
                if hasattr(_mb_service, "get_suggested_mbid"):
                    recording_mbid, _ = _mb_service.get_suggested_mbid(
                        clean_title,
                        artist,
                        duration_seconds=duration,
                    )
                    recording_mbid = str(recording_mbid or "").strip() or None
            except Exception as exc:
                logger.debug(
                    "Recording MBID resolution for single detection failed",
                    artist=artist,
                    track=title,
                    error=str(exc),
                )

        _recording_releases_checked = False
        if recording_mbid and not matched and _within_budget():
            try:
                _rec = mb_client.get_recording(recording_mbid)
                if _rec:
                    # The recording's own releases were inspected below — the
                    # ISRC lookup in ``detect_single_for_track`` would return
                    # this same recording and the same releases.
                    _recording_releases_checked = True
                    _rec_title = str(_rec.get("title") or "")
                    _norm_rec = normalize_title_for_lookup(
                        strip_single_release_suffix(_rec_title) or _rec_title
                    )
                    _norm_track = normalize_title_for_lookup(
                        strip_single_release_suffix(title) or title
                    )
                    _title_ok = bool(
                        _norm_rec
                        and _norm_track
                        and (
                            _norm_rec == _norm_track
                            or (
                                _HAVE_RAPIDFUZZ
                                and (_fuzz.token_set_ratio(_norm_rec, _norm_track) / 100.0) >= 0.85
                            )
                        )
                    )
                    if _title_ok:
                        _matched_release_flags: list[bool] = []
                        for _rel in _rec.get("releases") or []:
                            if not isinstance(_rel, dict):
                                continue
                            _rg = _rel.get("release-group") or {}
                            _pt = str(_rg.get("primary-type") or "").lower()
                            if _pt in ("single", "ep"):
                                _matched_release_flags.append(
                                    _release_is_promo_only(_rel, mb_client)
                                )
                        if _matched_release_flags:
                            matched = True
                            match_quality = (
                                "exact" if _norm_rec == _norm_track else "fuzzy"
                            )
                            promo_only = all(_matched_release_flags)
                    if matched:
                        logger.debug("Recording release-group confirms single", recording_mbid=recording_mbid, artist=artist, track=title)
            except Exception as exc:
                logger.debug("Recording release-group single check failed", recording_mbid=recording_mbid, error=str(exc))
                
        # ⭐ WHEN THE ARTIST'S MB SINGLE LIST WAS PREFETCHED FRESH
        # (``mb_cache_complete``), the per-track release-group search and the
        # artist-wide single/EP searches can only repeat those same groups —
        # the local match above already checked them. Skip the searches.
        _artist_scoped_search_done = bool(mb_cache_complete)
        if (
            artist_mbid
            and hasattr(mb_client, "search_release_groups")
            and _within_budget()
            and not matched
            and not _artist_scoped_search_done
        ):
            try:
                from difflib import SequenceMatcher as _SM
                target = normalize_title_for_lookup(clean_title)
                lucene_title = normalize_title_for_lucene_query(clean_title)
                candidates: list[dict[str, Any]] = []
                # One artist+title query instead of separate single/EP queries;
                # the primary type is filtered locally. This halves release-group
                # traffic for every non-single album track.
                _found = _cached_mb_release_group_search(
                    f'arid:{artist_mbid} AND releasegroup:"{escape_lucene_special_chars(lucene_title)}"',
                    limit=25,
                    mb_client=mb_client,
                )
                candidates += [
                    group for group in _found
                    if _release_group_is_single_or_ep(group)
                ]
                if not candidates and _mb_search_cache_is_clean(_mb_drops_before):
                    for _pt in ("single", "ep"):
                        if not _within_budget() or not _mb_search_cache_is_clean(_mb_drops_before):
                            break
                        _found = _cached_mb_release_group_search(
                            f"arid:{artist_mbid} AND primarytype:{_pt}", limit=100,
                            mb_client=mb_client,
                        )
                        candidates += [
                            group for group in _found
                            if _release_group_is_single_or_ep(group)
                        ]
                        if not candidates and not _mb_search_cache_is_clean(_mb_drops_before):
                            break

                _matched_groups: list[dict[str, Any]] = []
                _matched_exact = False
                for group in candidates:
                    rg_title = str(group.get("title") or "")
                    if not edition_annotations_compatible(title, rg_title):
                        continue
                    norm_rg = normalize_title_for_lookup(strip_single_release_suffix(rg_title) or rg_title)
                    
                    if norm_rg == target or (
                        (_fuzz.token_set_ratio(norm_rg, target) / 100.0) >= 0.85
                        if _HAVE_RAPIDFUZZ
                        else _SM(None, norm_rg, target).ratio() >= 0.85
                    ):
                        _matched_groups.append(group)
                        if norm_rg == target:
                            _matched_exact = True
                if _matched_groups:
                    matched = True
                    match_quality = "exact" if _matched_exact else "fuzzy"
                    promo_only = all(
                        _is_promo_only_group(group, mb_client)
                        for group in _matched_groups
                    )
                if _mb_search_cache_is_clean(_mb_drops_before):
                    _artist_scoped_search_done = True
            except Exception as exc:
                logger.debug("Artist-scoped MB single lookup failed", artist=artist, track=title, error=str(exc))

        if (
            not matched
            and not _artist_scoped_search_done
            and _within_budget()
            and _mb_search_cache_is_clean(_mb_drops_before)
        ):
            from services.enrichment.musicbrainz_service import get_shared_mb_service
            svc = get_shared_mb_service()
            if hasattr(svc, "single_match_details"):
                _details = svc.single_match_details(
                    clean_title, artist, album_track_count=album_track_count
                )
                matched = bool((_details or {}).get("matched"))
                promo_only = bool((_details or {}).get("promo_only"))
            else:
                matched = bool(svc.is_single(clean_title, artist, album_track_count=album_track_count))
            if matched:
                # The service falls back to text search; it cannot prove an
                # exact release-group match here.
                match_quality = "fuzzy"
            
        release_date = None
        if matched and _within_budget():
            try:
                if hasattr(mb_client, "get_single_release_date"):
                    release_date = mb_client.get_single_release_date(title, artist, artist_mbid=artist_mbid)
            except Exception:
                pass
                
        metadata: dict[str, Any] = {}
        if recording_mbid:
            metadata["recording_mbid"] = recording_mbid
        if _recording_releases_checked:
            metadata["recording_releases_checked"] = True
        if release_date:
            metadata["release_date"] = release_date
        if matched and match_quality:
            metadata["match_quality"] = match_quality
        if matched and promo_only:
            metadata["is_promo"] = True
            
        # A breaker drop / HTTP failure is not evidence that the track is not
        # a single. Mark it as an error so the persisted negative cache skips it.
        _mb_failed = not _mb_search_cache_is_clean(_mb_drops_before)
        return {
            "source": "musicbrainz",
            "matched": matched,
            "confidence": 0.9 if matched else 0.0,
            "metadata": metadata,
            **({"error": True} if _mb_failed else {}),
        }
                
    except Exception as exc:
        logger.debug("MusicBrainz single detection failed", artist=artist, track=title, error=str(exc))
        return {"source": "musicbrainz", "matched": False, "confidence": 0.0,
                "metadata": {}, "error": True}


def _detect_discogs(title: str, artist: str, album: str | None,
                    discogs_token: str | None, duration: float | None = None,
                    is_special_edition: bool = False,
                    cached_single_titles: set[str] | None = None,
                    cached_promo_titles: set[str] | None = None) -> dict[str, Any]:
    token = discogs_token or os.environ.get("DISCOGS_TOKEN", "")
    if not token:
        try:
            from helpers.config_helpers import get_config
            cfg = get_config()
            token = (cfg.get("api_integrations", {}).get("discogs", {}) or {}).get("token", "") or ""
        except Exception:
            token = ""
            
    if not token or token.lower() in ("your_discogs_token", "your_token", "placeholder"):
        return {"source": "discogs", "matched": False, "confidence": 0.0, "metadata": {}}
        
    if cached_single_titles:
        normalized = single_match_key(title)
        if normalized in {single_match_key(t) for t in cached_single_titles}:
            is_promo = bool(cached_promo_titles) and normalized in {
                single_match_key(t) for t in cached_promo_titles
            }
            return {"source": "discogs", "matched": True,
                    "confidence": 0.85,
                    "metadata": {"is_promo": is_promo, "similarity_ratio": 1.0},
                    "cached": True}
    try:
        from services.enrichment.discogs_service import (
            _get_service as _get_discogs_service,
            calculate_discogs_confidence,
        )
        svc = _get_discogs_service(token)
        ctx = {"album": album, "is_special_edition": is_special_edition} if album else {"is_special_edition": is_special_edition}
        
        if hasattr(svc, "get_single_status"):
            st = svc.get_single_status(title, artist, album_context=ctx)
            if st.get("error"):
                return {"source": "discogs", "matched": False, "confidence": 0.0,
                        "metadata": {}, "error": True}
            matched_raw = bool(st.get("is_single"))
            is_promo = bool(st.get("is_promo"))
            year = st.get("release_year")
            similarity = float(st.get("similarity") or 0.0)
            artist_verified = bool(st.get("artist_verified", False))
        else:
            matched_raw = bool(svc.is_single(title, artist, album_context=ctx))
            is_promo = False
            year = None
            similarity = 1.0
            artist_verified = True
            if matched_raw and hasattr(svc, "get_single_release_year"):
                year = svc.get_single_release_year(title, artist)
                
        calc = calculate_discogs_confidence(title, similarity, artist_verified)
        matched = bool(matched_raw and calc["matched"])
        # ``calc`` was called WITHOUT ``is_promo`` (a verified exact promo
        # match stays at the full 0.85 here; ``determine_final_status`` caps
        # it at "medium" downstream via the flag), but calc's metadata ALWAYS
        # carries ``is_promo=False`` — updating with it first clobbered the
        # service's real flag, so a full-path promo-only match could never be
        # downgraded and counted as a commercial single instead.
        metadata: dict[str, Any] = dict(calc.get("metadata") or {})
        metadata["is_promo"] = bool(is_promo)
        
        if year:
            metadata["release_year"] = year
            
        return {"source": "discogs", "matched": matched,
                "confidence": calc["confidence"] if matched else 0.0,
                "metadata": metadata}
    except Exception as exc:
        logger.debug("Discogs single detection failed", artist=artist, track=title, error=str(exc))
        return {"source": "discogs", "matched": False, "confidence": 0.0,
                "metadata": {}, "error": True}


def _detect_discogs_video(title: str, artist: str,
                          discogs_token: str | None = None) -> dict[str, Any]:
    token = discogs_token or os.environ.get("DISCOGS_TOKEN", "")
    if not token:
        try:
            from helpers.config_helpers import get_config
            cfg = get_config()
            token = (cfg.get("api_integrations", {}).get("discogs", {}) or {}).get("token", "") or ""
        except Exception:
            token = ""
            
    if not token or token.lower() in ("your_discogs_token", "your_token", "placeholder"):
        return {"source": "discogs_video", "matched": False, "confidence": 0.0, "metadata": {}}
        
    try:
        from services.enrichment.discogs_service import _get_service
        svc = _get_service(token)
        matched = bool(svc.has_official_video(title, artist)) if hasattr(svc, "has_official_video") else False
        return {"source": "discogs_video", "matched": matched,
                "confidence": 0.5 if matched else 0.0, "metadata": {}}
    except Exception as exc:
        logger.debug("Discogs video detection failed", artist=artist, track=title, error=str(exc))
        return {"source": "discogs_video", "matched": False, "confidence": 0.0, "metadata": {}}


def _detect_lastfm(artist: str, album: str, title: str, lastfm_client: Any = None) -> bool:
    if not lastfm_client:
        return False
        
    try:
        if lastfm_client.check_track_as_single(artist, title):
            return True
    except Exception:
        pass

    album_key = (artist.casefold(), album.casefold())
    
    with _CACHE_LOCK:
        count = _album_track_count_cache.get(album_key)
        
    if count is None:
        try:
            count = lastfm_client.get_album_track_count(artist, album)
            with _CACHE_LOCK:
                _album_track_count_cache[album_key] = count
        except Exception:
            count = 0
            
    if 1 <= count <= 3:
        return True
    if 4 <= count <= 6:
        with _CACHE_LOCK:
            title_track = _album_title_track_cache.get(album_key)
            
        if title_track is None:
            try:
                title_track = bool(lastfm_client.has_title_track(artist, album))
            except Exception:
                return True
            with _CACHE_LOCK:
                _album_title_track_cache[album_key] = title_track
        return title_track

    if count == 0 or count >= 7:
        try:
            if hasattr(lastfm_client, "search_album"):
                target = normalize_title_for_lookup(strip_featured_guest_suffix(title) or title)
                single_marker = re.compile(
                    r"\s*[-–—]?\s*(?:single|ep)\s*$", flags=re.IGNORECASE
                )
                for alb in lastfm_client.search_album(title, artist=artist, limit=30) or []:
                    alb_name = str(alb.get("name") or "").strip()
                    if not alb_name:
                        continue
                    if single_marker.search(alb_name):
                        base = single_marker.sub("", alb_name).strip()
                        if not edition_annotations_compatible(title, base):
                            continue
                        if normalize_title_for_lookup(base) == target:
                            return True
                        continue
                    alb_target = normalize_title_for_lookup(
                        strip_featured_guest_suffix(alb_name) or alb_name
                    )
                    if alb_target != target:
                        continue
                    if not edition_annotations_compatible(title, alb_name):
                        continue
                    try:
                        candidate_count = lastfm_client.get_album_track_count(
                            artist, alb_name
                        )
                    except Exception:
                        candidate_count = 0
                    if 1 <= int(candidate_count or 0) <= 3:
                        return True
                    if 4 <= int(candidate_count or 0) <= 6 and hasattr(
                        lastfm_client, "has_title_track"
                    ):
                        try:
                            if lastfm_client.has_title_track(artist, alb_name):
                                return True
                        except Exception:
                            pass
        except Exception:
            pass
            
    return False


# ── Stage 8: Final decision ────────────────────────────────────────────────

def determine_final_status(
    discogs: bool = False, musicbrainz: bool = False,
    album_z: float = 0.0, artist_z: float = 0.0,
    is_remastered_only: bool = False,
    is_title_track: bool = False, is_compilation: bool = False,
    zscore_high: float = 1.0, zscore_medium: float = 0.6,
    high_sources: int = 0, medium_sources: int = 0,
    metadata_medium_sources: int = 0,
    discogs_promo: bool = False, musicbrainz_promo: bool = False,
    z_standout: bool = False,
) -> str:
    max_z = album_z if album_z else artist_z
    if is_compilation:
        max_z = 0.0
        
    high = high_sources
    medium = medium_sources
    metadata_medium = max(0, metadata_medium_sources)
    if metadata_medium > medium:
        metadata_medium = medium

    if discogs_promo and high == 0:
        return 'medium'
    if musicbrainz_promo and high == 0:
        return 'medium'

    if max_z >= max(0.0, zscore_high):
        if high >= 1 or medium >= 2:
            verdict = 'high'
        elif metadata_medium >= 1:
            verdict = 'medium'
        else:
            verdict = 'none'
    elif max_z > max(0.0, zscore_medium):
        if high >= 1:
            verdict = 'high'
        elif metadata_medium >= 1 or medium >= 2:
            verdict = 'medium'
        else:
            verdict = 'none'
    else:
        if is_remastered_only or high >= 1 or medium >= 2 or metadata_medium >= 1:
            if high >= 1:
                verdict = 'high'
            elif medium >= 1 and not is_title_track:
                verdict = 'medium'
            else:
                verdict = 'none'
        elif is_title_track and medium >= 1:
            verdict = 'medium'
        else:
            verdict = 'none'

    if verdict == 'none' and (discogs or musicbrainz) and (high >= 1 or medium >= 1):
        return 'high' if high >= 1 else 'medium'
        
    return verdict


# ── Main entry point ──────────────────────────────────────────────────────

def detect_single_for_track(
    title: str,
    artist: str,
    album_track_count: int = 1,
    spotify_results_cache: dict[str, Any] | None = None,
    verbose: bool = False,
    discogs_token: str | None = None,
    track_id: str | None = None,
    album: str | None = None,
    album_release_date: str | None = None,
    isrc: str | None = None,
    duration: float | None = None,
    popularity: float | None = None,
    album_type: str | None = None,
    use_advanced_detection: bool = True,
    zscore_threshold: float = 1.0,
    album_is_underperforming: bool = False,
    artist_median_popularity: float = 0.0,
    lastfm_client: Any = None,
    track_repo: Any = None,
    persist_result: bool = True,
    mb_cached_singles: set[str] | None = None,
    mb_cached_promos: set[str] | None = None,
    mb_singles_cache_complete: bool = False,
    discogs_cached_singles: set[str] | None = None,
    discogs_cached_promos: set[str] | None = None,
    artist_mbid: str | None = None,
    recording_mbid: str | None = None,
    mb_client: Any = None,
    listenbrainz_listens: int | None = None,
    lastfm_listeners: int | None = None,
    album_lf_listeners: list[float] | None = None,
    album_lb_listens: list[float] | None = None,
    album_popularity_override: list[float] | None = None,
    artist_stats_override: list[float] | None = None,
    artist_listen_override: list[float] | None = None,
    is_va_compilation: bool | None = None,
    chart_confirmed: bool = False,
    user_flagged_single: bool = False,
    chart_entry_confirmed: bool = False,
    user_single_flag: bool = False,
) -> dict[str, Any]:
    title = title or ""
    artist = artist or ""
    # ⭐ The remaster qualifier is not part of the song's identity for single
    # detection: a remaster of a studio single IS that single. The lookup
    # title therefore drops it, while the ORIGINAL title is kept for the
    # variant checks below (a radio edit is still a different release).
    lookup_title = strip_remaster_qualifier(strip_single_release_suffix(title))
    logger.debug("Checking track single status", artist=artist, track=title)

    if not title or not artist:
        return {"is_single": False, "confidence": "low", "confidence_score": 0.0, "sources": [], "reasons": ["missing_title_or_artist"]}

    cached_negative = _cached_negative_single_result(recording_mbid, isrc)
    if cached_negative is not None:
        if persist_result and track_repo and track_id:
            _persist_single_result(track_repo, track_id, cached_negative)
        return cached_negative

    if should_skip_single_detection(title, album_type=album_type):
        if _is_live_single_candidate(title, album_type):
            live_result = _live_recording_single_result(
                title=title,
                artist=artist,
                recording_mbid=recording_mbid,
                isrc=isrc,
                album_release_date=album_release_date,
                mb_client=mb_client,
            )
            if live_result is not None:
                if persist_result and track_repo and track_id:
                    _persist_single_result(track_repo, track_id, live_result)
                return live_result
        return {"is_single": False, "confidence": "low", "confidence_score": 0.0, "sources": [], "reasons": ["alternate_or_live_version"]}

    if is_va_compilation is not None:
        is_compilation = is_va_compilation
    else:
        is_compilation = is_compilation_album(album_type, album or "")
        
    is_special = is_special_edition_album(album or "")
    is_remastered = is_remastered_only_variant(title)

    _stats_artist = artist
    artist_vals: list[float] = []
    album_vals: list[float] = []
    album_z = 0.0
    artist_z = 0.0
    
    if popularity is not None and popularity > 0 and not is_compilation:
        try:
            if artist_listen_override and lastfm_listeners is not None:
                import math as _math
                _log_listens = [
                    _math.log10(max(float(v), 1.0))
                    for v in artist_listen_override
                    if float(v or 0) > 0
                ]
                if len(_log_listens) >= 5:
                    _track_log = _math.log10(max(float(lastfm_listeners), 1.0))
                    _med = stat_median(_log_listens)
                    _mad = stat_median([abs(v - _med) for v in _log_listens])
                    _spread = max(_mad * 1.4826, 0.25)
                    artist_z = (_track_log - _med) / _spread if _spread > 0 else 0
            else:
                if artist_stats_override:
                    artist_vals = list(artist_stats_override)
                else:
                    from services.popularity.popularity_stats_service import calculate_artist_stats
                    _, _, _raw_vals = calculate_artist_stats(None, _stats_artist)
                    if not _raw_vals:
                        _canon = strip_featured_artist(_stats_artist)
                        if _canon and _canon != _stats_artist:
                            _, _, _canon_vals = calculate_artist_stats(None, _canon)
                            if _canon_vals:
                                _stats_artist = _canon
                                _raw_vals = _canon_vals
                    artist_vals = _raw_vals

                if artist_vals:
                    art_med = stat_median(artist_vals)
                    art_mad = stat_median([abs(v - art_med) for v in artist_vals]) if artist_vals else 0
                    art_spread = max(art_mad * 1.4826, 10.0, 0.10 * art_med)
                    artist_z = (popularity - art_med) / art_spread if art_spread > 0 else 0

            if album:
                if album_popularity_override is not None:
                    album_vals = [float(v) for v in album_popularity_override if float(v or 0) > 0]
                else:
                    from services.popularity.popularity_stats_service import calculate_album_stats
                    _, _, album_vals = calculate_album_stats(None, _stats_artist, album)
                if album_vals:
                    alb_med = stat_median(album_vals)
                    alb_mad = stat_median([abs(v - alb_med) for v in album_vals]) if album_vals else 0
                    alb_spread = max(alb_mad * 1.4826, 10.0, 0.10 * alb_med)
                    album_z = (popularity - alb_med) / alb_spread if alb_spread > 0 else 0
        except Exception as exc:
            logger.debug("Z-score calculation failed", error=str(exc))

    z_composite = 0.0
    if popularity is not None and popularity > 0 and not is_compilation:
        z_composite = composite_listener_z(
            lastfm_listeners,
            listenbrainz_listens,
            _stats_artist,
            album,
            album_lf_listeners=album_lf_listeners,
            album_lb_listens=album_lb_listens,
        )

    z_low = artist_z < -1.0 and not is_compilation and not is_remastered

    discogs_confirmed = False
    musicbrainz_confirmed = False
    discogs_video_confirmed = False
    discogs_video_meta: dict[str, Any] = {}
    lastfm_confirmed = False
    radio_edit_found = False
    single_release_date_match = False

    reasons: list[str] = []
    sources: list[dict[str, Any]] = []
    
    if z_low:
        reasons.append("z_score_low")

    z_standout = False
    try:
        if is_instrumental_track_title(title):
            reasons.append("instrumental_version")
        else:
            artist_track_count = max(len(artist_vals or []), len(album_vals or []))
            standout_z = z_composite or album_z
            if artist_track_count >= 3 and standout_z > 0:
                dyn_threshold = get_dynamic_z_threshold(
                    artist_track_count,
                    None,
                    is_compilation,
                )
                if standout_z >= dyn_threshold:
                    z_standout = True
                    reasons.append("z_score_standout")
    except Exception as exc:
        logger.debug("Dynamic z-score standout check failed", artist=artist, track=title, error=str(exc))

    dr: dict[str, Any] = {"source": "discogs", "matched": False, "confidence": 0.0, "metadata": {}}
    if use_advanced_detection:
        dr = _detect_discogs(lookup_title, artist, album, discogs_token, duration=duration,
                             is_special_edition=is_special,
                             cached_single_titles=discogs_cached_singles,
                             cached_promo_titles=discogs_cached_promos)
        sources.append(dr)
        if dr["matched"]:
            discogs_confirmed = True
            reasons.append("discogs_matched")
            
    discogs_promo = bool((dr.get("metadata") or {}).get("is_promo"))

    # ── Early exit on full-confidence Discogs match ─────────────────────
    # A Discogs match with confidence >= 0.85 is the strongest single signal
    # the pipeline has (the final-status logic already treats it as a
    # definitive high source).  The old system returned at the first
    # high-confidence source; running the remaining MB / video / Last.fm /
    # ISRC arms for such tracks adds 2-10+ rate-limited calls each for no
    # change in the outcome.  Skip them and keep only the lightweight local
    # checks (radio-edit marker, release-date comparison, LB top-10 context).
    _discogs_full_confidence = bool(
        discogs_confirmed and float(dr.get("confidence") or 0) >= 0.85
    )

    if _discogs_full_confidence:
        mr = {"source": "musicbrainz", "matched": False, "confidence": 0.0, "metadata": {}}
        musicbrainz_promo = False
        sources.append(mr)
    else:
        mr = _detect_musicbrainz(lookup_title, artist, artist_mbid, album_track_count, mb_client=mb_client,
                                 mb_cached_singles=mb_cached_singles,
                                 mb_cached_promos=mb_cached_promos,
                                 recording_mbid=recording_mbid,
                                 duration=duration,
                                 mb_cache_complete=mb_singles_cache_complete)
        sources.append(mr)
        if mr["matched"]:
            musicbrainz_confirmed = True
            reasons.append("musicbrainz_matched")
        elif mr.get("error"):
            reasons.append("mb_unavailable")
            
        musicbrainz_promo = bool((mr.get("metadata") or {}).get("is_promo"))

    if dr.get("error"):
        reasons.append("discogs_unavailable")

    lb_top10 = False
    if listenbrainz_listens is not None and listenbrainz_listens > 0 and artist_mbid:
        _lb_ctx = _get_lb_artist_context_cached(artist_mbid)
        _lb_threshold = int(_lb_ctx.get("threshold") or 0)
        if _lb_threshold > 0 and int(listenbrainz_listens) >= _lb_threshold:
            # Protect against the "Legendary Album" effect where EVERY track on a classic album
            # surpasses the global artist threshold just by virtue of the album's massive popularity.
            is_legendary_rider = False
            if album_lb_listens and len(album_lb_listens) >= 3:
                _valid_lb = [float(x) for x in album_lb_listens if x > 0]
                if _valid_lb:
                    alb_med = stat_median(_valid_lb)
                    # A true single should perform noticeably better than the album median.
                    # If it's performing at or below the median (even with a 10% buffer), it's a deep cut.
                    if listenbrainz_listens <= alb_med * 1.1:
                        is_legendary_rider = True
                        
            if not is_legendary_rider:
                lb_top10 = True
                reasons.append("lb_top10")

    if has_single_or_radio_edit_marker(title):
        radio_edit_found = True
        reasons.append("radio_edit_marker")

    # Official-video detection is expensive (search + up to five master detail
    # requests) and is supporting evidence only. Skip it unless another
    # corroborating signal exists (or the operator explicitly forces it).
    _video_worth_checking = bool(
        z_standout or lb_top10 or radio_edit_found
    )
    if (
        use_advanced_detection
        and not discogs_confirmed
        and (not musicbrainz_confirmed or _always_check_discogs_video())
        and (_video_worth_checking or _always_check_discogs_video())
    ):
        dv = _detect_discogs_video(lookup_title, artist, discogs_token)
        if dv.get("matched"):
            discogs_video_confirmed = True
            # The service exposes a matched official video for this exact
            # artist/title; record the corroboration detail for scoring.
            discogs_video_meta = {
                "exact_title": True, "official": True, "similarity": 1.0,
            }
            reasons.append("discogs_video")

    if lastfm_client and not _discogs_full_confidence:
        lastfm_confirmed = _detect_lastfm(artist, album or "", lookup_title, lastfm_client)
        if lastfm_confirmed:
            reasons.append("lastfm_confirmed")

    if discogs_confirmed or musicbrainz_confirmed:
        single_release_year = _parse_release_year(
            mr.get("metadata", {}).get("release_date")
            or dr.get("metadata", {}).get("release_year")
        )
        album_release_year = _album_release_year(artist, album)
        if (
            single_release_year
            and album_release_year
            and (album_release_year - single_release_year) >= SINGLE_RELEASE_LEAD_YEARS
        ):
            single_release_date_match = True
            reasons.append("release_date_match")

    isrc_single_confirmed = False
    # Skip the per-track ISRC lookup when the recording's own releases were
    # already inspected by ``_detect_musicbrainz`` (same recording, same
    # releases, same answer) or when MusicBrainz already confirmed the single.
    _mb_releases_checked = bool(
        ((mr.get("metadata") or {}).get("recording_releases_checked"))
    )
    if (
        isrc
        and not _discogs_full_confidence
        and not musicbrainz_confirmed
        and not _mb_releases_checked
    ):
        try:
            if mb_client is None:
                from api_clients.musicbrainz_http import MusicBrainzHttpClient
                mb_client = MusicBrainzHttpClient()
            recordings = mb_client.lookup_by_isrc(isrc, inc="releases")
            for recording in recordings:
                for release in recording.get("releases", []):
                    rg = release.get("release-group") or {}
                    pt = (rg.get("primary-type") or rg.get("primary_type") or "").lower()
                    if pt in ("single", "ep"):
                        isrc_single_confirmed = True
                        reasons.append("isrc_single")
                        break
                if isrc_single_confirmed:
                    break
        except Exception as exc:
            logger.debug("ISRC single lookup failed", isrc=isrc, error=str(exc))

    for _src_flag, _src_name in (
        (isrc_single_confirmed, "isrc"),
        (lb_top10, "listenbrainz_top10"),
        (z_standout, "popularity_z_standout"),
        (radio_edit_found, "radio_edit"),
        (lastfm_confirmed, "lastfm"),
        (discogs_video_confirmed, "discogs_video"),
        (single_release_date_match, "release_date_match"),
    ):
        if _src_flag:
            sources.append({"source": _src_name, "matched": True, "confidence": 0.5})

    has_meta = discogs_confirmed or musicbrainz_confirmed
    is_title = normalize_title_strict(title) == normalize_title_strict(album or "")

    if isrc_single_confirmed:
        musicbrainz_confirmed = True

    _chart_evidence = bool(
        chart_confirmed
        or chart_entry_confirmed
        or any(
            isinstance(source, dict)
            and bool(source.get("matched"))
            and "chart" in str(source.get("source") or "").casefold()
            for source in sources
        )
    )
    _user_evidence = bool(user_flagged_single or user_single_flag)

    try:
        from services.popularity.popularity_config import get_zscore_thresholds
        _zth = get_zscore_thresholds()
        zscore_high = float(_zth.get("high", 1.0) or 1.0)
        zscore_medium = float(_zth.get("medium", 0.6) or 0.6)
    except Exception:
        zscore_high, zscore_medium = 1.0, 0.6

    # ``_discogs_full_confidence`` was computed before the early-exit above.
    _levels = _source_confidence_levels()
    _mb_quality = str((mr.get("metadata") or {}).get("match_quality") or "")
    if musicbrainz_confirmed:
        # An exact artist+title MusicBrainz single release-group is HIGH, not
        # the generic "MusicBrainz is a medium source" default. Fuzzy matches
        # stay medium. This is the Nosebleed Section case: MB names the release
        # group as Single, but the old default capped it at LOW/MEDIUM.
        if _mb_quality in ("exact", "cached"):
            _levels["musicbrainz"] = "high"
        elif _mb_quality == "fuzzy":
            _levels["musicbrainz"] = "medium"
    high_sources = 1 if (_chart_evidence or _user_evidence) else 0
    medium_sources = 0
    metadata_medium_sources = 0
    
    for _src, _confirmed in (
        ("discogs", discogs_confirmed),
        ("musicbrainz", musicbrainz_confirmed),
    ):
        if not _confirmed or _levels.get(_src, "high") == "low":
            continue
        _level = _levels.get(_src, "high")
        if _src == "discogs" and not _discogs_full_confidence and _level == "high":
            _level = "medium"
        if _src == "discogs" and discogs_promo and _level == "high":
            _level = "medium"
        if _src == "musicbrainz" and musicbrainz_promo and _level == "high":
            _level = "medium"
        if _level == "high":
            high_sources += 1
        else:
            medium_sources += 1
            metadata_medium_sources += 1
            
    if discogs_video_confirmed and _levels.get("discogs_video", "medium") != "low":
        medium_sources += 1
        metadata_medium_sources += 1
    if lastfm_confirmed and _levels.get("lastfm", "medium") != "low":
        medium_sources += 1
        metadata_medium_sources += 1
    if radio_edit_found and _levels.get("radio_edit", "medium") != "low":
        medium_sources += 1
    if single_release_date_match:
        medium_sources += 1
        metadata_medium_sources += 1
    if isrc_single_confirmed:
        medium_sources += 1
        metadata_medium_sources += 1
    if lb_top10:
        medium_sources += 1

    _discogs_med_slot = 1 if (
        discogs_confirmed
        and _levels.get("discogs", "high") != "low"
        and not _discogs_full_confidence
    ) else 0
    _corroborating_medium = medium_sources - _discogs_med_slot

    final = determine_final_status(
        discogs=discogs_confirmed, musicbrainz=musicbrainz_confirmed,
        album_z=z_composite or album_z, artist_z=artist_z,
        is_remastered_only=is_remastered,
        is_title_track=is_title,
        is_compilation=is_compilation,
        zscore_high=zscore_high,
        zscore_medium=zscore_medium,
        high_sources=high_sources,
        medium_sources=medium_sources,
        metadata_medium_sources=metadata_medium_sources,
        discogs_promo=discogs_promo,
        musicbrainz_promo=musicbrainz_promo,
        z_standout=z_standout,
    )

    if (
        discogs_confirmed
        and not _discogs_full_confidence
        and final in ("none", "medium")
        and _corroborating_medium >= 1
    ):
        final = "high"

    if (
        z_low
        and final == "high"
        and high_sources < 2
        and medium_sources == 0
        and not (_chart_evidence or _user_evidence)
    ):
        final = "medium"

    # ── C7: high confidence requires a hard single authority ─────────────
    # Discogs-only, streaming-playlist-only, corroboration promotions and
    # popularity z-scores may establish a single, but cap at medium. High
    # requires exact MusicBrainz Single/EP evidence, a confirmed chart entry,
    # or an explicit user flag.
    if _chart_evidence:
        sources.append({"source": "chart", "matched": True, "confidence": 0.9})
        reasons.append("chart_confirmed")
    if _user_evidence:
        sources.append({"source": "user", "matched": True, "confidence": 1.0})
        reasons.append("user_flagged_single")
    _mb_hard_single = bool(
        musicbrainz_confirmed
        and not musicbrainz_promo
        and (
            _mb_quality in ("exact", "cached")
            or isrc_single_confirmed
        )
    )
    if final == "high" and not (
        _mb_hard_single or _chart_evidence or _user_evidence
    ):
        final = "medium"

    label_map = {"high": "high", "medium": "medium", "none": "low"}
    score_map = {"high": 1.0, "medium": 0.67, "none": 0.0}
    is_single = final in ("high", "medium")

    logger.debug(
        "Single detection concluded",
        artist=artist,
        track=title,
        album_z=album_z,
        artist_z=artist_z,
        discogs=discogs_confirmed,
        mb=musicbrainz_confirmed,
        lastfm=lastfm_confirmed,
        radio=radio_edit_found,
        isrc=isrc_single_confirmed,
        lb_top10=lb_top10,
        z_standout=z_standout,
        high_sources=high_sources,
        medium_sources=medium_sources,
        final_status=final,
    )

    _resolved_recording_mbid = str(
        (mr.get("metadata") or {}).get("recording_mbid") or ""
    ).strip()
    _single_date = str((mr.get("metadata") or {}).get("release_date") or "").strip()

    # ── SPEC §12: independent identity/campaign evidence and timing ──────
    try:
        from helpers.config_helpers import get_rating_v2_config
        from services.enrichment.single_evidence import score_single_evidence
        from services.popularity.rating_v2.evidence import (
            SingleClass,
            campaign_confidence,
            single_class,
            single_timing_class,
        )

        _v2cfg = get_rating_v2_config()
        _evidence = score_single_evidence(
            musicbrainz_exact_single_rg=_mb_hard_single,
            same_recording_mbid=bool(
                _resolved_recording_mbid and musicbrainz_confirmed
            ),
            same_canonical_song=False,
            discogs_exact_single=discogs_confirmed,
            discogs_video=discogs_video_meta,
            cfg=_v2cfg,
        )
        _timing = single_timing_class(
            _single_date, album_release_date, _v2cfg
        )
        _campaign = campaign_confidence(_timing)
        _class = single_class(
            _evidence["identity_confidence"],
            _campaign,
            _timing,
            _v2cfg,
            legacy_confidence=final,
        )
        if final == "medium" and _class.value in {
            "HIGH", "CONFIRMED", "CONFIRMED_ALBUM_CYCLE", "USER",
        }:
            _class = SingleClass.MEDIUM
        elif final == "none" and _class.value != "LOW":
            _class = SingleClass.LOW
    except Exception as exc:  # pragma: no cover - evidence is additive
        logger.debug("Single evidence scoring failed", error=str(exc))
        _evidence = {"identity_confidence": 0.0, "match_type": ""}
        _timing = None
        _campaign = 0.0
        _class = None

    result = {
        "is_single": is_single,
        "confidence": label_map.get(final, "low"),
        "confidence_score": score_map.get(final, "low"),
        "sources": sources,
        "reasons": reasons or ["no_source_match"],
        "single_status": final,
        "single_identity_confidence": _evidence["identity_confidence"],
        "single_campaign_confidence": _campaign,
        "single_timing_class": getattr(_timing, "value", "UNKNOWN"),
        "single_confidence_class": getattr(_class, "value", ""),
        "single_match_type": _evidence["match_type"],
        "single_release_date": _single_date,
        **({"recording_mbid": _resolved_recording_mbid} if _resolved_recording_mbid else {}),
        "decision": {
            "album_z": round(album_z, 2),
            "artist_z": round(artist_z, 2),
            "z_composite": round(z_composite, 2),
            "z_low": bool(z_low),
            "high_sources": high_sources,
            "medium_sources": medium_sources,
            "is_title_track": is_title,
            "z_standout": bool(z_standout),
            "source_levels": {
                k: _levels.get(k) for k in (
                    "discogs", "musicbrainz", "discogs_video", "lastfm"
                )
            },
        },
    }

    if persist_result and track_repo and track_id:
        _persist_single_result(track_repo, track_id, result)
    if _is_negative_verdict_cacheable(result):
        _remember_negative_single_verdict(recording_mbid, isrc)

    return result

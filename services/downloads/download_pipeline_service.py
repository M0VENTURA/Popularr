"""Download pipeline service.

Orchestrates the end-to-end download processing pipeline:
1. Fetch ready-to-process queue items.
2. Resolve MusicBrainz release metadata.
3. Build structured search queries for slskd.
4. Score and rank results to pick the best match.
5. Execute downloads via slskd.
6. Update queue status and library records.

Coordinates between ``downloads/slskd_service``, ``enrichment/musicbrainz_service``,
and ``db/repositories``.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Dict

import structlog
from sqlalchemy import text

from db.engine import db_session
from db.repositories.library import upsert_musicbrainz_release
from db.repositories.queue import (
    get_ready_for_processing,
    mark_failed,
    update_queue_item,
)
from helpers.config_helpers import get_length_tolerance_seconds
from helpers.logging_config import log_queue, log_search, log_unified
from helpers.normalization_service import queue_duration_seconds
from services.downloads.slskd_service import SlskdService
from services.enrichment.musicbrainz_service import (
    fetch_musicbrainz_release_metadata,
    fetch_release_metadata,
    resolve_release_id,
)
from services.infrastructure.filesystem_service import create_monitoring_folder
from services.queue.queue_processing_service import (
    add_release_tracks_to_queue,
    add_release_tracks_to_queue_detailed,
)

logger = structlog.get_logger(__name__)

# =============================================================================
# PEER FAILURE MEMORY
# =============================================================================

_BLOCKED_PEER_TTL_SECONDS = int(
    os.environ.get("SLSKD_BLOCKED_PEER_TTL_SECONDS", "86400")
)
#: How long two stalls are considered "repeated". This was 2h, but the
#: reported mirror peers (AndamentaStanly / InukshukTestar) were retried every
#: ~2h08–2h51, so the second stall always fell OUTSIDE the window and the
#: username cooldown never fired — the same dead peers were selected forever.
#: A day lets the second attempt accumulate regardless of the backoff spacing.
_PEER_STALL_COOLDOWN_SECONDS = int(
    os.environ.get("SLSKD_PEER_STALL_COOLDOWN_SECONDS", "86400")
)
_PEER_STALL_THRESHOLD = 2
_blocked_peers: dict[tuple[str, str], float] = {}
_peer_stall_timestamps: dict[str, list[float]] = {}
_blocked_usernames: dict[str, float] = {}


def _peer_key(username: str | None, filename: str | None) -> tuple[str, str]:
    """One spelling for a (peer, file) pair.

    ⚠️ THE REASON BLOCKS NEVER WORKED. Search results carry the peer's path
    with BACKSLASHES (``shared\\d-side\\BIGBANG\\...``) while the completion
    service blocks the path it stored with FORWARD slashes
    (``shared/d-side/BIGBANG/...``). The raw strings never matched, so the log
    printed "Blocked peer" for ``mugilaw`` about 20 times while the same file
    kept being selected. Both sides now normalise separators and case.
    """
    name = str(filename or "").replace("\\", "/").strip().casefold()
    return (str(username or "").strip().casefold(), name)


def _block_peer(username: str | None, filename: str | None) -> None:
    """Remember that *username* rejected/failed this file for *ttl* seconds.

    In memory only (lost on restart). The per-queue-row record
    (``record_rejected_candidate``) is the durable one.
    """
    if not username or not filename:
        return
    _blocked_peers[_peer_key(username, filename)] = time.time() + _BLOCKED_PEER_TTL_SECONDS
    # Bounded: drop expired entries once the map gets large.
    if len(_blocked_peers) > 5000:
        now = time.time()
        for key in [k for k, until in _blocked_peers.items() if until < now]:
            _blocked_peers.pop(key, None)


def _record_peer_stall(username: str | None, filename: str | None = None) -> None:
    """Record a stalled transfer for *username* and cooldown the peer after repeated stalls."""
    if not username:
        return
    if filename:
        _block_peer(username, filename)
    uname = str(username).strip().casefold()
    if not uname:
        return
    now = time.time()
    recent = [
        ts for ts in _peer_stall_timestamps.get(uname, [])
        if now - ts < _PEER_STALL_COOLDOWN_SECONDS
    ]
    recent.append(now)
    _peer_stall_timestamps[uname] = recent
    if len(recent) >= _PEER_STALL_THRESHOLD:
        _blocked_usernames[uname] = now + _PEER_STALL_COOLDOWN_SECONDS
        logger.warning(
            "Placed peer on GLOBAL stall cooldown after repeated stalled transfers",
            scope="peer_globally_blocked",
            username=username,
            stall_count=len(recent),
            cooldown_seconds=_PEER_STALL_COOLDOWN_SECONDS,
        )


def _is_peer_blocked(username: str | None, filename: str | None) -> bool:
    if not username:
        return False
    now = time.time()
    uname = str(username).strip().casefold()
    user_until = _blocked_usernames.get(uname)
    if user_until is not None:
        if user_until < now:
            _blocked_usernames.pop(uname, None)
        else:
            return True
    if not filename:
        return False
    key = _peer_key(username, filename)
    blocked_until = _blocked_peers.get(key)
    if blocked_until is None:
        return False
    if blocked_until < now:
        _blocked_peers.pop(key, None)
        return False
    return True


def _filter_blocked_peers(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop search results from peers that recently failed this download."""
    if not _blocked_peers and not _blocked_usernames:
        return results
    return [
        r for r in results
        if not _is_peer_blocked(r.get("username"), r.get("filename"))
    ]


def _filter_rejected_for_item(
    results: list[dict[str, Any]],
    item: dict[str, Any],
) -> tuple[list[dict[str, Any]], int]:
    """Drop candidates already rejected FOR THIS QUEUE ROW (durable, per row).

    Returns ``(kept, dropped_count)``. Reads the row's stored record once; if
    the repository helper is unavailable, nothing is dropped.
    """
    if not results:
        return results, 0
    try:
        from db.repositories.queue import _candidate_key, get_rejected_candidate_keys

        keys = get_rejected_candidate_keys(item.get("id") or item)
    except Exception:
        return results, 0
    if not keys:
        return results, 0
    kept = [
        r for r in results
        if _candidate_key(r.get("username"), r.get("filename")) not in keys
        and _candidate_key("", r.get("filename")) not in keys
    ]
    return kept, len(results) - len(kept)


# =============================================================================
# TEXT NORMALISATION HELPERS
# =============================================================================

def _normalise(text_val: str) -> str:
    """Lower-case, strip, replace underscores, and collapse whitespace for comparison."""
    return re.sub(r"\s+", " ", re.sub(r"_+", " ", text_val.lower())).strip()


def _similarity(a: str, b: str) -> float:
    """Return a 0–1 similarity score between two strings."""
    return SequenceMatcher(None, _normalise(a), _normalise(b)).ratio()


def _expanded_artist_names(value: str) -> list[str]:
    """A credit's participants plus every local/MusicBrainz alias name."""
    raw = str(value or "").strip()
    if not raw:
        return []
    try:
        from helpers.normalization_service import split_artist_credit

        seeds = [raw, *(split_artist_credit(raw) or [])]
    except Exception:
        seeds = [raw]
    out: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        text = str(name or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)

    try:
        from services.metadata.artist_alias_service import get_artist_match_names
    except Exception:
        get_artist_match_names = None  # type: ignore[assignment]

    for seed in seeds:
        names = [seed]
        if get_artist_match_names is not None:
            try:
                names = get_artist_match_names(
                    seed,
                    include_musicbrainz=True,
                    allow_network=True,
                    require_known_mbid=True,
                ) or [seed]
            except Exception:
                names = [seed]
        for name in names:
            _add(name)
            try:
                for part in split_artist_credit(name) or []:
                    _add(part)
            except Exception:
                pass
    return out


def _length_tolerance_seconds() -> float:
    """The shared length tolerance (``matching.duration_tolerance_seconds``).

    Thin wrapper so the call sites read in this module's vocabulary, with a
    fallback: a broken config must never make the matcher reject everything.
    """
    try:
        return float(get_length_tolerance_seconds())
    except Exception:
        return 5.0


_TRACK_NUMBER_PREFIX_RE = re.compile(r"^\s*\d{1,3}(?:\s*-\s*\d{1,3})?\s*(?:[-\.\)]\s*|\s+)")
_UNICODE_DASH_SEPARATOR_RE = re.compile(r"\s+[\u2010\u2011\u2012\u2013\u2014\u2015]+\s+")
_SCENE_CRC32_SUFFIX_RE = re.compile(r"-[0-9a-fA-F]{8}$")


def _clean_filename_segment(segment: str) -> str:
    return re.sub(r"\s+", " ", segment.replace("_", " ")).strip()


def _parse_filename_parts(filename: str) -> dict[str, str | None]:
    """Try to extract artist, album, title, bitrate, and format from a Soulseek filename."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = name.rsplit(".", 1)[0] if "." in name else name
    name = _SCENE_CRC32_SUFFIX_RE.sub("", name)
    name = _UNICODE_DASH_SEPARATOR_RE.sub(" - ", name)

    result: dict[str, str | None] = {
        "artist": None,
        "album": None,
        "title": None,
        "has_track_number": False,
        "format": None,
    }

    ext_match = re.search(r"\.(flac|mp3|wav|aac|ogg|wma|m4a|opus)$", filename.lower())
    if ext_match:
        result["format"] = ext_match.group(1)

    parts = re.split(r"\s*-\s*", name)
    parts = [p.strip() for p in parts if p.strip()]

    if len(parts) >= 3:
        track_match = re.match(r"^(\d{1,3})(?:\s|$)", parts[-2])
        if track_match:
            result["artist"] = _clean_filename_segment(parts[0])
            result["album"] = _clean_filename_segment(parts[1]) if len(parts) >= 4 else None
            result["title"] = _clean_filename_segment(parts[-1])
            result["has_track_number"] = True
        elif re.match(r"^\d{1,3}$", parts[0]):
            # Scene / ripper naming: "14-delilah_bon-dead_men_dont_rape"
            result["artist"] = _clean_filename_segment(parts[1])
            result["album"] = _clean_filename_segment(parts[2]) if len(parts) >= 4 else None
            result["title"] = _clean_filename_segment(parts[-1])
            result["has_track_number"] = True
        else:
            result["artist"] = _clean_filename_segment(parts[0])
            result["title"] = _clean_filename_segment(parts[-1])
    elif len(parts) == 2:
        first = parts[0]
        if re.match(r"^\d{1,3}$", first):
            result["title"] = _clean_filename_segment(parts[1])
            result["has_track_number"] = True
        else:
            result["artist"] = _clean_filename_segment(parts[0])
            result["title"] = _clean_filename_segment(parts[1])

    if not result["artist"] and not result["title"]:
        fallback = re.match(r"^(\d{1,3})\s+(.+)", name)
        if fallback:
            result["title"] = _clean_filename_segment(fallback.group(2))
            result["has_track_number"] = True

    if not result["title"]:
        _tail = _TRACK_NUMBER_PREFIX_RE.sub("", name).strip()
        if _tail and _tail != name.strip():
            result["title"] = _clean_filename_segment(_tail)
            result["has_track_number"] = True
        else:
            result["title"] = _clean_filename_segment(name) or None

    if not result["album"]:
        try:
            _parent = filename.replace("\\", "/").rsplit("/", 1)[0] if "/" in filename.replace("\\", "/") else ""
            _folder = _parent.rsplit("/", 1)[-1].strip() if _parent else ""
            if _folder and not re.match(r"^\d{1,3}$", _folder):
                _lower_folder = _folder.lower()
                if _lower_folder not in ("downloads", "music", "inbox", "completed", "torrents", "original"):
                    result["album"] = _clean_filename_segment(_folder)
        except Exception:
            pass

    return result


_SLSKD_PROBLEMATIC_PUNCT_RE = re.compile(r"[\u201C\u201D\u201E\u201F\u2033\u2036]")
_APOSTROPHE_MAP = {ord(ch): "'" for ch in "\u2018\u2019\u201A\u201B\u2039\u203A"}
_SLSKD_ALL_PUNCT_RE = re.compile(r"[^\w\s'-]")
_SLSKD_FILENAME_EXT_RE = re.compile(r"\.(flac|mp3|m4a|wav|aac|ogg|opus)$", re.IGNORECASE)
_SLSKD_HASH_SUFFIX_RE = re.compile(r"[\s_-]?\d{10,}\s*$")
_SLSKD_TRACKNUM_RE = re.compile(r"\s+-\s+\d{1,3}\s+-\s+")

_DEFAULT_BACKOFF_TIER_HOURS = (5 / 60, 15 / 60, 1, 6, 24)

#: Score cost of a year disagreement.
#:
#: Measured, not guessed. An exact artist+title+album match with a 1991-vs-2019
#: year difference scores 50.0; against ``min_score`` = 45.0 that left only 5
#: points of headroom, so an 8-point penalty silently turned the "penalty" back
#: into the rejection it was meant to replace. 4.0 keeps such a file selectable
#: (46.0) while still guaranteeing a correctly-dated copy wins the tie.
YEAR_MISMATCH_PENALTY = 4.0

#: Maximum unique candidates evaluated for one queue item across all query
#: variants (deduplicated by peer + full path).
#:
#: Reported: difficult searches stopped at exactly 50 candidates because the
#: first query's cap was treated as the whole pool. Per-query remains 50; this
#: is the OVERALL evaluation ceiling, and the loop stops early when a qualifying
#: match is found.
_MAX_UNIQUE_CANDIDATES = 200


def _candidate_key(result: dict[str, Any]) -> tuple[str, str]:
    return (
        str(result.get("username") or "").casefold(),
        str(result.get("filename") or "").casefold(),
    )


#: How many searches IN A ROW may return zero results before the service is
#: treated as down rather than the music as absent.
#:
#: Reported: 34 searches returned 0 results between 05:00 and 06:59, for tracks
#: that are trivial to find (Bullet for My Valentine, Rise Against, Le Tigre),
#: and all of them were then logged as "persistent miss, retrying Thursday 27
#: Nov". Soulseek had been disconnected for 8 hours the day before and slskd was
#: still recovering. A per-ITEM miss cannot see that; a streak can.
_EMPTY_STREAK_LIMIT = int(os.environ.get("SLSKD_EMPTY_STREAK_LIMIT", "10"))

#: Consecutive zero-result searches, PROCESS-WIDE, reset on any result. Kept on
#: the module because the streak must span items: five separate no-result tracks
#: are far more likely to be an outage than five unlucky searches.
_empty_search_streak = 0
_empty_streak_tripped_at: float | None = None
#: Automatic-search pause for a zero-result streak. Deliberately separate from
#: the connection breaker so the dashboard does not claim slskd is unreachable.
_empty_search_pause_until = 0.0
_empty_search_pause_level = 0
#: Throttle repeated outage/park log lines: one line per item turned a single
#: outage into hundreds of identical lines in unified_scan.log.
_park_log_until = 0.0
_disconnected_log_until = 0.0


#: Backoff tiers for the shared search breaker (seconds).
#:
#: Reported: 2,277 "Waiting for search service" events while slskd was down —
#: every queue item independently discovered the outage. A global pause with
#: growing waits turns that storm into one probe per tier.
_SEARCH_BACKOFF_SECONDS = (30, 120, 300, 600, 900)

#: Consecutive INFRASTRUCTURE failures (disconnected / no route) that trip it.
_INFRA_FAILURE_LIMIT = 3

#: Shared breaker state (process-wide, like the empty-result streak).
_search_unavailable_until = 0.0
_search_backoff_level = 0
_infra_failure_streak = 0


def _note_search_success() -> None:
    """A search produced results — close the breaker and reset the ladder."""
    global _search_unavailable_until, _search_backoff_level, _infra_failure_streak
    _search_unavailable_until = 0.0
    _search_backoff_level = 0
    _infra_failure_streak = 0
    # Publish the recovery so the dashboard's outage banner clears from the
    # WORKER's verdict, not from a browser-side guess.
    try:
        from services.downloads.search_service_state import mark_search_available

        mark_search_available()
    except Exception:
        pass


def _trip_search_breaker(reason: str) -> None:
    """Pause ALL searches for the next backoff tier.

    One probe is implicitly allowed: once ``_search_unavailable_until`` passes,
    ``_search_service_looks_down`` returns False and the next search runs. A
    success resets the ladder; a failure advances it.
    """
    global _search_unavailable_until, _search_backoff_level
    now = time.time()
    if now < _search_unavailable_until:
        return  # already open; do not escalate on every item
    tier = _SEARCH_BACKOFF_SECONDS[min(_search_backoff_level, len(_SEARCH_BACKOFF_SECONDS) - 1)]
    _search_unavailable_until = now + tier
    _search_backoff_level = min(_search_backoff_level + 1, len(_SEARCH_BACKOFF_SECONDS) - 1)
    # ⚠️ PERSIST IT. This setter runs in whichever process drives the queue
    # (usually the standalone worker), while the dashboard is served by the web
    # process. Without this file the banner could never see the outage.
    try:
        from services.downloads.search_service_state import mark_search_unavailable

        mark_search_unavailable(
            reason, pause_seconds=tier, tier=_search_backoff_level,
        )
    except Exception:
        pass
    logger.warning(
        "Search service marked unavailable — pausing all searches",
        reason=reason,
        pause_seconds=tier,
        tier=_search_backoff_level,
    )
    try:
        from helpers.logging_config import log_activity

        log_activity(
            "infrastructure",
            f"Search service unavailable ({reason}) — all queue searches paused "
            f"for {tier}s, then one health probe.",
            pause_seconds=tier,
        )
    except Exception:
        pass


def _note_infra_failure(reason: str) -> None:
    """Count one infrastructure failure; trip after the shared limit."""
    global _infra_failure_streak
    if time.time() < _search_unavailable_until:
        return
    _infra_failure_streak += 1
    if _infra_failure_streak >= _INFRA_FAILURE_LIMIT:
        _trip_search_breaker(reason)


def _search_service_retry_seconds() -> int:
    """Seconds until the breaker's next probe (0 when closed)."""
    return max(0, int(round(_search_unavailable_until - time.time())))


def _bump_empty_streak(had_results: bool) -> int:
    """Update the process-wide empty-search streak; returns the new value.

    ⚠️ THE STREAK DOES NOT TRIP THE OUTAGE BREAKER.

    It used to, and that is what produced a false "Soulseek search service is
    unreachable" banner while slskd was demonstrably healthy: searches were
    returning 250 responses and downloads were completing at 112 KB/s, but a
    run of zero-result tracks had opened the SAME persisted breaker an actual
    disconnection uses.

    Empty results are evidence about the TRACKS (hard to find, mistagged,
    wrong version), not about the connection. The streak therefore only
    influences how the item is rescheduled — see the caller — and never writes
    the service-outage state the dashboard renders.
    """
    global _empty_search_streak, _empty_streak_tripped_at, _empty_search_pause_until
    global _empty_search_pause_level

    if had_results:
        _empty_search_streak = 0
        _empty_streak_tripped_at = None
        _empty_search_pause_until = 0.0
        _empty_search_pause_level = 0
        _note_search_success()
        return 0

    _empty_search_streak += 1
    if _empty_search_streak >= _EMPTY_STREAK_LIMIT:
        now = time.time()
        first_trip = _empty_streak_tripped_at is None
        if first_trip or now >= _empty_search_pause_until:
            level = min(_empty_search_pause_level, len(_SEARCH_BACKOFF_SECONDS) - 1)
            pause_seconds = _SEARCH_BACKOFF_SECONDS[level]
            _empty_search_pause_level = min(level + 1, len(_SEARCH_BACKOFF_SECONDS) - 1)
            _empty_search_pause_until = now + pause_seconds
            if first_trip:
                _empty_streak_tripped_at = now
            try:
                from services.downloads.search_service_state import (
                    mark_search_health_warning,
                )

                mark_search_health_warning(
                    f"slskd returned {_EMPTY_STREAK_LIMIT} consecutive zero-result "
                    "searches — automatic searching paused for a health probe",
                    pause_seconds=pause_seconds,
                )
            except Exception:
                pass
            logger.warning(
                "Consecutive empty searches — pausing automatic searching for a "
                "slskd health probe",
                empty_streak=_empty_search_streak,
                limit=_EMPTY_STREAK_LIMIT,
                pause_seconds=pause_seconds,
                tier=level + 1,
            )
    return _empty_search_streak


def _search_service_looks_down() -> bool:
    """True only while the CONNECTION breaker is open.

    The empty-search streak deliberately does NOT count here: it means the
    tracks are hard to find, not that slskd is unreachable. Treating the two as
    one is what made the dashboard claim an outage during a healthy session.
    """
    return time.time() < _search_unavailable_until


def reset_empty_search_streak() -> None:
    """Clear the breaker — exposed so a restart or config change can re-probe."""
    global _empty_search_streak, _empty_streak_tripped_at, _empty_search_pause_until
    global _empty_search_pause_level, _park_log_until, _disconnected_log_until
    global _search_unavailable_until, _search_backoff_level, _infra_failure_streak

    _empty_search_streak = 0
    _empty_streak_tripped_at = None
    _empty_search_pause_until = 0.0
    _empty_search_pause_level = 0
    _park_log_until = 0.0
    _disconnected_log_until = 0.0
    _search_unavailable_until = 0.0
    _search_backoff_level = 0
    _infra_failure_streak = 0
    try:
        from services.downloads.search_service_state import mark_search_available

        mark_search_available()
    except Exception:
        pass


def _search_backoff_hours() -> tuple[int, ...]:
    try:
        from helpers.config_helpers import get_config
        raw = (get_config() or {}).get("queue", {}).get("search_backoff_hours") or []
        tiers = tuple(
            max(1 / 60, float(h)) for h in raw
            if isinstance(h, (int, float))
            or (isinstance(h, str) and str(h).strip().replace(".", "", 1).isdigit())
        )
        return tiers or _DEFAULT_BACKOFF_TIER_HOURS
    except Exception:
        return _DEFAULT_BACKOFF_TIER_HOURS


def _backoff_hours_for(retry_count: int) -> float:
    tiers = _search_backoff_hours()
    idx = max(0, min(int(retry_count or 0), len(tiers) - 1))
    return float(tiers[idx])


def _pre_release_retry_weekday() -> int:
    try:
        from helpers.config_helpers import get_config
        value = int((get_config() or {}).get("queue", {}).get("pre_release_retry_weekday", 4) or 4)
        return max(0, min(6, value))
    except Exception:
        return 4


def _fmt_local(dt: datetime) -> str:
    try:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return dt.strftime("%Y-%m-%d %H:%M")


def _next_weekday_slot(now_utc: datetime, weekday: int, clock: str) -> datetime:
    try:
        hour, minute = (int(part) for part in clock.split(":", 1))
        hour = max(0, min(23, hour))
        minute = max(0, min(59, minute))
    except Exception:
        hour, minute = 6, 0
    days = (weekday - now_utc.weekday()) % 7
    if days == 0 and (now_utc.hour, now_utc.minute) >= (hour, minute):
        days = 7
    return (now_utc + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)


def _next_pre_release_six_am(now_utc: datetime) -> datetime:
    weekday = _pre_release_retry_weekday()
    return _next_weekday_slot(now_utc, weekday, "06:00")


def _miss_retry_weekday() -> int:
    try:
        from helpers.config_helpers import get_config
        value = int((get_config() or {}).get("queue", {}).get("miss_retry_weekday", 3) or 3)
        return max(0, min(6, value))
    except Exception:
        return 3


def _miss_retry_time() -> str:
    try:
        from helpers.config_helpers import get_config
        raw = str((get_config() or {}).get("queue", {}).get("miss_retry_time", "18:00") or "18:00").strip()
        if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", raw):
            return raw
        return "18:00"
    except Exception:
        return "18:00"


def _next_miss_retry_slot(now_utc: datetime) -> datetime:
    return _next_weekday_slot(now_utc, _miss_retry_weekday(), _miss_retry_time())


def _resolve_item_release_date(item: dict) -> str | None:
    stored = str(item.get("release_date") or "").strip()
    if stored:
        return stored[:10]
    try:
        artist = (item.get("artist") or "").strip()
        album = (item.get("album") or item.get("title") or "").strip()
        if not artist or not album:
            return None
            
        with db_session() as session:
            row = session.execute(
                text("""
                    SELECT release_date FROM upcoming_releases
                    WHERE LOWER(artist_name) = LOWER(:a)
                      AND LOWER(album_name) = LOWER(:b)
                      AND release_date IS NOT NULL
                    ORDER BY release_date LIMIT 1
                """),
                {"a": artist, "b": album},
            ).fetchone()
            if row:
                return str(row._mapping.get("release_date"))[:10]
    except Exception:
        pass
    return None


def _schedule_search_retry(queue_id: int, item: dict, reason: str) -> None:
    from db.repositories.queue import schedule_queue_retry

    artist = (item.get("artist") or "").strip()
    title = (item.get("title") or "").strip()
    release_date = _resolve_item_release_date(item)
    future = False
    if release_date:
        try:
            future = datetime.strptime(release_date, "%Y-%m-%d").date() > datetime.now().date()
        except ValueError:
            future = False

    now_utc = datetime.now(timezone.utc)
    retry_count = int(item.get("retry_count") or 0)
    
    if future:
        next_run = _next_pre_release_six_am(now_utc)
        status = "pending_release"
        _weekday_names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
        _day_name = _weekday_names[_pre_release_retry_weekday()]
        note = f"{reason} — pre-release, scanning {_day_name} {_fmt_local(next_run)} local"
    else:
        tiers = _search_backoff_hours()
        if retry_count >= len(tiers):
            next_run = _next_miss_retry_slot(now_utc)
            status = "backed_off"
            _weekday_names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
            _day_name = _weekday_names[_miss_retry_weekday()]
            note = f"{reason} — persistent miss, retrying {_day_name} {_fmt_local(next_run)} local"
        else:
            hours = _backoff_hours_for(retry_count)
            next_run = now_utc + timedelta(hours=hours)
            status = "backed_off"
            if hours < 1:
                note = f"{reason} — backing off {int(round(hours * 60))}m until {_fmt_local(next_run)} local (attempt {retry_count + 1})"
            else:
                note = f"{reason} — backing off {hours:g}h until {_fmt_local(next_run)} local (attempt {retry_count + 1})"

    schedule_queue_retry(queue_id, status, next_run.isoformat(), note)
    log_unified(f"[QUEUE] {artist} - {title} → {note}")
    _log_queue_event(status, f"{artist} - {title} → {note}", queue_id)
    try:
        from helpers.logging_config import log_activity

        log_activity(
            "retry",
            f"Retry scheduled: {note}",
            queue_id=queue_id,
            attempt_id=f"{queue_id}-a{retry_count + 1}",
            reason=reason,
            next_retry_at=next_run.isoformat(),
        )
    except Exception:
        pass


#: How long a row waits when slskd is disconnected. Without a wait the row
#: was immediately claimable again, so every cycle claimed and skipped the
#: whole batch while slskd was down.
_DISCONNECTED_RETRY_MINUTES = 5


def _park_behind_search_breaker(
    queue_id: int,
    artist: str,
    title: str,
    *,
    reason: str,
    retry_seconds: int | None = None,
) -> None:
    """Park one queue item without touching the SERVICE-OUTAGE state.

    Used when the queue should wait but the connection is fine — a run of
    zero-result searches, for instance. ``search_disconnected`` is the
    connection-outage variant: it counts an infrastructure failure and can open
    the breaker that the dashboard renders as "search service unreachable".
    Conflating the two produced that banner during a healthy session.
    """
    wait_seconds = int(
        retry_seconds
        if retry_seconds is not None
        else (_DISCONNECTED_RETRY_MINUTES * 60)
    )
    wait_seconds = max(30, wait_seconds)
    try:
        update_queue_item(
            queue_id,
            status="queued",
            failure_reason=f"{reason} — search not attempted",
            next_retry_at=(
                datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
            ).isoformat(),
        )
    except Exception:
        pass
    global _park_log_until
    now = time.time()
    if now >= _park_log_until:
        _park_log_until = now + max(60, min(wait_seconds, 300))
        log_unified(
            f"[QUEUE] {artist} - {title} → {reason}, retrying in {wait_seconds}s"
        )
    else:
        logger.debug(
            "Queue item parked behind health pause (log suppressed)",
            queue_id=queue_id,
            retry_seconds=wait_seconds,
        )
    _log_queue_event(
        "queued",
        f"{artist} - {title} → {reason}, retrying in {wait_seconds}s",
        queue_id,
    )


def search_disconnected(
    item: dict,
    queue_id: int,
    artist: str,
    title: str,
    *,
    retry_seconds: int | None = None,
) -> None:
    """Park one queue item behind the shared search breaker.

    ⚠️ The wait is the BREAKER'S remaining window, not a fixed 5 minutes: every
    item learned the outage independently before, so a disconnected slskd
    produced thousands of identical waits and log lines. One breaker window is
    shared, and the items just wait it out.
    """
    _note_infra_failure("search service disconnected")
    wait_seconds = int(
        retry_seconds
        if retry_seconds is not None
        else (_search_service_retry_seconds() or _DISCONNECTED_RETRY_MINUTES * 60)
    )
    wait_seconds = max(30, wait_seconds)
    try:
        update_queue_item(
            queue_id,
            status="queued",
            failure_reason="search service unavailable — search not attempted",
            next_retry_at=(
                datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
            ).isoformat(),
        )
    except Exception:
        pass
    global _disconnected_log_until
    now = time.time()
    if now >= _disconnected_log_until:
        _disconnected_log_until = now + max(60, min(wait_seconds, 300))
        log_unified(
            f"[QUEUE] {artist} - {title} → search service unavailable, "
            f"retrying in {wait_seconds}s"
        )
    else:
        logger.debug(
            "Queue item parked behind search outage (log suppressed)",
            queue_id=queue_id,
            retry_seconds=wait_seconds,
        )
    _log_queue_event(
        "queued",
        f"{artist} - {title} → search service unavailable, retrying in {wait_seconds}s",
        queue_id,
    )
    try:
        from helpers.logging_config import log_activity

        log_activity(
            "infrastructure",
            "Waiting for search service — search not attempted.",
            queue_id=queue_id,
            artist=artist,
            title=title,
            retry_in_seconds=wait_seconds,
        )
    except Exception:
        pass


def _sanitize_slskd_query(query: str) -> str:
    if not query:
        return query
    cleaned = query.translate(_APOSTROPHE_MAP)
    cleaned = _SLSKD_PROBLEMATIC_PUNCT_RE.sub("", cleaned)
    cleaned = _SLSKD_FILENAME_EXT_RE.sub("", cleaned)
    cleaned = _SLSKD_HASH_SUFFIX_RE.sub("", cleaned)
    cleaned = _SLSKD_TRACKNUM_RE.sub(" - ", cleaned)
    cleaned = cleaned.replace("\\u0026", " ").replace("&amp;", " ").replace("&", " ")
    return " ".join(cleaned.split())


def _strip_all_query_punctuation_for_slskd(query: str) -> str:
    if not query:
        return query
    cleaned = query.translate(_APOSTROPHE_MAP)
    cleaned = _SLSKD_ALL_PUNCT_RE.sub("", cleaned)
    return " ".join(cleaned.split())


def build_search_query(item: dict) -> str:
    from helpers.config_helpers import _FEAT_SUFFIX_RE, _GENERIC_COMPILATION_ARTISTS

    artist = (item.get("artist") or "").strip()
    title = (item.get("title") or "").strip()
    stored = (item.get("search_query") or "").strip()

    # ── A combined credit searches as its PRIMARY artist ──────────────────
    # "BTOB, iKON, SF9, THE BOYZ, Stray Kids & ATEEZ" is not a band name; the
    # file is filed under BTOB. Sending the joined string matched nothing and
    # the correct result was then rejected for `no_artist_evidence`.
    try:
        from helpers.normalization_service import primary_artist_credit

        artist = primary_artist_credit(artist) or artist
    except Exception:
        pass

    # ── Edition text must not be part of the QUERY ───────────────────────
    # "(20th Anniversary Brexit Edition)", "(acoustic Alt. version)",
    # "-Japanese ver.-" were all sent verbatim, and a peer names a file after
    # the bare title. The annotated form survives in the fallback list (see
    # ``_build_fallback_search_queries``), so it still disambiguates.
    #
    # ⚠️ ``strip_album_edition_marker`` ONLY — not
    # ``normalize_title_for_compare``, which lowercases. A search query is sent
    # to Soulseek as typed; lowercasing it is a separate behaviour change.
    bare_title = title
    try:
        from helpers.normalization_service import strip_album_edition_marker

        bare_title = (strip_album_edition_marker(title) or title).strip() or title
    except Exception:
        bare_title = title

    if artist.lower() in _GENERIC_COMPILATION_ARTISTS:
        query = bare_title or stored
    else:
        clean_artist = _FEAT_SUFFIX_RE.sub("", artist).strip()

        # ── A RELEASE QUEUED AS A TRACK ──────────────────────────────────
        # Reported: "Turmion Kätilöt – Resodance" and "Ice Nine Kills – A Very
        # Vicious Christmas" have title == album, so every result was rejected
        # as `title_mismatch` even though the correct EP was found. Searching
        # `Artist - Album` is the honest reading of such a row: it is a release,
        # not a track, and it is at least findable.
        album = (item.get("album") or "").strip()
        _title_is_the_album = bool(
            album
            and _sanitize_slskd_query(album).casefold()
            == _sanitize_slskd_query(bare_title).casefold()
            and not str(item.get("duration") or "").strip()
        )

        if stored:
            query = stored
        elif _title_is_the_album and clean_artist:
            logger.warning(
                "Queue item's title is its album name — searching the release",
                queue_id=item.get("id"),
                artist=artist,
                title=title,
            )
            query = f"{clean_artist} - {bare_title}"
        elif clean_artist:
            query = f"{clean_artist} - {bare_title}"
        else:
            query = bare_title

    return _sanitize_slskd_query(query)


def _search_query_wait(
    *,
    idx: int,
    consecutive_empty: int,
    long_first_wait: bool,
    primary_wait: int,
    fallback_wait: int,
    shrink_after: int,
    shrunken_wait: int,
) -> int:
    wait = primary_wait if (idx == 0 and long_first_wait) else fallback_wait
    if shrink_after > 0 and consecutive_empty >= shrink_after and shrunken_wait > 0:
        wait = min(wait, shrunken_wait)
    return max(1, int(wait))


def _build_fallback_search_queries(item: dict, primary_query: str) -> list[str]:
    from helpers.config_helpers import _FEAT_SUFFIX_RE
    from helpers.normalization_service import is_track_artist_placeholder, strip_brackets

    artist = (item.get("artist") or "").strip()
    album_artist = (item.get("album_artist") or "").strip()
    title = (item.get("title") or "").strip()

    if is_track_artist_placeholder(album_artist):
        album_artist = ""

    if not title:
        return []

    fallbacks: list[str] = []
    seen: set[str] = {primary_query}

    def _add(query: str) -> None:
        query = _sanitize_slskd_query(query)
        if query and query not in seen:
            seen.add(query)
            fallbacks.append(query)

    core_title = strip_brackets(title).strip()

    # Alternate names and MusicBrainz aliases: search the release under the
    # name peers actually tag it with. Only names that resolve to the same
    # artist group are included; unknown/ordinary artists add nothing.
    alias_names: list[str] = []
    if artist or album_artist:
        try:
            from services.metadata.artist_alias_service import get_artist_match_names

            for _base in (artist, album_artist):
                if not _base:
                    continue
                for _alias in get_artist_match_names(
                    _base,
                    include_musicbrainz=True,
                    allow_network=True,
                    require_known_mbid=True,
                ) or []:
                    _alias_text = str(_alias or "").strip()
                    if (
                        _alias_text
                        and _alias_text.casefold() != artist.casefold()
                        and _alias_text.casefold() != album_artist.casefold()
                        and _alias_text.casefold() not in {
                            a.casefold() for a in alias_names
                        }
                    ):
                        alias_names.append(_alias_text)
        except Exception:
            alias_names = []
    _alias_title = core_title or title
    for _alias_name in alias_names[:2]:
        _add(f"{_alias_name} - {_alias_title}")

    if core_title and core_title.lower() != title.lower():
        if artist:
            _add(f"{artist} - {core_title}")
        if album_artist and album_artist.lower() != artist.lower():
            _add(f"{album_artist} - {core_title}")
        _add(core_title)

    if album_artist and album_artist.lower() != artist.lower():
        _add(f"{album_artist} - {title}")

    feat_stripped = _FEAT_SUFFIX_RE.sub("", artist).strip()
    if feat_stripped and feat_stripped.lower() != artist.lower():
        _add(f"{feat_stripped} - {title}")

    _ARTICLE_WORDS = {"the", "a", "an"}
    effective_artist = feat_stripped or artist
    first_word = ""
    for word in effective_artist.split():
        if word.lower() not in _ARTICLE_WORDS:
            first_word = word
            break
            
    if not first_word and effective_artist.split():
        first_word = effective_artist.split()[0]
        
    if first_word and first_word.lower() != effective_artist.lower():
        _add(f"{first_word} - {title}")

    def _drop_words(words: list[str], keep_at_least: int = 1) -> list[str]:
        phrases: list[str] = []
        seen_phrases: set[str] = set()
        n = len(words)
        if n <= keep_at_least:
            return phrases
            
        for drop_count in range(1, n - keep_at_least + 1):
            from itertools import combinations
            for combo in combinations(range(n), drop_count):
                kept = [w for i, w in enumerate(words) if i not in combo]
                phrase = " ".join(kept).strip()
                key = phrase.casefold()
                if phrase and key not in seen_phrases:
                    seen_phrases.add(key)
                    phrases.append(phrase)
        return phrases

    artist_words = [w for w in effective_artist.split() if w.lower() not in _ARTICLE_WORDS]
    title_words = [w for w in title.split()]

    # ⚠️ PACING. The report measured a 57s average per search with several
    # hitting the 50-result limit. Each fallback is a FULL search with its own
    # wait ceiling, so a fixed 8-strong tail is what made a single unlocatable
    # track cost minutes. Configurable, default 4.
    try:
        from helpers.config_helpers import get_queue_search_tuning

        _raw_cap = get_queue_search_tuning().get("max_fallback_queries")
        # ``or 4`` would turn an explicit 0 (disabled) back into 4.
        _MAX_FALLBACKS = 4 if _raw_cap is None else max(0, int(_raw_cap))
    except Exception:
        _MAX_FALLBACKS = 4

    if _MAX_FALLBACKS == 0:
        return []

    if len(artist_words) > 1:
        for a_phrase in _drop_words(artist_words)[:4]:
            _add(f"{a_phrase} - {title}")

    if len(title_words) > 1:
        for t_phrase in _drop_words(title_words)[:4]:
            _add(f"{effective_artist} - {t_phrase}")

    _add(title)

    # The FULL annotated title, LAST. ``build_search_query`` searches the bare
    # title because a peer names a file after it; the edition text is only
    # useful to DISAMBIGUATE between results, so it belongs at the end of the
    # fallback list rather than at the front of the query.
    if artist:
        _add(f"{artist} - {title}")

    stripped_all = _strip_all_query_punctuation_for_slskd(primary_query)
    if stripped_all:
        _add(stripped_all)

    return fallbacks[:_MAX_FALLBACKS]


def _year_mismatch_penalty(filename: str, expected_year: Any) -> float:
    """Points to subtract when a candidate's year disagrees with the request.

    ⚠️ THIS USED TO BE A HARD REJECT (670 of them). The reported cases —
    Völund Smed "Österled" / "Öga För Öga" / "Fast Besluten", Æther Realm,
    Truth Corroded — all had the artist AND title matching strongly; the peer
    simply held a different release of the same album (a 2017 edition against the
    2003 original), so the year was the ONLY disagreement and the file was
    discarded.

    A year is weak evidence compared to a name. It is now a PENALTY: large enough
    that a correctly-dated candidate always wins the tie, small enough that a
    strong artist+title match still clears ``min_score`` (45.0) on its own.
    """
    if not expected_year:
        return 0.0
    year_str = re.search(r"\d{4}", str(expected_year))
    if not year_str:
        return 0.0
    queue_year = int(year_str.group(0))
    path_year_match = re.search(r"[\(\[]((?:19|20)\d{2})[\)\]]", str(filename or ""))
    if not path_year_match:
        return 0.0
    path_year = int(path_year_match.group(1))
    if abs(queue_year - path_year) <= 1:
        return 0.0
    return YEAR_MISMATCH_PENALTY


def _note_reject(rejects: dict[str, int] | None, reason: str) -> None:
    if rejects is not None:
        rejects[reason] = rejects.get(reason, 0) + 1


def _queue_item_is_compilation(
    *,
    expected_artist: str,
    expected_album_artist: str | None,
) -> bool:
    try:
        from helpers.config_helpers import _GENERIC_COMPILATION_ARTISTS
        from helpers.normalization_service import normalize_artist
    except Exception:
        return False

    for value in (expected_album_artist, expected_artist):
        name = normalize_artist(value or "")
        if not name:
            continue
        if name in _GENERIC_COMPILATION_ARTISTS:
            return True
    return False


def _score_result(
    result: dict[str, Any],
    expected_artist: str,
    expected_title: str,
    expected_album: str | None = None,
    expected_duration: int | None = None,
    expected_year: Any = None,
    rejects: dict[str, int] | None = None,
    *,
    expected_album_artist: str | None = None,
) -> float:
    score = 0.0
    filename = str(result.get("filename", ""))
    parts = _parse_filename_parts(filename)

    # A year disagreement is a PENALTY, not a rejection — see
    # ``_year_mismatch_penalty``. Applied to the final score below.
    _year_penalty = _year_mismatch_penalty(filename, expected_year)
    if _year_penalty:
        logger.debug(
            "Year differs — penalising, not rejecting",
            filename=filename[:180], expected_year=expected_year,
            penalty=_year_penalty,
        )
        _note_reject(rejects, "year_penalty")

    exp_artist = _sanitize_slskd_query(expected_artist or "")
    exp_title = _sanitize_slskd_query(expected_title or "")
    exp_segments = [p.strip() for p in re.split(r"\s*[-–]\s*", exp_title) if p.strip()] if exp_title else []
    
    if len(exp_segments) >= 2:
        exp_title = exp_segments[-1]
        if not exp_artist or exp_artist.lower() in ("unknown", "unidentified", "unidentified artist"):
            exp_artist = exp_segments[0]
            
    expected_artist = exp_artist or expected_artist
    expected_title = exp_title or expected_title
    if expected_album:
        expected_album = _sanitize_slskd_query(expected_album) or expected_album

    from helpers.config_helpers import _FEAT_SUFFIX_RE
    credit_artist = _FEAT_SUFFIX_RE.sub("", expected_artist or "").strip() or expected_artist

    # ⚠️ A COMBINED CREDIT IS SEVERAL ARTISTS, AND A FILE NAMES ONE OF THEM.
    #
    # The reported case: "BTOB, iKON, SF9, THE BOYZ, Stray Kids & ATEEZ" was
    # searched and scored as that ONE string, so the correct BTOB file was
    # rejected for ``no_artist_evidence`` — no candidate's artist ever equals the
    # whole joined credit. Score against the strongest single credit.
    credit_names = _expanded_artist_names(credit_artist) or [credit_artist]

    art_score = max(
        (_similarity(str(parts.get("artist") or ""), name) for name in credit_names),
        default=0.0,
    )
    if art_score > 0.7:
        score += 30 * min(1.0, art_score)
    elif any(
        _normalise(name) and _normalise(name) in _normalise(filename)
        for name in credit_names
    ):
        score += 20

    parsed_artist = str(parts.get("artist") or "")
    parsed_title = str(parts.get("title") or "")
    parsed_album_raw = str(parts.get("album") or "")

    try:
        from helpers.normalization_service import (
            edition_annotations_compatible,
            extract_version_info,
        )

        if parsed_title and expected_title and not edition_annotations_compatible(parsed_title, expected_title):
            logger.debug(
                "Rejected candidate — edition annotation mismatch",
                filename=filename[:180],
                expected_title=expected_title,
                parsed_title=parsed_title,
            )
            _note_reject(rejects, "edition_mismatch")
            return 0.0

        _HARD_VARIANT_TOKENS = frozenset({
            "live", "remix", "instrumental", "acoustic", "demo", "karaoke", "unplugged",
        })

        # ⭐ THE REQUESTED VARIANT IS MANDATORY EVIDENCE.
        #
        # Reported: "Adele – Someone Like You (Funk3d radio edit)" downloaded the
        # plain album track. ``radio`` and ``edit`` are variant tokens, but the
        # old missing-variant check only consulted ``_HARD_VARIANT_TOKENS``
        # (live/remix/instrumental/acoustic/demo/karaoke/unplugged), so a
        # request for an edit accepted a candidate with NO evidence of one. A
        # plain title match must never compensate for a missing version.
        _MANDATORY_VARIANT_TOKENS = _HARD_VARIANT_TOKENS | frozenset({
            "mix", "radio", "edit", "remaster", "remastered",
            "extended", "re-recorded", "rerecorded", "version",
        })
        # Extra qualifiers that are not in the configured token list.
        _EXTRA_VARIANT_RE = re.compile(
            r"\b(extended|re[-\s]?recorded)\b", re.IGNORECASE
        )
        _COVER_ARTIST_RE = re.compile(
            r"[\(\[]\s*([^\)\]]+?)\s+cover\s*[\)\]]", re.IGNORECASE
        )

        def _extra_variants(text: str) -> set[str]:
            return {
                "re-recorded" if m.group(1).lower().startswith("re") else "extended"
                for m in _EXTRA_VARIANT_RE.finditer(str(text or ""))
            }

        def _cover_artist(text: str) -> str:
            match = _COVER_ARTIST_RE.search(str(text or ""))
            return str(match.group(1) or "").strip() if match else ""

        def _evidence_text() -> str:
            """Everything a candidate offers for variant/credit evidence."""
            chunks = [
                filename,
                str(parts.get("artist") or ""),
                str(parts.get("album") or ""),
                str(parts.get("title") or ""),
                str(result.get("title") or ""),
                str(result.get("artist") or ""),
                str(result.get("album") or ""),
            ]
            metadata = result.get("metadata")
            if isinstance(metadata, dict):
                chunks.extend(
                    str(value) for value in metadata.values()
                    if isinstance(value, (str, int, float))
                )
            elif isinstance(metadata, str):
                chunks.append(metadata)
            return "  ".join(chunk for chunk in chunks if chunk).lower()

        _evidence = _evidence_text()

        _, _exp_title_v = extract_version_info(expected_title or "")
        _, _exp_album_v = extract_version_info(expected_album or "")
        _requested_title_variants = set(_exp_title_v)
        # A neutral form ("Album Version", "Single Version") names the ordinary
        # recording, so it must not require a marker of its own.
        try:
            from helpers.normalization_service import is_neutral_studio_annotation

            if is_neutral_studio_annotation(expected_title or ""):
                _requested_title_variants.discard("version")
        except Exception:
            pass
        _exp_variants = (_exp_title_v | _exp_album_v) & _HARD_VARIANT_TOKENS

        _, _cand_title_v = extract_version_info(parsed_title)
        _, _cand_album_v = extract_version_info(parsed_album_raw)
        # Only inherit album-level hard variants that describe performance form
        # (e.g. "Live At 25", "MTV Unplugged") so a remix/acoustic track on a
        # studio album isn't misclassified, while tracks inside a Live album folder
        # are rejected when a studio version was requested.
        _ALBUM_FORM_VARIANTS = frozenset({"live", "unplugged", "karaoke", "instrumental"})
        _cand_variants = (_cand_title_v & _HARD_VARIANT_TOKENS) | (_cand_album_v & _ALBUM_FORM_VARIANTS)

        _unrequested_variants = _cand_variants - _exp_variants
        if _unrequested_variants:
            logger.debug(
                "Rejected candidate — unrequested variant",
                filename=filename[:180],
                expected_title=expected_title,
                parsed_title=parsed_title,
                unrequested_variants=sorted(_unrequested_variants),
            )
            _note_reject(rejects, "variant_mismatch")
            return 0.0

        # ⭐ The requested version must be EVIDENCED, not merely not contradicted.
        # The evidence may come from the filename, its parsed artist/album/title,
        # or embedded metadata — the same sources the rest of the score uses.
        _, _cand_evidence_v = extract_version_info(_evidence)
        _cand_evidence_v = (
            _cand_evidence_v & _MANDATORY_VARIANT_TOKENS
        ) | _extra_variants(_evidence)
        _required_variants = (
            _requested_title_variants & _MANDATORY_VARIANT_TOKENS
        ) | _extra_variants(expected_title or "")
        _missing_variants = _required_variants - _cand_evidence_v
        if _missing_variants:
            logger.debug(
                "Rejected candidate — requested version missing",
                filename=filename[:180],
                expected_title=expected_title,
                parsed_title=parsed_title,
                missing_variants=sorted(_missing_variants),
            )
            _note_reject(rejects, "requested_variant_missing")
            return 0.0

        # A requested COVER names a different recording and often a different
        # performer ("Luka Bloom Cover"). Require the cover marker or that
        # performer's name in the candidate evidence — a plain album track is
        # not the requested recording even when its song title is identical.
        try:
            from helpers.normalization_service import has_cover_marker as _has_cover

            if _has_cover(expected_title or ""):
                _wanted_cover_artist = _cover_artist(expected_title or "")
                _cover_ok = False
                if _wanted_cover_artist:
                    try:
                        from helpers.normalization_service import (
                            artist_name_key as _akey,
                            normalize_artist as _nartist,
                        )

                        _want_key = _akey(_nartist(_wanted_cover_artist))
                        _scope_key = re.sub(r"\s+", "", _evidence)
                        _cover_ok = bool(_want_key and _want_key in _scope_key)
                    except Exception:
                        _cover_ok = _wanted_cover_artist.lower() in _evidence
                if not _cover_ok:
                    _cover_ok = _has_cover(_evidence)
                if not _cover_ok:
                    logger.debug(
                        "Rejected candidate — requested cover missing",
                        filename=filename[:180],
                        expected_title=expected_title,
                        cover_artist=_wanted_cover_artist or None,
                    )
                    _note_reject(rejects, "requested_variant_missing")
                    return 0.0
        except Exception:
            pass
    except Exception:
        pass

    _HANGUL_CJK_RE = re.compile(r"[\uAC00-\uD7AF\u1100-\u11FF\u3130-\u318F\u4E00-\u9FFF\u3040-\u30FF]")
    _artist_script_ambiguous = bool(
        _HANGUL_CJK_RE.search(expected_artist or "")
        or _HANGUL_CJK_RE.search(parsed_artist or "")
    )

    _title_core_match = False
    _title_core_score = 0.0
    try:
        from helpers.normalization_service import normalize_core_title as _nct_title
        _cand_core = _nct_title(parsed_title or "")
        _exp_core = _nct_title(expected_title or "")
        if _cand_core and _exp_core:
            _title_core_score = _similarity(_cand_core, _exp_core)
            _cand_core_tokens = set(re.findall(r"\w+", _cand_core))
            _exp_core_tokens = set(re.findall(r"\w+", _exp_core))
            # ⚠️ A SUBSTRING IS NOT THE SAME SONG. The old rule accepted
            # "Dance" as "Dance Macabre" (candidate core inside expected core)
            # and "Would I Lie to You?" vs "I Could Give You" on a 0.65 ratio,
            # bypassing the meaningful-word and album-mismatch guards. Require
            # high similarity or the exact same core tokens.
            _title_core_match = bool(
                _title_core_score >= 0.75
                or (
                    _cand_core_tokens
                    and _cand_core_tokens == _exp_core_tokens
                )
            )
    except Exception:
        pass

    artist_evidenced = True
    if expected_artist and expected_artist.lower() not in {
        "unknown", "unidentified", "unidentified artist", "various", "various artists", "-",
    }:
        gate_artist = credit_artist
        _cand_metadata = result.get("metadata")
        if isinstance(_cand_metadata, dict):
            _meta_artist_values = [
                str(_cand_metadata.get(_key) or "").strip()
                for _key in (
                    "artist", "track_artist", "album_artist",
                    "artists", "albumartists",
                )
            ]
            _meta_artist_text = " ".join(v for v in _meta_artist_values if v)
        else:
            _meta_artist_text = ""

        norm_filename = _normalise(filename)
        path_scope = norm_filename
        if parsed_title:
            path_scope = path_scope.replace(_normalise(parsed_title), " ")

        artist_scope = f"{parsed_artist} {path_scope}"
        # Trusted embedded metadata is evidence too. A peer can name the file
        # "01-01. Shout.flac" while the tags carry the performer; the artist gate
        # must see that, or a confirmed recording is rejected for
        # ``no_artist_evidence`` before the feature check can look at it.
        if _meta_artist_text:
            artist_scope = f"{artist_scope} {_meta_artist_text}"
        artist_scope_tokens = set(re.findall(r"[a-z0-9]+", _normalise(artist_scope)))

        def _name_is_evidenced(candidate_name: str) -> bool:
            norm_gate = _normalise(candidate_name)
            if not norm_gate:
                return False
            # "Pitch Shifter" vs "Pitchshifter": the key ignores spacing entirely,
            # which is the reported false "artist mismatch" (the peer's folder was
            # literally "Pitchshifter/Pitch Shifter").
            #
            # ⚠️ Only the REQUESTED artist's keys count. Testing the PARSED artist
            # against the filename is always true — it is the filename — and it
            # would accept "A Pretty Song - Heaven Knows.flac" for "The Pretty
            # Reckless", which is the exact wrong-artist grab this gate exists for.
            try:
                from helpers.normalization_service import (
                    artist_name_key as _artist_key,
                    split_artist_credit as _split_credits,
                )

                _gate_keys = [
                    _artist_key(n) for n in (_split_credits(candidate_name) or [candidate_name])
                ]
            except Exception:
                _gate_keys = []
            _gate_keys = [k for k in _gate_keys if k]
            try:
                from helpers.normalization_service import artist_name_key as _key

                _scope_key = re.sub(r"\s+", "", _normalise(artist_scope))
            except Exception:
                _scope_key = ""
            _key_evidenced = bool(
                _scope_key and any(k and k in _scope_key for k in _gate_keys)
            )
            significant_words = [
                w for w in re.findall(r"[a-z0-9]+", norm_gate)
                if len(w) >= 4
            ]
            artist_words_3plus = [
                w for w in re.findall(r"[a-z0-9]+", norm_gate)
                if len(w) >= 3
            ]
            if _artist_script_ambiguous:
                return bool(
                    art_score >= 0.4
                    or _title_core_match
                    or norm_gate in norm_filename
                    or _key_evidenced
                    or _normalise(parsed_artist) in norm_filename
                    or (
                        _HANGUL_CJK_RE.search(norm_gate or "")
                        and _normalise(candidate_name) in norm_filename
                    )
                )
            return bool(
                art_score >= 0.6
                or _key_evidenced
                or norm_gate in _normalise(artist_scope)
                or (len(significant_words) >= 2 and all(w in artist_scope_tokens for w in significant_words))
                or (len(artist_words_3plus) >= 2 and all(w in artist_scope_tokens for w in artist_words_3plus))
                or (
                    len(significant_words) == 1
                    and len(artist_words_3plus) == 1
                    and significant_words[0] in artist_scope_tokens
                )
            )

        artist_evidenced = any(_name_is_evidenced(name) for name in credit_names)
        
    if not artist_evidenced:
        logger.debug("Rejected candidate — no artist evidence", filename=filename[:180], expected_artist=expected_artist)
        _note_reject(rejects, "no_artist_evidence")
        return 0.0

    # ⭐ A REQUESTED FEATURED ARTIST IS EVIDENCE, NOT DECORATION.
    #
    # Reported: "Mortemia feat. Marita Hellem – Shout" selected
    # "01-01. Shout (Cover).flac", which shows neither Marita Hellem nor any
    # feature. The old gate only checked the PRIMARY artist (feat. was stripped
    # before the artist test), so the guest never contributed. A request that
    # names a guest requires the guest in the track artist, filename, title or
    # embedded metadata — unless metadata confirms the exact recording (which
    # the evidence scan below covers).
    _feat_match = re.search(
        r"\b(?:feat\.?|featuring|ft\.?)\s+(.+)$",
        expected_artist or "",
        re.IGNORECASE,
    )
    if _feat_match:
        try:
            from helpers.normalization_service import (
                artist_name_key as _feat_key,
                split_artist_credit as _feat_split,
            )

            _guest_names = [
                name for name in (
                    _feat_split(_feat_match.group(1)) or [_feat_match.group(1)]
                ) if str(name).strip()
            ]
        except Exception:
            _feat_key = None
            _guest_names = [str(_feat_match.group(1)).strip()]

        _feat_chunks = [
            filename,
            parsed_artist,
            parsed_title,
            parsed_album_raw,
            str(result.get("title") or ""),
            str(result.get("artist") or ""),
            str(result.get("album") or ""),
        ]
        _feat_metadata = result.get("metadata")
        if isinstance(_feat_metadata, dict):
            _feat_chunks.extend(
                str(value) for value in _feat_metadata.values()
                if isinstance(value, (str, int, float))
            )
        elif isinstance(_feat_metadata, str):
            _feat_chunks.append(_feat_metadata)
        _feat_scope = re.sub(r"\s+", "", _normalise("  ".join(_feat_chunks)))
        _guest_confirmed = False
        for _guest in _guest_names:
            _guest_key = _feat_key(_guest) if _feat_key else _normalise(_guest)
            if _guest_key and re.sub(r"\s+", "", _guest_key) in _feat_scope:
                _guest_confirmed = True
                break
        if not _guest_confirmed:
            logger.debug(
                "Rejected candidate — featured artist missing",
                filename=filename[:180],
                expected_artist=expected_artist,
                guests=_guest_names,
            )
            _note_reject(rejects, "featured_artist_missing")
            return 0.0

    if _artist_script_ambiguous and art_score <= 0.4:
        _artist_credit = 0.0
        if _normalise(parsed_artist or "") == _normalise(expected_artist or ""):
            _artist_credit = 20.0
        elif (
            _normalise(expected_artist or "") in _normalise(filename)
            or _normalise(parsed_artist or "") in _normalise(filename)
            or _title_core_match
        ):
            _artist_credit = 15.0
        score += _artist_credit

    title_score = _similarity(str(parts.get("title") or ""), expected_title)
    exp_title_words = re.findall(r"[a-z0-9]+", _normalise(expected_title))
    exp_word_count = len(exp_title_words)
    cand_title_words = re.findall(r"[a-z0-9]+", _normalise(str(parts.get("title") or "")))
    
    if title_score >= 0.95 and cand_title_words and len(cand_title_words) > 2 * max(1, exp_word_count):
        title_score = 0.6

    title_ok = title_score >= 0.35

    # A real core-title match (edition/feat/remaster annotations stripped) is
    # strong evidence even when the full strings differ in length. Apply it
    # regardless of the loose 0.35 gate so a legitimate title such as
    # "Name The Liar (feat. In Extremo)" earns its title points.
    if _title_core_match:
        title_score = max(
            title_score,
            _title_core_score if _title_core_score >= 0.75 else 0.7,
        )
        title_ok = True

    # Guard against low-similarity SequenceMatcher false positives (e.g.
    # "i could give you (a mirror)" vs "would i lie to you" or a one-word
    # candidate "Dance" vs "Dance Macabre"). When similarity is below 0.72 and
    # core titles do not match, require the EXACT same meaningful words: every
    # requested meaningful word present and no extra meaningful word added.
    if title_ok and title_score < 0.72 and not _title_core_match:
        _TITLE_STOP_WORDS = {
            "the", "and", "for", "with", "you", "your", "from", "that", "this",
            "are", "was", "not", "but", "out", "all", "can", "who", "how",
            "why", "what", "when", "where", "into", "over",
        }
        _exp_meaningful = {w for w in exp_title_words if len(w) >= 3 and w not in _TITLE_STOP_WORDS}
        _cand_meaningful = {w for w in cand_title_words if len(w) >= 3 and w not in _TITLE_STOP_WORDS}
        if _exp_meaningful:
            if _exp_meaningful != _cand_meaningful:
                title_ok = False
        elif exp_title_words:
            if not (set(exp_title_words) & set(cand_title_words)):
                title_ok = False

    if not title_ok and re.search(r"[\uAC00-\uD7AF\u4E00-\u9FFF]", expected_title or ""):
        if _normalise(expected_title) in _normalise(filename):
            title_ok = True
            title_score = max(title_score, 0.7)

    if not title_ok:
        logger.debug(
            "Rejected candidate — title mismatch",
            filename=filename[:180], expected_title=expected_title,
            parsed_title=str(parts.get("title") or ""), title_score=round(title_score, 2),
        )
        _note_reject(rejects, "title_mismatch")
        return 0.0

    if title_score > 0.7:
        score += 25 * min(1.0, title_score)
    elif _normalise(expected_title) in _normalise(filename):
        score += 15

    if expected_album:
        parsed_album = str(parts.get("album") or "").strip()
        album_score = _similarity(str(parts.get("album") or ""), expected_album)
        if parsed_album:
            album_mismatch = (
                album_score < 0.6
                and _normalise(expected_album) not in _normalise(filename)
                and not _normalise(parsed_album) in _normalise(expected_album)
            )
            compilation_context = _queue_item_is_compilation(
                expected_artist=expected_artist,
                expected_album_artist=expected_album_artist,
            )
            if (
                album_mismatch
                and not _title_core_match
                and (
                    (not compilation_context and title_score < 0.85)
                    or (compilation_context and title_score < 0.75)
                )
            ):
                logger.debug(
                    "Rejected candidate — album mismatch",
                    filename=filename[:180],
                    expected_album=expected_album,
                    parsed_album=parsed_album,
                    album_score=round(album_score, 2),
                    title_score=round(title_score, 2),
                )
                _note_reject(rejects, "album_mismatch")
                return 0.0

        if album_score > 0.6:
            score += 20 * min(1.0, album_score)
        elif _normalise(expected_album) in _normalise(filename):
            score += 10

    if expected_duration and result.get("length_seconds"):
        try:
            _cand_seconds = float(result["length_seconds"])
            _want_seconds = float(expected_duration)
        except (TypeError, ValueError):
            _cand_seconds = _want_seconds = 0.0

        if _cand_seconds > 0 and _want_seconds > 0:
            _length_tol = _length_tolerance_seconds()
            _length_diff = abs(_want_seconds - _cand_seconds)

            if _length_diff > _length_tol:
                logger.debug(
                    "Rejected candidate — length mismatch",
                    filename=filename[:180],
                    expected_seconds=round(_want_seconds, 1),
                    found_seconds=round(_cand_seconds, 1),
                    tolerance=_length_tol,
                )
                _note_reject(rejects, "length_mismatch")
                return 0.0

            dur_ratio = min(_want_seconds, _cand_seconds) / max(_want_seconds, _cand_seconds)
            if dur_ratio >= 0.9:
                score += 15 * dur_ratio

    bitrate = int(result.get("bitrate", 0) or 0)
    ext = (result.get("extension") or parts.get("format") or "").lower()

    is_lossless = bool(result.get("is_lossless")) or ext in ("flac", "wav", "aiff", "alac")
    if is_lossless:
        score += 10
    elif bitrate >= 320:
        score += 5
    elif 0 < bitrate < 192:
        score -= 10

    bit_depth = result.get("bit_depth")
    if bit_depth and is_lossless and int(bit_depth) >= 24:
        score += 3

    if result.get("has_free_upload_slot"):
        score += 3

    qlen = result.get("queue_length")
    if qlen is not None:
        try:
            qlen = int(qlen)
            if qlen == 0:
                score += 5
            elif qlen <= 5:
                score += 3
            elif qlen > 50:
                score -= 2
        except (TypeError, ValueError):
            pass

    uspeed = result.get("upload_speed")
    if uspeed is not None:
        try:
            if int(uspeed) > 1_000_000:
                score += 3
        except (TypeError, ValueError):
            pass

    # The year disagreement, applied last so it can never be masked by a bonus.
    if _year_penalty:
        score -= _year_penalty

    return round(score, 1)


def _select_best_result(
    results: list[dict[str, Any]],
    expected_artist: str,
    expected_title: str,
    expected_album: str | None = None,
    expected_duration: int | None = None,
    expected_year: Any = None,
    min_score: float = 45.0,
    *,
    expected_album_artist: str | None = None,
    miss_sink: list[dict[str, Any]] | None = None,
    qualifying_sink: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Score ``results`` and return the best one at or above ``min_score``.

    ``qualifying_sink`` (optional) receives EVERY result at or above
    ``min_score``, best first — the only safe fallback candidates if the best
    one cannot be downloaded.
    """
    scored: list[tuple[float, dict]] = []
    rejects: dict[str, int] = {}

    for r in results:
        s = _score_result(
            r, expected_artist, expected_title, expected_album,
            expected_duration, expected_year,
            rejects=rejects,
            expected_album_artist=expected_album_artist,
        )
        scored.append((s, r))

    scored.sort(key=lambda pair: -pair[0])
    for _score, _result in scored:
        try:
            _result["_match_score"] = round(float(_score), 1)
        except Exception:
            pass
    if qualifying_sink is not None:
        qualifying_sink.extend(r for s, r in scored if s >= min_score)

    if scored and scored[0][0] >= min_score:
        best_score, best = scored[0]
        logger.info(
            "Selected download candidate",
            artist=expected_artist,
            title=expected_title,
            album=expected_album,
            score=round(float(best_score), 1),
            filename=str(best.get("filename") or "")[:200],
            candidates=len(scored),
        )
        return best

    top_score, top = scored[0] if scored else (0.0, {})
    below_floor = sum(1 for s, _ in scored if 0 < s < min_score)
    if below_floor:
        rejects["below_floor"] = below_floor
    miss = {
        "min_score": min_score,
        "top_score": round(float(top_score), 1),
        "candidates": len(scored),
        "rejected": dict(rejects),
        "top_candidate": str(top.get("filename") or "")[:200],
    }
    if miss_sink is not None:
        miss_sink.append(miss)
        logger.debug(
            "Query yielded no qualifying candidate",
            artist=expected_artist,
            title=expected_title,
            top_score=miss["top_score"],
            candidates=miss["candidates"],
        )
        return None
    logger.warning(
        "No result met min_score — no qualifying download candidate",
        artist=expected_artist,
        title=expected_title,
        album=expected_album,
        min_score=min_score,
        top_score=round(float(top_score), 1),
        candidates=len(scored),
        rejected=rejects,
        top_candidate=str(top.get("filename") or "")[:200],
    )
    return None


def _warn_closest_search_miss(
    misses: list[dict[str, Any]],
    *,
    artist: str,
    title: str,
    album: str | None,
    queries_tried: int,
) -> dict[str, Any] | None:
    if not misses:
        return None
    best_miss = max(
        misses,
        key=lambda m: (int(m.get("candidates") or 0), float(m.get("top_score") or 0.0)),
    )
    if not int(best_miss.get("candidates") or 0):
        return None
    logger.warning(
        "No result met min_score — no qualifying download candidate",
        artist=artist,
        title=title,
        album=album,
        min_score=best_miss.get("min_score"),
        top_score=best_miss.get("top_score"),
        candidates=best_miss.get("candidates"),
        rejected=best_miss.get("rejected"),
        top_candidate=best_miss.get("top_candidate"),
        queries_tried=queries_tried,
    )
    return best_miss


def _attempt_candidate_downloads(
    slskd: Any,
    candidates: list[dict[str, Any]],
    queue_id: int,
    expected_artist: str,
    expected_title: str,
) -> tuple[bool, dict[str, Any] | None, str]:
    success = False
    chosen = None
    fail_reason = "download_failed"
    for candidate in candidates:
        if not _queue_item_exists(queue_id):
            logger.info("Queue item was removed while searching", queue_id=queue_id)
            return False, None, "item_removed"
        if not candidate.get("has_free_upload_slot", True):
            _block_peer(candidate.get("username"), candidate.get("filename"))
            fail_reason = "peer_no_free_slots"
            continue

        success = slskd.download_file(
            candidate["username"],
            candidate["filename"],
            size=int(candidate.get("size") or (candidate.get("size_mb", 0) * 1024 * 1024)),
        )
        if success:
            chosen = candidate
            break

        _block_peer(candidate.get("username"), candidate.get("filename"))
        fail_reason = "download_failed"
        log_unified(
            f"[QUEUE] {expected_artist} - {expected_title} → peer {candidate.get('username')} "
            f"failed ({fail_reason}), trying next candidate…"
        )
    return success, chosen, fail_reason


def _is_release_request(item: dict[str, Any]) -> bool:
    """True for a queue row that asks for a RELEASE, not a single track.

    Reported: ``Fuel - Pendulum`` (an album title) entered the track pipeline and
    produced one ``title_mismatch`` rejection after another, because the row was
    searched as if "Pendulum" were a song. A release request must be expanded
    from its tracklist, never matched as one file.
    """
    import_type = str(item.get("import_type") or "").strip().casefold()
    if import_type in {"album", "release", "release_group", "releasegroup"}:
        return True
    title = str(item.get("title") or "").strip()
    album = str(item.get("album") or "").strip()
    if not title or not album or title.casefold() != album.casefold():
        return False
    # An album-titled row with neither a track number nor a duration is a
    # release fallback, not a track that happens to share the album's name.
    return not item.get("track_number") and not item.get("duration")


def _process_release_request(item: dict[str, Any], queue_id: Any) -> dict[str, Any]:
    """Expand a release row into per-track rows; never search it as a track."""
    artist = str(item.get("artist") or "").strip()
    album = str(item.get("album") or item.get("title") or "").strip()
    release_id = str(
        item.get("release_mbid") or item.get("release_id") or ""
    ).strip()

    if not release_id:
        # ⚠️ PARK IT WITH A REAL RETRY TIME AND COUNT THE ATTEMPT.
        #
        # ``update_queue_item(status=...)`` left ``next_retry_at`` NULL, which
        # the ready query treats as DUE — so this row was re-fetched on every
        # queue cycle for hours (the log's "Album-typed queue row left
        # pending_release" every ~35s). Nothing ever incremented its attempt
        # count either, so it could never reach the retry limit and fail.
        #
        # 24h is right for the common cause: an album queued before its
        # release date has no release MBID yet, and that will not change
        # between cycles. Once the release is matched, the normal requeue path
        # picks it up immediately.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from db.repositories.queue import schedule_queue_retry

        _next = (_dt.now(_tz.utc) + _td(hours=24)).isoformat()
        _parked = schedule_queue_retry(
            int(queue_id),
            "pending_release",
            _next,
            reason=(
                "release request has no MusicBrainz release id — needs a "
                "release match, not a track search"
            ),
        )
        logger.info(
            "Album-typed queue row parked until its release is matched",
            queue_id=queue_id, artist=artist, album=album,
            next_retry_at=_next,
            status=(_parked or {}).get("status"),
        )
        return {
            "success": False,
            "status": "pending_release",
            "skipped": True,
        }

    try:
        result = start_release_download(
            release_id,
            album,
            artist,
            method="slskd",
            create_folder_group=True,
        )
    except Exception as exc:
        logger.warning(
            "Release request expansion failed",
            queue_id=queue_id, artist=artist, album=album,
            release_id=release_id, error=str(exc),
        )
        update_queue_item(
            queue_id,
            status="pending_release",
            failure_reason=f"release expansion failed: {exc}",
        )
        return {"success": False, "status": "pending_release", "skipped": True}

    created = int(result.get("queue_items_created") or 0)
    if result.get("success") and created:
        update_queue_item(
            queue_id,
            status="removed",
            failure_reason=f"expanded into {created} track request(s)",
        )
        logger.info(
            "Release request expanded into track rows",
            queue_id=queue_id, artist=artist, album=album,
            release_id=release_id, track_rows=created,
        )
        return {
            "success": True,
            "status": "release_expanded",
            "queue_items_created": created,
        }

    update_queue_item(
        queue_id,
        status="pending_release",
        failure_reason=(
            "release expansion produced no tracks"
            + (f": {result.get('error')}" if result.get("error") else "")
        ),
    )
    return {"success": False, "status": "pending_release", "skipped": True}


def _wait_for_manual_search_priority() -> None:
    """Stand aside while a person is waiting for the slskd search slot.

    ⭐ WHY THIS EXISTS. slskd serves ONE search at a time and this worker holds
    that slot almost continuously — one search per track at 35-145 s each, with
    the next cycle starting immediately when more rows are ready. An interactive
    search therefore had to win a race it could not win, and the client gave up
    with "Search slot did not free up". The user's report was exact: "It used to
    wait until it freed up."

    Bounded in BOTH directions: the claim itself expires
    (``PRIORITY_WINDOW_SECONDS``), and this waits at most that window plus a
    margin, so a crashed browser or a closed tab cannot park the queue. Never
    raises — a queue that cannot read the flag must carry on.
    """
    try:
        from services.downloads.manual_search_priority import (
            PRIORITY_WINDOW_SECONDS,
            priority_remaining_seconds,
        )
    except Exception:
        return

    try:
        remaining = priority_remaining_seconds()
        if remaining <= 0:
            return
        _cap = float(PRIORITY_WINDOW_SECONDS) + 15.0
        _sleep_for = min(remaining, _cap)
        logger.info(
            "Yielding the Soulseek search slot to a manual search",
            wait_seconds=round(_sleep_for, 1),
        )
        time.sleep(_sleep_for)
    except Exception as exc:
        logger.debug("Manual-search priority check failed", error=str(exc))


def process_queue_item(item: dict, slskd: SlskdService) -> dict:
    queue_id = item.get("id")
    logger.debug("Processing queue item", queue_id=queue_id)

    if not queue_id:
        logger.error("Missing queue_id in item", item=item)
        return {"success": False, "error": "missing_queue_id"}

    if item.get("file_path"):
        try:
            update_queue_item(queue_id, status="unmatched", failure_reason="local file — no download needed")
        except Exception:
            pass
        logger.info("Queue item has a local file_path — skipping Soulseek search", queue_id=queue_id, file_path=item.get("file_path"))
        return {"success": False, "status": "local_file_skip", "skipped": True}

    # ⭐ RELEASE REQUESTS LEAVE THE TRACK PIPELINE HERE.
    #
    # An album-typed fallback row (``import_type='album'``) must be expanded
    # from its tracklist by ``start_release_download``; searching it as a track
    # produced the "title is the album name" mismatch storms.
    if _is_release_request(item):
        return _process_release_request(item, queue_id)

    try:
        from services.queue_cleaner import clean_mangled_queue_item
        item = clean_mangled_queue_item(item)
    except Exception as exc:
        logger.debug("Pre-search cleaner skipped", error=str(exc))

    # Library reuse is handled BEFORE this pipeline runs — see
    # ``services.downloads.library_copy_service`` and
    # ``queue_processing_service.process_queue_item``. It has to happen before
    # the Soulseek availability gate, and it enforces the real quality gate;
    # the old copy attempted here duplicated it and only checked an album-name
    # format marker.

    expected_artist = (item.get("artist") or "").strip()
    expected_title = (item.get("title") or "").strip()
    expected_album = (item.get("album") or "").strip() or None
    expected_album_artist = (item.get("album_artist") or "").strip() or None
    expected_year = item.get("year") or item.get("release_year")
    expected_duration = None
    if item.get("duration"):
        expected_duration = queue_duration_seconds(item.get("duration"))

    # A compilation row often stores "Various Artists" in ``artist``. Matching
    # on that is meaningless: any artist's recording with the same title passes
    # the (skipped) artist gate. Recover the real performer from the queue
    # metadata when it exists, or from a non-generic album artist.
    _generic_artists = {
        "various", "various artists", "va", "v/a", "unknown",
        "unidentified", "unidentified artist", "-", "compilation",
    }
    if (expected_artist or "").casefold() in _generic_artists:
        _meta = item.get("metadata")
        if isinstance(_meta, str):
            try:
                import json as _json

                _meta = _json.loads(_meta or "{}")
            except Exception:
                _meta = {}
        if isinstance(_meta, dict):
            for _key in ("track_artist", "artist_credit", "performer", "artist"):
                _candidate_artist = str(_meta.get(_key) or "").strip()
                if (
                    _candidate_artist
                    and _candidate_artist.casefold() not in _generic_artists
                ):
                    expected_artist = _candidate_artist
                    break
        if (
            (expected_artist or "").casefold() in _generic_artists
            and expected_album_artist
            and expected_album_artist.casefold() not in _generic_artists
        ):
            expected_artist = expected_album_artist

    # Use the recovered performer in the primary query as well; the stored
    # generic artist must not make the search title-only when the real
    # performer is known.
    try:
        if (
            expected_artist
            and str(item.get("artist") or "").strip().casefold() in _generic_artists
        ):
            item = dict(item)
            item["artist"] = expected_artist
    except Exception:
        pass

    # ⭐ SHARED BREAKER GATE, BEFORE ANY SEARCH IS ATTEMPTED.
    #
    # The breaker is process-wide: once three infrastructure failures trip it,
    # every subsequent item parks immediately for the same window instead of
    # independently re-discovering the outage. After the window one search runs
    # as the health probe.
    #
    # ⚠️ ONLY connection failures trip this. A run of zero-result searches must
    # NOT route items through ``search_disconnected``: that counts an
    # infrastructure failure and can open the breaker, which is what made the
    # dashboard report an outage while slskd was healthy.
    if time.time() < _empty_search_pause_until:
        _park_behind_search_breaker(
            queue_id, expected_artist, expected_title,
            reason="slskd health pause after consecutive empty searches",
            retry_seconds=max(30, int(_empty_search_pause_until - time.time())),
        )
        return {"success": False, "status": "slskd_health_pause", "skipped": True}

    if _search_service_looks_down():
        search_disconnected(
            item, queue_id, expected_artist, expected_title,
            retry_seconds=max(30, _search_service_retry_seconds() or 30),
        )
        return {"success": False, "status": "search_service_down", "skipped": True}

    query = build_search_query(item)
    # Discover MusicBrainz artist aliases once per artist before the search
    # runs, so fallback queries can search the alternate name. A real search
    # client is required: with no slskd client there is no search to widen.
    if slskd is not None:
        try:
            from services.metadata.artist_alias_service import get_artist_match_names

            for _alias_artist in (expected_artist, expected_album_artist):
                if _alias_artist:
                    get_artist_match_names(
                        _alias_artist,
                        include_musicbrainz=True,
                        allow_network=True,
                        search_musicbrainz=True,
                    )
        except Exception:
            pass
    fallback_queries = _build_fallback_search_queries(item, query)
    started_at = time.time()

    try:
        # The row stays in the CLAIM status ('searching'). ``mark_processing``
        # moved it to 'processing', which the in-flight count does not
        # include — so the orchestrator could start more searches than
        # ``max_in_flight`` allowed — and which the orchestrator's
        # "processor left it claimed" check could not recognise.
        update_queue_item(queue_id, status="searching")
        _log_queue_event("searching", f"{expected_artist} - {expected_title} → searching Soulseek", queue_id)

        from helpers.config_helpers import (
            get_queue_search_tuning,
            get_search_quality_config,
        )

        _quality_cfg = get_search_quality_config()
        floor_bitrate = int(_quality_cfg.get("min_bitrate") or 192)
        fallback_bitrate = int(_quality_cfg.get("fallback_min_bitrate") or 128)
        allow_low_quality_fallback = bool(_quality_cfg.get("allow_low_quality_fallback", False))

        _search_tuning = get_queue_search_tuning()
        _primary_wait = int(_search_tuning.get("search_max_wait_seconds") or 0)
        _fallback_wait = int(_search_tuning.get("fallback_search_max_wait_seconds") or 0)
        _empty_abort = float(_search_tuning.get("search_empty_abort_seconds") or 0)
        _shrink_after = int(_search_tuning.get("search_empty_shrink_after") or 0)
        _shrunken_wait = int(_search_tuning.get("search_shrunken_wait_seconds") or 0)

        best = None
        all_results: list[dict[str, Any]] = []
        # Deduplicate across query variants by peer + full path. The same file
        # routinely appears in several fallback queries; evaluating it again
        # wasted the 200-candidate budget.
        _seen_candidate_keys: set[tuple[str, str]] = set()
        searched_queries: list[str] = []
        used_low_quality_fallback = False
        results: list[dict[str, Any]] = []
        _misses: list[dict[str, Any]] = []
        _qualifying: list[dict[str, Any]] = []
        _rejected_dropped = 0

        bitrate_tiers: list[tuple[int, bool]] = [(floor_bitrate, True)]
        if allow_low_quality_fallback and fallback_bitrate < floor_bitrate:
            bitrate_tiers.append((fallback_bitrate, False))

        consecutive_empty = 0
        for tier_index, (tier_bitrate, long_first_wait) in enumerate(bitrate_tiers):
            for idx, q in enumerate([query] + fallback_queries):
                searched_queries.append(q)
                wait_seconds = _search_query_wait(
                    idx=idx,
                    consecutive_empty=consecutive_empty,
                    long_first_wait=long_first_wait,
                    primary_wait=_primary_wait,
                    fallback_wait=_fallback_wait,
                    shrink_after=_shrink_after,
                    shrunken_wait=_shrunken_wait,
                )
                
                # ⚠️ LET A HUMAN HAVE THE SEARCH SLOT.
                #
                # slskd serves ONE search at a time. This worker holds it almost
                # continuously (one search per track, 35-145 s each, next cycle
                # immediately), so a manual search raced a job that never
                # paused — the reported "Soulseek search slot did not free up",
                # which used to wait. The interactive route claims this flag;
                # yield the slot and re-check shortly.
                _wait_for_manual_search_priority()

                # Ensure we safely clean up orphaned searches if slskd has old ones
                results = slskd.search_and_filter(
                    q,
                    min_bitrate=tier_bitrate,
                    wait_seconds=wait_seconds,
                    empty_abort_seconds=_empty_abort,
                    cancel_when_done=True,
                )
                if results is None:
                    search_disconnected(item, queue_id, expected_artist, expected_title)
                    return {"success": False, "status": "slskd_disconnected", "skipped": True}
                results = _filter_blocked_peers(results)
                # Files already rejected for THIS row (survives restarts and
                # does not expire): never select them again.
                results, _dropped = _filter_rejected_for_item(results, item)
                _rejected_dropped += _dropped

                # ⭐ PER-QUERY 50, OVERALL 200 UNIQUE. ``search_and_filter``
                # already caps each query at 50; the fallbacks exist to surface
                # files that query did not rank. Evaluating the same peer/path
                # twice would consume the overall budget, so dedupe here.
                new_results: list[dict[str, Any]] = []
                for candidate in results:
                    key = _candidate_key(candidate)
                    if key in _seen_candidate_keys:
                        continue
                    _seen_candidate_keys.add(key)
                    new_results.append(candidate)
                all_results.extend(new_results)
                consecutive_empty = consecutive_empty + 1 if not results else 0

                best = _select_best_result(
                    new_results,
                    expected_artist=expected_artist,
                    expected_title=expected_title,
                    expected_album=expected_album,
                    expected_album_artist=expected_album_artist,
                    expected_duration=expected_duration,
                    expected_year=expected_year,
                    miss_sink=_misses,
                    qualifying_sink=_qualifying,
                )
                if best:
                    used_low_quality_fallback = tier_index > 0
                    break

                # ⚠️ THE FALLBACKS ARE NOT SKIPPED JUST BECAUSE THE PRIMARY
                # FOUND CANDIDATES. Reported: difficult searches stopped at
                # exactly 50, with all 50 rejected — the correct file was in a
                # later query's results. The budget is now the shared 200-unique
                # ceiling; the loop stops early only when a match qualifies.
                if len(all_results) >= _MAX_UNIQUE_CANDIDATES:
                    logger.info(
                        "Candidate budget reached — stopping fallback queries",
                        queue_id=queue_id,
                        artist=expected_artist,
                        title=expected_title,
                        candidates=len(all_results),
                    )
                    break
            if best:
                break
            if len(all_results) >= _MAX_UNIQUE_CANDIDATES:
                break

        elapsed = round(time.time() - started_at, 1)

        if _rejected_dropped:
            logger.info(
                "Skipped candidates already rejected for this queue item",
                queue_id=queue_id,
                skipped=_rejected_dropped,
            )
            try:
                from helpers.logging_config import log_activity

                log_activity(
                    "search",
                    f"Skipped {_rejected_dropped} previously rejected candidate(s).",
                    queue_id=queue_id,
                    skipped=_rejected_dropped,
                )
            except Exception:
                pass

        if not all_results:
            _log_search_event(
                search_type="automatic",
                query=query,
                queue_id=queue_id,
                item=item,
                result_count=0,
                duration_seconds=elapsed,
                notes="no_results",
            )

            # ⚠️ COUNT ONE EMPTY TRACK, NOT ONE EMPTY QUERY VARIANT.
            #
            # This used to bump the process-wide streak inside the query loop,
            # so ONE unfindable track consumed the whole allowance: every
            # fallback variant counted separately ("Adele - One and Only",
            # "Adele - and Only", "Adele - One Only", ...). Five variants of one
            # song then tripped a breaker that would have needed five genuinely
            # empty tracks.
            #
            # It also tripped the INFRASTRUCTURE counter, so the dashboard
            # reported "search service is unreachable" while slskd was serving
            # 250-response searches and completing downloads at 112 KB/s.
            _empty_streak = _bump_empty_streak(False)

            # ⚠️ AN OUTAGE MUST NOT BECOME A MISS.
            # ...but a streak of empty RESULTS is not proof of an outage; it is
            # evidence that these particular tracks are hard to find.
            #
            # Use the SAME per-item progressive backoff ladder as any other
            # search miss. Parking every zero-result track behind a fixed 300s
            # window bypassed retry_count, so the same small set of tracks
            # cycled forever (the reported Delta Goodrem x24 / several x10).
            if _empty_streak >= _EMPTY_STREAK_LIMIT:
                _schedule_search_retry(
                    queue_id, item, f"no results ({elapsed:.0f}s)"
                )
                logger.debug(
                    "Zero-result search scheduled with progressive backoff",
                    queue_id=queue_id,
                    empty_streak=_empty_streak,
                    limit=_EMPTY_STREAK_LIMIT,
                )
                return {"success": False, "status": "search_service_down", "skipped": True}

            log_unified(f"[QUEUE] {expected_artist} - {expected_title} → failed: no_results ({elapsed:.0f}s)")
            _log_queue_event("failed", f"{expected_artist} - {expected_title} → failed: no_results ({elapsed:.0f}s)", queue_id)
            _schedule_search_retry(queue_id, item, f"no_results ({elapsed:.0f}s)")
            return {"success": False, "status": "no_results"}

        # ⚠️ ANY non-empty response proves the search path is alive — reset the
        # zero-result streak and its health pause here. ``_bump_empty_streak(True)``
        # was never called by the pipeline, so after the first 10 empty tracks the
        # streak stayed >= limit for ever even while searches were returning
        # hundreds of candidates; every later miss re-armed the 900 s pause and
        # parked the whole ready queue behind it (the log's repeated
        # "slskd health pause after consecutive empty searches" lines).
        _bump_empty_streak(True)

        if not best:
            logger.info("No qualifying result for queue item", queue_id=queue_id, artist=expected_artist, title=expected_title)
            _best_miss = _warn_closest_search_miss(
                _misses,
                artist=expected_artist,
                title=expected_title,
                album=expected_album,
                queries_tried=len(searched_queries),
            )
            # Carry WHY the candidates failed into the search event itself.
            # Otherwise "no_qualifying_result: candidates=112" is indistinguishable
            # from a parsing bug: the reject breakdown lives only in the warning
            # line, which is easy to miss in a busy log.
            _miss_note = ""
            if _best_miss:
                _miss_note = (
                    f", top_score={_best_miss.get('top_score')}"
                    f", rejected={_best_miss.get('rejected')}"
                )
            _log_search_event(
                search_type="automatic",
                query=query,
                queue_id=queue_id,
                item=item,
                result_count=len(all_results),
                duration_seconds=elapsed,
                notes=(
                    f"no_qualifying_result: candidates={len(all_results)}, "
                    f"queries={len(searched_queries)}{_miss_note}"
                ),
                selected_result=best,
                results=all_results,
            )
            log_unified(f"[QUEUE] {expected_artist} - {expected_title} → failed: no_qualifying_result ({len(all_results)} candidates)")
            _log_queue_event("failed", f"{expected_artist} - {expected_title} → failed: no_qualifying_result ({len(all_results)} candidates)", queue_id)
            _schedule_search_retry(queue_id, item, f"no_qualifying_result ({len(all_results)} candidates)")
            return {"success": False, "status": "no_qualifying_result"}

        if not _queue_item_exists(queue_id):
            logger.info("Queue item was removed while searching", queue_id=queue_id)
            return {"success": False, "status": "item_removed"}

        update_queue_item(queue_id, status="downloading")
        # Correlated selection event: the same queue_id follows the candidate
        # into the transfer/verification/import stages. For a compilation the
        # album artist and the requested track artist are both shown so the
        # performer is never implied by a generic "Various Artists".
        try:
            from helpers.logging_config import log_activity

            _generic_artists = {
                "various", "various artists", "va", "unknown",
                "unidentified", "unidentified artist", "-",
            }
            _track_artist = (expected_artist or "").strip()
            _album_artist = (expected_album_artist or "").strip()
            _performer = (
                _track_artist
                if _track_artist.casefold() not in _generic_artists
                else "unknown"
            )
            # Same separator in EVERY log line and in ``found_filename``; a
            # selection line with backslashes and a download line with forward
            # slashes made the same candidate look like two different files.
            _candidate_filename = (
                str(best.get("filename") or "").replace("\\", "/").strip()
            )
            log_activity(
                "selection",
                f"Match selected: {expected_artist or _performer} – {expected_title}",
                queue_id=queue_id,
                candidate_id=f"{best.get('username') or ''}:{_candidate_filename}",
                score=best.get("_match_score"),
                album_artist=_album_artist or "unknown",
                requested_track_artist=_performer,
                match_basis=(
                    "title/album/filename; performer unknown"
                    if _performer == "unknown"
                    else "artist + title + album/duration evidence"
                ),
                filename=str(best.get("filename") or "")[:200],
            )
        except Exception:
            pass
        try:
            from helpers.logging_config import log_activity

            log_activity(
                "download",
                "Download requested.",
                queue_id=queue_id,
                candidate_id=f"{best.get('username') or ''}:{_candidate_filename}",
            )
        except Exception:
            pass
        # Fallback candidates are ONLY other results that met ``min_score``.
        # The old code took the next raw search results UNSCORED, so when the
        # best peer failed it could download a different song, a remix or
        # another artist — which then failed verification and was deleted.
        candidates: list[dict[str, Any]] = [best]
        _best_key = _peer_key(best.get("username"), best.get("filename"))
        for r in _qualifying:
            if len(candidates) >= 3:
                break
            if _peer_key(r.get("username"), r.get("filename")) != _best_key and r not in candidates:
                candidates.append(r)

        success, chosen, fail_reason = _attempt_candidate_downloads(
            slskd, candidates, queue_id, expected_artist, expected_title
        )

        if not success and fail_reason == "item_removed":
            return {"success": False, "status": "item_removed"}

        if not success:
            try:
                from helpers.logging_config import log_activity

                _chosen_filename = (
                    str(chosen.get("filename") or "").replace("\\", "/").strip()
                    if chosen
                    else ""
                )
                log_activity(
                    "failure",
                    f"Download rejected: {fail_reason}",
                    level="warning",
                    queue_id=queue_id,
                    candidate_id=(
                        f"{chosen.get('username') or ''}:{_chosen_filename}"
                        if chosen
                        else None
                    ),
                    reason=fail_reason,
                )
            except Exception:
                pass
            _log_search_event(
                search_type="automatic",
                query=query,
                queue_id=queue_id,
                item=item,
                result_count=len(results),
                duration_seconds=elapsed,
                notes=fail_reason,
                selected_result=chosen or best,
                results=results,
            )
            log_unified(f"[QUEUE] {expected_artist} - {expected_title} → failed: {fail_reason}")
            _log_queue_event("failed", f"{expected_artist} - {expected_title} → failed: {fail_reason}", queue_id)
            mark_failed(queue_id, fail_reason)
            return {"success": False, "status": fail_reason}

        _stored_filename = str(chosen.get("filename") or "").replace("\\", "/").strip()
        update_queue_item(
            queue_id,
            found_filename=_stored_filename,
            status="downloading",
        )
        
        _fallback_note = " (low-quality fallback)" if used_low_quality_fallback else ""
        try:
            from helpers.logging_config import log_activity

            log_activity(
                "download",
                f"Download started: {expected_artist} – {expected_title}",
                queue_id=queue_id,
                candidate_id=f"{chosen.get('username') or ''}:{_stored_filename}",
                transfer_id=chosen.get("transfer_id") or chosen.get("id"),
                peer=chosen.get("username"),
                path=_stored_filename[:200],
                fallback=bool(used_low_quality_fallback),
            )
        except Exception:
            pass
        log_unified(
            f"[QUEUE] {expected_artist} - {expected_title} → downloading from {chosen.get('username')} "
            f"({_stored_filename}){_fallback_note}"
        )
        _log_search_event(
            search_type="automatic",
            query=query,
            queue_id=queue_id,
            item=item,
            result_count=len(results),
            duration_seconds=elapsed,
            notes="download_started" + _fallback_note,
            selected_result=chosen or best,
            results=results,
        )
        _log_queue_event(
            "downloading",
            f"{expected_artist} - {expected_title} → downloading from {chosen.get('username')} ({_stored_filename}){_fallback_note}",
            queue_id,
        )

        return {
            "success": True,
            "status": "downloading",
            "query": query,
            "match": best,
        }

    except Exception as e:
        logger.error("Error processing queue item", queue_id=queue_id, error=str(e), exc_info=True)
        log_unified(f"[QUEUE] {expected_artist} - {expected_title} → failed: {e}")
        _log_queue_event("failed", f"{expected_artist} - {expected_title} → failed: {e}", queue_id)
        mark_failed(queue_id, str(e))
        return {"success": False, "error": str(e)}


def _log_search_event(
    *,
    search_type: str,
    query: str,
    queue_id: int | None,
    item: dict,
    result_count: int,
    duration_seconds: float | None = None,
    notes: str | None = None,
    selected_result: dict | None = None,
    results: list | None = None,
) -> None:
    try:
        from db.repositories.search_logs import log_slskd_search
        log_slskd_search(
            search_type=search_type,
            query=query,
            queue_id=queue_id,
            artist=(item.get("artist") or "").strip(),
            title=(item.get("title") or "").strip(),
            album=(item.get("album") or "").strip(),
            result_count=result_count,
            duration_seconds=duration_seconds,
            notes=notes,
            selected_result=selected_result,
            results=results,
        )
    except Exception as exc:
        logger.debug("Could not log slskd search event", error=str(exc))

    try:
        artist = (item.get("artist") or "").strip()
        title = (item.get("title") or "").strip()
        context = " | ".join(p for p in (artist, title) if p)
        suffix = f" ({notes})" if notes else ""
        log_search(
            f"[{search_type.upper()}] {query}"
            + (f" :: {context}" if context else "")
            + f" → {result_count} results in {round(duration_seconds or 0, 1)}s{suffix}",
            queue_id=queue_id,
            search_type=search_type,
            result_count=result_count,
        )
    except Exception:
        pass


def _log_queue_event(event_type: str, message: str, queue_id: int | None) -> None:
    try:
        from services.queue.queue_diagnostics_service import log_queue_event
        log_queue_event(event_type, message, queue_id=queue_id)
    except Exception:
        pass


def _queue_item_exists(queue_id: int | None) -> bool:
    if queue_id is None:
        return False
    try:
        with db_session() as session:
            result = session.execute(
                text("SELECT 1 FROM download_queue WHERE id = :qid"),
                {"qid": int(queue_id)},
            )
            return result.fetchone() is not None
    except Exception as exc:
        logger.debug("Item existence check failed", queue_id=queue_id, error=str(exc))
        return True


def run_pipeline(slskd: SlskdService, limit: int = 10) -> Dict[str, Any]:
    queue = get_ready_for_processing(limit)

    results = {
        "processed": 0,
        "success": 0,
        "failed": 0,
        "details": [],
    }

    for item in queue:
        result = process_queue_item(item, slskd)

        results["processed"] += 1
        results["details"].append(result)

        if result.get("success"):
            results["success"] += 1
        else:
            results["failed"] += 1

    return results


def sync_transfers(slskd: SlskdService) -> Dict[str, Any]:
    transfers = slskd.get_active_downloads()
    updated = 0

    for t in transfers:
        try:
            queue_id = t.get("queue_id")
            if not queue_id:
                continue

            update_queue_item(
                queue_id,
                status="downloading",
                progress=t.get("progress"),
                speed=t.get("speed"),
            )
            updated += 1
        except Exception as e:
            logger.debug("Failed to update transfer", error=str(e))

    return {
        "success": True,
        "updated": updated,
        "total": len(transfers),
    }


def transfer_and_verify_download(
    source_path: str,
    dest_path: str,
    queue_id: int | None = None,
    *,
    convert_flac_to_mp3: bool = False,
    mp3_bitrate: int = 320,
    conversion_target: str = "mp3",
) -> dict[str, Any]:
    import subprocess
    from services.downloads.download_verification_service import (
        mark_queue_item_moved,
        verify_file_in_music,
    )
    from services.infrastructure.filesystem_service import transfer_download_to_music

    final_dest = dest_path
    source_ext = os.path.splitext(source_path)[1].lower()
    target_format = conversion_target if conversion_target in ("mp3", "m4a") else "mp3"

    if convert_flac_to_mp3 and source_ext == ".flac":
        final_dest = os.path.splitext(dest_path)[0] + f".{target_format}"
        os.makedirs(os.path.dirname(final_dest), exist_ok=True)
        codec_args = (
            ["-c:a", "aac", "-b:a", f"{mp3_bitrate}k"]
            if target_format == "m4a"
            else ["-c:a", "libmp3lame", "-b:a", f"{mp3_bitrate}k", "-id3v2_version", "3"]
        )
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", source_path, *codec_args, final_dest],
                capture_output=True, timeout=300, check=True,
            )
            logger.info(
                "Converted FLAC to %s" % target_format.upper(),
                source=source_path, dest=final_dest,
            )
            try:
                os.remove(source_path)
            except Exception:
                pass
        except Exception as exc:
            logger.error(
                "FLAC to %s conversion failed" % target_format.upper(),
                source=source_path, error=str(exc),
            )
            return {"success": False, "error": f"Conversion failed: {exc}"}
    else:
        tr = transfer_download_to_music(source_path, final_dest)
        if not tr.get("success"):
            return tr
        final_dest = tr.get("target_path", final_dest)

    if queue_id:
        mark_queue_item_moved(queue_id, final_dest)

    return verify_file_in_music(queue_id or 0, final_dest)


def start_release_download(release_id: Any, release_title: str, artist: str, method: str = 'slskd', create_folder_group: bool = True) -> dict[str, Any]:
    try:
        logger.info("Starting release download", release_id=release_id, artist=artist, title=release_title)

        resolved_release_id = resolve_release_id(release_id)
        mb_data = fetch_musicbrainz_release_metadata(resolved_release_id)

        if not mb_data:
            mb_data = fetch_release_metadata(resolved_release_id)

        if not mb_data:
            return {"success": False, "error": "MusicBrainz fetch failed"}

        release_year = mb_data.get("release_year")
        tracks = mb_data.get("tracks", [])
        total_tracks = len(tracks)

        release_album_artist = mb_data.get("artist") or artist

        monitoring_folder = None
        mb_release_db_id = None
        if create_folder_group:
            monitoring_folder = create_monitoring_folder(
                artist, release_title, release_year
            )
            mb_release_db_id = upsert_musicbrainz_release(
                resolved_release_id,
                release_title,
                artist,
                release_year,
                total_tracks,
                monitoring_folder,
                method,
                album_artist=release_album_artist,
                release_source='musicbrainz',
            )

        queue_source = 'soulseek'
        _album_metadata: dict[str, Any] = {}
        if isinstance(mb_data, dict):
            try:
                from services.downloads.download_completion_service import (
                    _album_level_mb_fields,
                )
                _album_metadata = _album_level_mb_fields(mb_data)
            except Exception as _album_exc:
                logger.debug(
                    "Could not derive album-level queue metadata",
                    release_id=resolved_release_id,
                    error=str(_album_exc),
                )
        queue_result = add_release_tracks_to_queue_detailed(
            resolved_release_id,
            tracks,
            artist,
            release_title,
            album_artist=release_album_artist,
            queue_source=queue_source,
            year=release_year,
            album_metadata=(_album_metadata or None),
        )
        queue_ids = list(queue_result.get("queue_ids") or [])

        return {
            "success": True,
            "mb_release_db_id": mb_release_db_id,
            "queue_items_created": len(queue_ids),
            "queue_ids": queue_ids,
            "queued": bool(queue_ids),
            "queue_reason": queue_result.get("reason"),
            "queue_message": queue_result.get("message") or "",
            "queue_skipped": {
                "in_library": queue_result.get("in_library") or 0,
                "already_queued": queue_result.get("already_queued") or 0,
                "already_active": queue_result.get("already_active") or 0,
                "duplicate": queue_result.get("duplicate") or 0,
            },
            "total_tracks": queue_result.get("total_tracks") or 0,
        }

    except Exception as e:
        logger.error("Failed to start release download", error=str(e), exc_info=True)
        return {"success": False, "error": str(e)}

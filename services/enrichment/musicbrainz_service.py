"""MusicBrainz enrichment and lookup service.

Owns MusicBrainz interpretation and matching rules. This module performs no
Track mutation except through the explicit Link/Align write helpers below,
which only ever write the fields their name promises (mbid for Link;
title/track_number/disc_number for Align) so the two album-page actions stay
independently safe to run.
"""
from __future__ import annotations

import atexit
import difflib
import itertools
import json
import os
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable, Iterator, TypeVar

import structlog

try:
    from rapidfuzz import fuzz as _rapidfuzz_fuzz  # type: ignore[import-untyped]
    _HAVE_RAPIDFUZZ = True
except ImportError:
    _rapidfuzz_fuzz = None
    _HAVE_RAPIDFUZZ = False

from api_clients.musicbrainz_http import (
    MusicBrainzHttpClient,
    bind_musicbrainz_lookup_context,
    circuit_drop_count,
    escape_lucene_special_chars as Escape_lucene_special_chars,
)
from helpers.normalization_service import (
    edition_annotations_compatible as Edition_annotations_compatible,
    extract_edition_annotation as Extract_edition_annotation,
    extract_version_info as Extract_version_info,
    format_duration_mmss as Format_duration_mmss,
    is_track_artist_placeholder,
    normalize_string as Normalize_string,
    normalize_core_title as Normalize_core_title,
    normalize_title_for_lookup as Normalize_title_for_lookup,
    normalize_title_for_lucene_query as Normalize_title_for_lucene_query,
    normalize_title_for_mbid_match as Normalize_title_for_mbid_match,
    strip_featured_artist as Strip_featured_artist,
    strip_search_keywords as Strip_search_keywords,
    strip_single_release_suffix as Strip_single_release_suffix,
    strip_credited_artist_prefix as Strip_credited_artist_prefix,
    titles_match_for_review as Titles_match_for_review,
    track_duration_seconds as Track_duration_seconds,
)
from services.catalog.album_classification_service import (
    detect_greatest_hits_album,
    is_live_or_alternate_album,
)

Logger = structlog.get_logger(__name__)

T = TypeVar("T")

DURATION_TOLERANCE_SECONDS = 5


def length_tolerance_seconds() -> float:
    try:
        from helpers.config_helpers import get_length_tolerance_seconds

        return float(get_length_tolerance_seconds())
    except Exception:
        return float(DURATION_TOLERANCE_SECONDS)


__all__ = [
    "MusicBrainzService",
    "align_album_tracklist",
    "build_artist_credit_string",
    "calculate_match_score",
    "compare_musicbrainz_release",
    "fetch_musicbrainz_release_metadata",
    "fetch_release_metadata",
    "get_musicbrainz_best_release",
    "get_release_group_releases",
    "get_shared_mb_client",
    "get_shared_mb_service",
    "link_album_mbids",
    "lookup_musicbrainz_album",
    "lookup_recording_metadata",
    "merge_metadata",
    "primary_album_artist",
    "resolve_release_id",
]

def _default_cache_file() -> str:
    for candidate in ("/data", "/config", "/var/lib/popularr"):
        if os.path.isdir(candidate) and os.access(candidate, os.W_OK):
            return os.path.join(candidate, "mbid_cache.json")
    return "mbid_cache.json"

CACHE_FILE = os.getenv("MUSICBRAINZ_CACHE_FILE", "") or _default_cache_file()

_HEARTBEAT_SECONDS = max(5.0, float(os.getenv("MUSICBRAINZ_HEARTBEAT_SECONDS", "30")))
_MONITOR_TICK_SECONDS = 2.0

_CACHE_FLUSH_SECONDS = max(
    5.0, float(os.getenv("MUSICBRAINZ_CACHE_FLUSH_SECONDS", "30"))
)

_CACHE_IO_LOCK = threading.Lock()
_INIT_LOCK = threading.RLock()

#: The parsed cache file, read once per process.
#:
#: ``None`` = not read yet. Two singleton factories (``_get_service`` and
#: ``get_shared_mb_service``) each construct a ``MusicBrainzService``, and both
#: ended up in the same process; reading the file per instance doubled the
#: startup cost and left two independent maps racing to overwrite each other.
_CACHE_FILE_ENTRIES: dict[str, Any] | None = None


def _load_cache_file_once() -> dict[str, Any]:
    """The persisted MBID entries, parsed once per process (may be empty)."""
    global _CACHE_FILE_ENTRIES
    with _INIT_LOCK:
        if _CACHE_FILE_ENTRIES is not None:
            return _CACHE_FILE_ENTRIES
        entries: dict[str, Any] = {}
        try:
            if os.path.exists(CACHE_FILE):
                with _CACHE_IO_LOCK:
                    with open(CACHE_FILE, "r", encoding="utf-8") as handle:
                        payload = json.load(handle)
                loaded = payload.get("entries") if isinstance(payload, dict) else None
                if isinstance(loaded, dict):
                    entries = loaded
        except Exception as exc:
            # A corrupt or truncated file is ignored outright: this cache is an
            # optimisation, never a source of truth.
            Logger.debug("MBID cache could not be read — starting empty", error=str(exc))
            entries = {}
        _CACHE_FILE_ENTRIES = entries
        return entries

_MB_BATCH_CHUNK = 20
_MB_BATCH_SIMILARITY_FLOOR = 0.6
_MBID_CACHE_SIMILARITY_FLOOR = 0.6
_MBID_CACHE_TTL_SECONDS = 30 * 24 * 3600
_MBID_NEGATIVE_TTL_SECONDS = 7 * 24 * 3600
#: Short backoff after a KNOWN recording MBID lookup fails transiently. This
#: stops a forced scan from retrying the same live recording 60s at a time.
_KNOWN_MBID_TRANSIENT_BACKOFF_SECONDS = 300.0
#: Ranking has never needed more than the top ten candidates, and the search
#: payload carries ``releases+release-groups`` for EVERY result — so the page
#: size is the per-call server cost. The cache key still records the caller's
#: requested ``limit`` (the historical default 15), so persisted positive and
#: negative entries keep validating across a deploy instead of triggering a
#: re-search of the whole library.
_MBID_SEARCH_PAGE_LIMIT = 10
_MBID_CACHE_MAX_SIZE = 5000
_RELEASE_GROUP_MATCH_FLOOR = 0.6

_TRACK_COUNT_REFINE_LIMIT = 3
#: Above this many local tracks the release is album-sized, so an EP/Single
#: release group cannot be the right identity however well its name scores.
_ALBUM_SIZED_TRACK_COUNT = 6
_RECORDING_RELATIONSHIP_INC = "artist-rels+work-rels+work-level-rels"


def _is_album_sized_track_count(count: Any) -> bool:
    try:
        return int(count or 0) > _ALBUM_SIZED_TRACK_COUNT
    except (TypeError, ValueError):
        return False


def _track_count_penalty(counts: list[int], expected_count: int) -> float:
    """Score penalty for a candidate release group's track counts.

    Prefer a count at or ABOVE the local count (a deluxe/expanded edition is
    still the same album) over one BELOW it (a 5-track EP is not an 11-track
    album). Missing tracks are therefore penalised five times as hard as extra
    ones.
    """
    try:
        expected = int(expected_count or 0)
    except (TypeError, ValueError):
        return 0.0
    usable = [int(c) for c in counts if int(c or 0) > 0]
    if not expected or not usable:
        return 0.0
    at_or_above = [c for c in usable if c >= expected]
    if at_or_above:
        return (min(at_or_above) - expected) * 0.02
    return (expected - max(usable)) * 0.10

_TRACKLIST_TITLE_FLOOR = 0.55

#: How close two titles must be before a TRACK-NUMBER pairing is trusted.
#:
#: ⚠️ Higher than the fuzzy-search floor. ``_TRACKLIST_TITLE_FLOOR`` only has
#: to find a candidate by name; this one decides whether the number may pair
#: two rows, and a shared word ("Stacy's Momma" vs "Stacy's Mom") clears 0.55
#: while describing different songs. At 0.85 a position match needs the names
#: to genuinely agree; anything weaker falls through to the fuzzy arm, which
#: also requires the lengths not to contradict it.
_TRACKLIST_PAIRING_TITLE_FLOOR = 0.85
_TRACKLIST_MATCH_FLOOR = 0.6

_ALIGN_WRITABLE_FIELDS = ("title", "track_number", "disc_number")
_LINK_WRITABLE_FIELDS = ("mbid",)

_COMPARE_LIBRARY_TRACKS_SQL = """
    SELECT id, title, track_number, disc_number, artist, year,
           mbid, file_path, duration, mb_ignored_fields, is_cover
    FROM tracks
    WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)
      AND LOWER(COALESCE(album, '')) = LOWER(:album)
    ORDER BY COALESCE(disc_number, '1'), COALESCE(track_number, '999')
"""

_LIBRARY_TRACK_COLUMNS = (
    "id", "title", "track_number", "disc_number", "artist", "year",
    "mbid", "file_path", "duration", "mb_ignored_fields", "is_cover",
)


def _error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"

def _year_of(value: Any) -> int | None:
    text_value = str(value or "").strip()
    return int(text_value[:4]) if len(text_value) >= 4 and text_value[:4].isdigit() else None

def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default

@contextmanager
def _logged_section(section: str, **context: Any) -> Iterator[None]:
    started = time.monotonic()
    Logger.debug("[MB] section started", section=section, **context)
    try:
        yield
    except Exception as exc:
        Logger.exception(
            "[MB] section failed",
            section=section,
            elapsed_s=round(time.monotonic() - started, 3),
            error=_error(exc),
            **context,
        )
        raise
    else:
        Logger.debug(
            "[MB] section completed",
            section=section,
            elapsed_s=round(time.monotonic() - started, 3),
            **context,
        )


_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: "OrderedDict[int, dict[str, Any]]" = OrderedDict()
_INFLIGHT_IDS = itertools.count()
_MONITOR_THREAD: threading.Thread | None = None

def _monitor_loop() -> None:
    while True:
        time.sleep(_MONITOR_TICK_SECONDS)
        now = time.monotonic()
        due: list[dict[str, Any]] = []
        with _INFLIGHT_LOCK:
            for entry in _INFLIGHT.values():
                if now >= entry["next_warn"]:
                    entry["next_warn"] = now + _HEARTBEAT_SECONDS
                    due.append(
                        {
                            "section": entry["section"],
                            "elapsed_s": round(now - entry["started"], 1),
                            "context": entry["context"],
                        }
                    )
        for item in due:
            Logger.warning(
                "[MB] call still running",
                section=item["section"],
                elapsed_s=item["elapsed_s"],
                **item["context"],
            )

def _ensure_monitor() -> None:
    global _MONITOR_THREAD
    if _MONITOR_THREAD is not None and _MONITOR_THREAD.is_alive():
        return
    with _INIT_LOCK:
        if _MONITOR_THREAD is None or not _MONITOR_THREAD.is_alive():
            _MONITOR_THREAD = threading.Thread(
                target=_monitor_loop,
                name="mb-heartbeat-monitor",
                daemon=True,
            )
            _MONITOR_THREAD.start()

def _call_with_heartbeat(
    section: str,
    func: Callable[..., T],
    *args: Any,
    log_context: dict[str, Any] | None = None,
    **kwargs: Any,
) -> T:
    from services.scan_work_cancel import check_cancelled

    check_cancelled()
    context = dict(log_context or {})
    started = time.monotonic()
    _ensure_monitor()
    call_id = next(_INFLIGHT_IDS)
    with _INFLIGHT_LOCK:
        _INFLIGHT[call_id] = {
            "section": section,
            "started": started,
            "context": context,
            "next_warn": started + _HEARTBEAT_SECONDS,
        }

    Logger.debug("[MB] call started", section=section, **context)
    try:
        with bind_musicbrainz_lookup_context(section, context):
            result = func(*args, **kwargs)
        check_cancelled()
    except Exception as exc:
        Logger.exception(
            "[MB] call failed",
            section=section,
            elapsed_s=round(time.monotonic() - started, 3),
            error=_error(exc),
            **context,
        )
        raise
    else:
        Logger.debug(
            "[MB] call completed",
            section=section,
            elapsed_s=round(time.monotonic() - started, 3),
            **context,
        )
        return result
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(call_id, None)


def _similarity(a: str, b: str) -> float:
    from services.popularity.popularity_math import fuzzy_match_score
    return fuzzy_match_score(a, b)

def _mbid_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if _HAVE_RAPIDFUZZ and _rapidfuzz_fuzz is not None:
        return _rapidfuzz_fuzz.token_sort_ratio(a, b) / 100.0
    return difflib.SequenceMatcher(None, a, b).ratio()

def build_artist_credit_string(artist_credit: list[Any]) -> str:
    parts: list[str] = []
    for credit in artist_credit or []:
        if isinstance(credit, dict):
            parts.append(str(credit.get("name") or ""))
            parts.append(str(credit.get("joinphrase") or ""))
        else:
            parts.append(str(credit))
    return "".join(parts).strip()

def credit_artist_mbid(artist_credit: Any) -> str | None:
    for credit in artist_credit or []:
        if isinstance(credit, dict):
            artist = credit.get("artist")
            if isinstance(artist, dict) and artist.get("id"):
                return str(artist["id"])
    return None

def remix_of_recording_id(recording: Any) -> str:
    for relation in (recording or {}).get("relations") or []:
        if not isinstance(relation, dict):
            continue
        if str(relation.get("type") or "").casefold() != "remix of":
            continue
        target = relation.get("recording") or {}
        if isinstance(target, dict) and target.get("id"):
            return str(target["id"])
    return ""


def remixers_of_recording(recording: Any) -> list[str]:
    names: list[str] = []
    for relation in (recording or {}).get("relations") or []:
        if not isinstance(relation, dict):
            continue
        if str(relation.get("type") or "").casefold() != "remixer":
            continue
        artist = relation.get("artist") or {}
        if isinstance(artist, dict) and artist.get("name"):
            names.append(str(artist["name"]))
    return list(dict.fromkeys(names))


def primary_album_artist(artist_credit: list[Any] | str) -> str:
    if isinstance(artist_credit, list) and artist_credit:
        first = artist_credit[0]
        if isinstance(first, dict):
            return str(first.get("name") or "").strip()
        return str(first or "").strip()
    if isinstance(artist_credit, str):
        return artist_credit.strip()
    return ""

def calculate_match_score(
    mb_title: str,
    mb_artist_credit: list[Any] | str,
    local_album: str,
    local_artist: str,
) -> float:
    title_score = _similarity(Normalize_string(local_album), Normalize_string(mb_title))
    artist_score = _similarity(
        Normalize_string(local_artist),
        Normalize_string(primary_album_artist(mb_artist_credit)),
    )
    return (title_score * 0.6) + (artist_score * 0.4)

def _parse_secondary_types(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        return [str(part).strip() for part in raw if str(part).strip()]
    return []

def _compose_album_type(primary_type: str, secondary_types: list[str]) -> str:
    primary = str(primary_type or "album").strip().casefold() or "album"
    meaningful = {
        "compilation", "live", "remix", "soundtrack", "spokenword",
        "demo", "dj-mix", "mixtape", "interview", "audiobook", "ep",
    }
    secondary = next(
        (
            str(value).casefold()
            for value in secondary_types or []
            if str(value).casefold() in meaningful
        ),
        "",
    )
    return f"{primary}+{secondary}" if secondary else primary

def _release_group_primary_type(group: Any) -> str:
    if not isinstance(group, dict):
        return ""
    return str(
        group.get("primary-type")
        or group.get("primary_type")
        or group.get("type")
        or ""
    ).casefold()


def release_group_statuses(group: Any) -> list[str]:
    """Statuses carried by a release-group payload's nested releases."""
    if not isinstance(group, dict):
        return []
    releases = group.get("releases") or []
    statuses: list[str] = []
    for release in releases:
        if not isinstance(release, dict):
            continue
        status = str(release.get("status") or "").strip().casefold()
        if status:
            statuses.append(status)
    return statuses


def release_group_is_promotion_only(group: Any) -> bool:
    """True when every release in this group is a Promotion release.

    MusicBrainz's "official release groups" discography filter hides groups
    whose releases are all Promotion; these are still valid singles for single
    detection, but only at medium confidence (same cap as Discogs promos).
    """
    statuses = release_group_statuses(group)
    return bool(statuses) and all(status == "promotion" for status in statuses)

def _country_area_name(area: Any) -> str:
    if not isinstance(area, dict):
        return ""
    name = str(area.get("name") or "").strip()
    if not name:
        return ""
    area_type = str(area.get("type") or "").strip().casefold()
    has_country_iso = bool(area.get("iso-3166-1-codes") or area.get("iso_3166_1_codes"))
    if area_type != "country" and not has_country_iso:
        return ""
    return name

def _artist_country_name(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("area", "begin-area", "beginArea"):
        name = _country_area_name(data.get(key))
        if name:
            return name
    return ""

def _artist_lookup_candidates(artist: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for candidate in (artist or "", Strip_featured_artist(artist or "")):
        key = str(candidate or "").casefold().strip()
        if key and key not in seen:
            result.append(str(candidate).strip())
            seen.add(key)
    return result

def _normalise_artist_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()

def _mb_artist_credit_name(artist_credit: list[Any] | str) -> str:
    return primary_album_artist(artist_credit)

def _cover_art_url(release_group_id: str = "", release_id: str = "") -> str:
    if release_group_id:
        return f"https://coverartarchive.org/release-group/{release_group_id}/front-250"
    if release_id:
        return f"https://coverartarchive.org/release/{release_id}/front-250"
    return ""

def _first_isrc(recording: dict[str, Any]) -> str | None:
    from helpers.normalization_service import normalize_isrc
    for raw in recording.get("isrcs") or recording.get("isrc-list") or []:
        value = normalize_isrc(raw)
        if value:
            return value
    return normalize_isrc(recording.get("isrc")) or None

def _recording_matches_album(recording: dict[str, Any], album: str) -> bool:
    album_val = str(album or "").strip().casefold()
    if not album_val or not recording:
        return False
    for release in recording.get("releases") or []:
        if not isinstance(release, dict):
            continue
        release_group = release.get("release-group") or {}
        candidates = (
            release.get("title") or "",
            release_group.get("title") if isinstance(release_group, dict) else "",
        )
        if any(value and _similarity(str(value), album_val) >= 0.6 for value in candidates):
            return True
    return False

def _release_track_count(release: Any) -> int:
    if not isinstance(release, dict):
        return 0
    direct = _as_int(release.get("track-count"), 0)
    if direct > 0:
        return direct
    return sum(
        _as_int(medium.get("track-count"), 0)
        for medium in release.get("media") or []
        if isinstance(medium, dict)
    )

_NON_STUDIO_SECONDARY_TYPES = frozenset({
    "live", "compilation", "remix", "soundtrack", "spokenword", "demo",
    "dj-mix", "mixtape", "interview", "audiobook",
})

_ALBUM_IDENTITY_MATCH_FLOOR = 0.6

def _release_group_title_of(release: Any) -> str:
    if not isinstance(release, dict):
        return ""
    group = release.get("release-group") or {}
    if not isinstance(group, dict):
        return ""
    return str(group.get("title") or "").strip()

def _release_group_primary_type_of(release: Any) -> str:
    if not isinstance(release, dict):
        return ""
    group = release.get("release-group") or {}
    if not isinstance(group, dict):
        return ""
    return str(group.get("primary-type") or group.get("primary_type") or "").strip().casefold()

def _release_group_secondary_types_of(release: Any) -> list[str]:
    if not isinstance(release, dict):
        return []
    group = release.get("release-group") or {}
    if not isinstance(group, dict):
        return []
    return _parse_secondary_types(group.get("secondary-types") or group.get("secondary_types"))

def _release_album_identity(release: Any) -> str:
    return _release_group_title_of(release) or str(
        (release.get("title") if isinstance(release, dict) else "") or ""
    ).strip()

def _edition_title_matches(release_title: str, album_name: str) -> bool:
    if not release_title or not album_name:
        return False
    if not Extract_edition_annotation(album_name):
        return False
    if not Edition_annotations_compatible(release_title, album_name):
        return False
    return _similarity(release_title, album_name) >= 0.9

def _release_disc_count(release: Any) -> int:
    """How many media this release has, or 0 when MusicBrainz did not say.

    ``0`` means UNKNOWN, not "zero discs" — a caller must not treat it as a
    one-disc release. Three spellings are accepted because the information
    arrives differently depending on the endpoint that fetched the release.
    """
    if not isinstance(release, dict):
        return 0
    media = release.get("media")
    if isinstance(media, list) and media:
        return len(media)
    for key in ("medium-count", "medium_count", "disc_count", "disc-count"):
        value = _as_int(release.get(key), 0)
        if value > 0:
            return value
    return 0


def _release_language(release: Any) -> str:
    """The release's text-representation language code (``eng``, ``jpn`` …)."""
    if not isinstance(release, dict):
        return ""
    text_rep = release.get("text-representation")
    if isinstance(text_rep, dict):
        language = str(text_rep.get("language") or "").strip().lower()
        if language:
            return language
    return str(release.get("language") or "").strip().lower()


def _language_preference(release: Any) -> int:
    """Tie-break rank: 0 = English, 1 = unknown, 2 = another language.

    Only a tie-break — never outranks a tracklist match. An unknown language
    sits between the two so a missing field cannot beat a known English release
    nor be penalised against a foreign one.
    """
    language = _release_language(release)
    if language in ("eng", "en", "english"):
        return 0
    if not language:
        return 1
    return 2


def _disc_preference(release: Any) -> tuple[int, int]:
    """Sort key preferring a SINGLE-disc release over a multi-disc one.

    ``(0, n)`` single disc · ``(1, 0)`` unknown · ``(2, n)`` multi-disc

    ⚠️ WHY THIS EXISTS. ``_select_primary_release`` had NO disc awareness at
    all: among releases that matched the album, it took the EARLIEST date. A
    2-disc reissue therefore beat a 1-disc digital edition of the same album
    with the same tracklist whenever the reissue was dated earlier — the
    reported "a multi-disk album is still being selected over a digital
    release with the same number of tracks but only single disk".

    The scan wants the single-disc edition: the multi-disc one usually splits
    one album across media, and its disc numbers mean nothing for a single
    folder. ``get_musicbrainz_best_release`` already scores this way (+100 for
    one disc), so the two paths disagreed about identical data.

    Unknown sorts BETWEEN the two rather than above either: a missing disc
    count is not evidence for a preference, so it must not silently outrank a
    known single-disc edition.
    """
    count = _release_disc_count(release)
    if count == 1:
        return (0, count)
    if count > 1:
        return (2, count)
    return (1, 0)


def _select_primary_release(releases: Any, album_name: str | None) -> dict[str, Any]:
    candidates = [r for r in (releases or []) if isinstance(r, dict)]
    if not candidates:
        return {}

    anchor = str(album_name or "").strip()

    if len(candidates) == 1:
        return candidates[0]

    def _sort_key(release: dict[str, Any]) -> tuple[Any, ...]:
        # ⚠️ DISC PREFERENCE COMES FIRST, THEN THE DATE.
        #
        # Ties on the album identity are exactly where the editions differ, and
        # "earliest date" is what picked the 2-disc reissue. When the disc count
        # is unknown both sides share (1, 0), so the date ordering below is
        # unchanged — this can only separate releases that actually differ.
        return (
            *_disc_preference(release),
            # English before unknown before other languages — a tie-break after
            # the disc preference, before the earliest-date rule.
            _language_preference(release),
            str(release.get("date") or "9999"),
            str(release.get("id") or ""),
        )

    if anchor:
        edition_matches = [
            r for r in candidates
            if _edition_title_matches(str(r.get("title") or ""), anchor)
        ]
        if edition_matches:
            return min(edition_matches, key=_sort_key)

    if anchor:
        matching = [
            r for r in candidates
            if _release_album_identity(r)
            and _similarity(_release_album_identity(r), anchor) >= _ALBUM_IDENTITY_MATCH_FLOOR
        ]
        if matching:
            return min(matching, key=_sort_key)

    def _is_studio(release: dict[str, Any]) -> bool:
        primary = _release_group_primary_type_of(release)
        if primary not in ("", "album"):
            return False
        return not any(
            str(secondary).strip().casefold() in _NON_STUDIO_SECONDARY_TYPES
            for secondary in _release_group_secondary_types_of(release)
        )

    studio = [r for r in candidates if _is_studio(r)]
    if studio:
        studio.sort(
            key=lambda r: (
                0 if _release_group_title_of(r) else 1,
                *_sort_key(r),
            )
        )
        return studio[0]

    return min(candidates, key=_sort_key)

def _recording_live_affinity(recording: Any) -> bool | None:
    if not isinstance(recording, dict):
        return None
    releases = [r for r in (recording.get("releases") or []) if isinstance(r, dict)]
    if not releases:
        return None
    for release in releases:
        secondary = {
            str(s).strip().casefold()
            for s in _release_group_secondary_types_of(release)
        }
        if "live" in secondary:
            return True
    return False


#: Title tokens that identify a remix rather than the original recording.
_REMIX_TITLE_TOKENS = frozenset({"remix", "remixed", "re-mix", "re-mixed", "mix"})


def _recording_canonical_rank(recording: Any) -> int:
    """Prefer a recording that appears on a normal studio release.

    The manual track picker already ranks studio releases above compilation
    appearances. The scan's search used the raw MusicBrainz order, so a
    compilation-only recording with the same title and length could win over
    the canonical recording. 2 = studio non-compilation, 1 = studio, 0 = only
    compilation/live/video evidence or no releases.
    """
    if not isinstance(recording, dict):
        return 0
    releases = [r for r in (recording.get("releases") or []) if isinstance(r, dict)]
    if not releases:
        return 0
    studio_primary = {"album", "single", "ep", "other"}
    best = 0
    for release in releases:
        primary = _release_group_primary_type_of(release)
        secondary = {
            str(s).strip().casefold()
            for s in _release_group_secondary_types_of(release)
        }
        if primary not in studio_primary:
            continue
        best = max(best, 1)
        if not secondary & {"compilation", "live", "remix", "soundtrack", "video"}:
            best = 2
    return best


def _recording_remix_affinity(recording: Any) -> bool | None:
    """Is this search candidate a REMIX recording, an original, or unknown?

    ``None`` means "no evidence either way" — a candidate with no releases and
    an unannotated title must not vote, exactly like a blank live affinity.

    Evidence, strongest first:
    * the recording's own title carries a remix/mix token;
    * one of its releases belongs to a release group whose MusicBrainz
      secondary type is ``remix`` (the normal way a remix album is tagged).
    """
    if not isinstance(recording, dict):
        return None

    title = str(recording.get("title") or "")
    try:
        _base, versions = Extract_version_info(title)
        if versions & _REMIX_TITLE_TOKENS:
            return True
    except Exception:
        pass

    releases = [r for r in (recording.get("releases") or []) if isinstance(r, dict)]
    if not releases:
        return None
    for release in releases:
        secondary = {
            str(s).strip().casefold()
            for s in _release_group_secondary_types_of(release)
        }
        if "remix" in secondary:
            return True
    return False

def _client_available(client: Any) -> bool:
    checker = getattr(client, "is_available", None)
    if not callable(checker):
        return True
    try:
        return bool(checker())
    except Exception:
        return True


_SHARED_MB_CLIENT: MusicBrainzHttpClient | None = None
_service: "MusicBrainzService | None" = None
_shared_mb_service: "MusicBrainzService | None" = None

def get_shared_mb_client() -> MusicBrainzHttpClient:
    global _SHARED_MB_CLIENT
    if _SHARED_MB_CLIENT is not None:
        return _SHARED_MB_CLIENT
    with _INIT_LOCK:
        if _SHARED_MB_CLIENT is None:
            try:
                _SHARED_MB_CLIENT = MusicBrainzHttpClient(enabled=True)
            except Exception:
                raise
    return _SHARED_MB_CLIENT


_BEST_RELEASE_LOCK = threading.Lock()
_BEST_RELEASE_CACHE: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_BEST_RELEASE_CACHE_MAX = 500

#: Negative results for the release-group text search, keyed on
#: ``artist|album`` (casefolded, as used in the query).
#:
#: ⭐⭐ A CONFIRMED "NO MATCH" IS THE MOST EXPENSIVE THING TO KEEP RE-ASKING.
#:
#: ``search_releasegroup_matches`` runs the single most costly MusicBrainz call
#: in the scan — a Lucene release-group query, and when the exact form returns
#: nothing it pays for a SECOND, looser query too. For a custom album (a bootleg,
#: a local tape rip, a self-made compilation) neither will ever match, so every
#: scan re-spends two requests, each claiming a slot from the shared 1-req/s
#: budget that all four workers and the queue worker divide between them.
#:
#: ⚠️ ONLY A SUCCESSFUL SEARCH MAY POPULATE THIS — NEVER A FAILURE.
#:
#: The distinction is the whole correctness of the thing. "MusicBrainz has no
#: release group for this artist/album" is a fact that stays true; "the request
#: timed out / the breaker was open / we got a 503" is a TRANSIENT condition that
#: must not be remembered, or one bad minute would permanently blind the scan to
#: an album that MusicBrainz knows perfectly well. Both end up as ``[]`` from
#: ``search_releasegroup_matches``, so the decision has to be made at the call
#: site where the failure is still visible.
#:
#: Bounded and time-limited:
#:   * ``_RELEASE_GROUP_MISS_CACHE_MAX`` entries, LRU — a large library has many
#:     unmatched albums and this must not grow with it;
#:   * ``_RELEASE_GROUP_MISS_TTL_SECONDS`` — a custom album that later gets added
#:     to MusicBrainz is picked up on the next scan after the window, and
#:     ``clear_release_caches()`` drops the lot immediately.
_RELEASE_GROUP_MISS_LOCK = threading.Lock()
_RELEASE_GROUP_MISS_CACHE: "OrderedDict[str, float]" = OrderedDict()
_RELEASE_GROUP_MISS_CACHE_MAX = 1000
_RELEASE_GROUP_MISS_TTL_SECONDS = 6 * 60 * 60  # six hours

#: ⭐ POSITIVE RESULTS ARE CACHED TOO — ONLY MISSES USED TO BE.
#:
#: ``search_releasegroup_matches`` is the most expensive scan call, and a
#: remembered miss saved nothing for the albums that DID match: every rescan
#: re-ran the exact and fallback Lucene queries for them. The hit cache is keyed
#: by ``artist|album|limit`` (a smaller limit is a different answer) and holds
#: the scored candidates for the same window. ``force_refresh`` bypasses it, as
#: it bypasses the miss cache.
_RELEASE_GROUP_HIT_LOCK = threading.Lock()
_RELEASE_GROUP_HIT_CACHE: "OrderedDict[str, tuple[float, list[dict[str, Any]]]]" = OrderedDict()
_RELEASE_GROUP_HIT_CACHE_MAX = 1000
_RELEASE_GROUP_HIT_TTL_SECONDS = 6 * 60 * 60  # six hours


def _release_group_hit_key(
    artist: str, album: str, limit: int, context_key: str = ""
) -> str:
    base = (
        f"{str(artist or '').casefold().strip()}|"
        f"{str(album or '').casefold().strip()}|{int(limit)}"
    )
    return f"{base}|{context_key}" if context_key else base


def _release_group_hit_get(
    artist: str, album: str, limit: int, context_key: str = ""
) -> list[dict[str, Any]] | None:
    key = _release_group_hit_key(artist, album, limit, context_key)
    if not key.strip("|"):
        return None
    now = time.monotonic()
    with _RELEASE_GROUP_HIT_LOCK:
        entry = _RELEASE_GROUP_HIT_CACHE.get(key)
        if entry is None:
            return None
        recorded, payload = entry
        if (now - recorded) >= _RELEASE_GROUP_HIT_TTL_SECONDS:
            _RELEASE_GROUP_HIT_CACHE.pop(key, None)
            return None
        _RELEASE_GROUP_HIT_CACHE.move_to_end(key)
    return [dict(item) for item in payload]


def _release_group_hit_remember(
    artist: str,
    album: str,
    limit: int,
    matches: list[dict[str, Any]],
    context_key: str = "",
) -> None:
    if not matches:
        return
    key = _release_group_hit_key(artist, album, limit, context_key)
    if not key.strip("|"):
        return
    with _RELEASE_GROUP_HIT_LOCK:
        _RELEASE_GROUP_HIT_CACHE[key] = (time.monotonic(), [dict(m) for m in matches])
        _RELEASE_GROUP_HIT_CACHE.move_to_end(key)
        while len(_RELEASE_GROUP_HIT_CACHE) > _RELEASE_GROUP_HIT_CACHE_MAX:
            _RELEASE_GROUP_HIT_CACHE.popitem(last=False)


def _release_group_miss_key(artist: str, album: str) -> str:
    return f"{str(artist or '').casefold().strip()}|{str(album or '').casefold().strip()}"


def _release_group_miss_is_cached(artist: str, album: str) -> bool:
    """True when we have recently CONFIRMED MusicBrainz has no match for this."""
    key = _release_group_miss_key(artist, album)
    if not key.strip("|"):
        return False
    now = time.monotonic()
    with _RELEASE_GROUP_MISS_LOCK:
        recorded = _RELEASE_GROUP_MISS_CACHE.get(key)
        if recorded is None:
            return False
        if (now - recorded) >= _RELEASE_GROUP_MISS_TTL_SECONDS:
            _RELEASE_GROUP_MISS_CACHE.pop(key, None)
            return False
        _RELEASE_GROUP_MISS_CACHE.move_to_end(key)
        return True


def _release_group_miss_remember(artist: str, album: str) -> None:
    key = _release_group_miss_key(artist, album)
    if not key.strip("|"):
        return
    with _RELEASE_GROUP_MISS_LOCK:
        _RELEASE_GROUP_MISS_CACHE[key] = time.monotonic()
        _RELEASE_GROUP_MISS_CACHE.move_to_end(key)
        while len(_RELEASE_GROUP_MISS_CACHE) > _RELEASE_GROUP_MISS_CACHE_MAX:
            _RELEASE_GROUP_MISS_CACHE.popitem(last=False)


def _release_group_miss_forget(artist: str, album: str) -> None:
    """Drop a remembered miss — called when a match IS found, so a stale
    negative can never shadow a real answer."""
    key = _release_group_miss_key(artist, album)
    with _RELEASE_GROUP_MISS_LOCK:
        _RELEASE_GROUP_MISS_CACHE.pop(key, None)


_BEST_RELEASE_CACHE_TTL_SECONDS = 6 * 60 * 60


def _best_release_cache_get(key: str) -> dict[str, Any] | None:
    now = time.monotonic()
    with _BEST_RELEASE_LOCK:
        if key not in _BEST_RELEASE_CACHE:
            return None
        value = _BEST_RELEASE_CACHE[key]
        cached_at = float(value.get("_cached_at") or 0.0)
        if cached_at and (now - cached_at) >= _BEST_RELEASE_CACHE_TTL_SECONDS:
            _BEST_RELEASE_CACHE.pop(key, None)
            return None
        _BEST_RELEASE_CACHE.move_to_end(key)
        result = dict(value)
        result.pop("_cached_at", None)
        return result

def _best_release_cache_set(key: str, value: dict[str, Any]) -> None:
    stored = dict(value)
    stored["_cached_at"] = time.monotonic()
    with _BEST_RELEASE_LOCK:
        _BEST_RELEASE_CACHE[key] = stored
        _BEST_RELEASE_CACHE.move_to_end(key)
        while len(_BEST_RELEASE_CACHE) > _BEST_RELEASE_CACHE_MAX:
            _BEST_RELEASE_CACHE.popitem(last=False)

def clear_release_caches() -> None:
    with _BEST_RELEASE_LOCK:
        _BEST_RELEASE_CACHE.clear()
    with _RELEASE_GROUP_MISS_LOCK:
        _RELEASE_GROUP_MISS_CACHE.clear()
    with _RELEASE_GROUP_HIT_LOCK:
        _RELEASE_GROUP_HIT_CACHE.clear()


class _BoundedDict(dict):
    """A dict that evicts least-recently-used keys past a size cap.

    ⚠️ THESE THREE CACHES WERE UNBOUNDED. ``_artist_singles_cache``,
    ``_album_year_cache`` and ``_single_result_cache`` grow by library size —
    one entry per distinct artist, album or title — and nothing ever clears them
    between scans. On a large library they accumulate for the life of the web
    process. Growth was proportional rather than runaway, so this was a memory
    leak rather than an outage, but it has no upper bound.

    Behaves exactly like the ``dict`` it replaces (``in``, ``[]``, ``[]=``), so
    no call site changes; only the eviction is new.
    """

    __slots__ = ("_cap",)

    def __init__(self, cap: int = 20000) -> None:
        super().__init__()
        self._cap = max(1, int(cap))

    def __setitem__(self, key: Any, value: Any) -> None:
        if key in self:
            super().__delitem__(key)
        super().__setitem__(key, value)
        while len(self) > self._cap:
            try:
                super().__delitem__(next(iter(self)))
            except (StopIteration, KeyError):
                break

    def __getitem__(self, key: Any) -> Any:
        value = super().__getitem__(key)
        # Promote on read so a hot key is not the next evicted.
        super().__delitem__(key)
        super().__setitem__(key, value)
        return value


class MusicBrainzService:
    def __init__(
        self,
        http_client: MusicBrainzHttpClient | None = None,
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self.http = http_client or MusicBrainzHttpClient(enabled=enabled)
        # ⚠️ BOUNDED. These three grow by library size (one entry per artist /
        # album / title) and nothing clears them between scans, so on a large
        # library they accumulated for the life of the process. See _BoundedDict.
        self._artist_singles_cache: "dict[str, list[dict[str, Any]]]" = _BoundedDict()
        self._album_year_cache: "dict[str, int | None]" = _BoundedDict()
        self._single_result_cache: "dict[str, bool]" = _BoundedDict()
        self._single_promo_cache: "dict[str, bool]" = _BoundedDict()
        self._known_mbid_transient_until: "dict[str, float]" = _BoundedDict()
        self._mem_lock = threading.Lock()
        self._cache_dirty = False
        self._cache_last_save = time.monotonic()
        self._mbid_cache: "OrderedDict[str, Any]" = OrderedDict()
        self._missing_release_group_warned = False
        # ⚠️ ONLY a service that owns its own client may use the ON-DISK cache.
        #
        # The file is production state. A service built WITH an injected client
        # is a test double (every integration test does this), and restoring
        # production entries into it made lookups answer from unrelated real
        # world data — three tests in ``test_album_title_and_version_matching``
        # and four in ``test_known_mbid_skips_recording_search`` failed exactly
        # that way. An injected client therefore starts with an empty cache.
        self._cache_loaded = http_client is not None
        atexit.register(self.flush_cache)

    def flush_cache(self) -> None:
        self._maybe_flush_cache(force=True)

    def _ensure_cache_loaded(self) -> None:
        """Restore the persisted MBID cache the first time it is consulted.

        ⚠️ LAZY, NOT IN ``__init__``. The restore is what makes the 30-day
        positive TTL real across restarts (see ``_load_cache``), but doing it in
        the constructor charged every lookup-less instance a file read. It is
        deferred to the first lookup and skipped entirely for a service with an
        injected client (see ``__init__``).
        """
        if self._cache_loaded:
            return
        with self._mem_lock:
            if self._cache_loaded:
                return
            self._cache_loaded = True
        self._load_cache()

    def _load_cache(self) -> None:
        """Restore the persisted recording-MBID cache from disk.

        ⚠️ THIS IS THE OTHER HALF OF ``_maybe_flush_cache`` AND IT WAS MISSING.

        The cache was written to ``mbid_cache.json`` every 30 seconds and on
        exit, with a 30-day positive TTL and a 7-day negative TTL — and nothing
        ever read the file back. ``self._mbid_cache`` started empty in every new
        process, so after a restart EVERY track re-paid a rate-limited
        MusicBrainz recording search, which is the single most expensive call in
        the scan (1 req/s). A full rescan of a 5000-track library therefore
        spent ~80 minutes in the search that the file already contained.

        Entries whose timestamps are already past their TTL are dropped on load
        rather than kept and re-checked later, so the map cannot grow across
        restarts. A corrupt or truncated file is ignored outright — the cache is
        an optimisation, never a source of truth.

        The parsed file is read ONCE per process and shared: ``_get_service()``
        and ``get_shared_mb_service()`` each build an instance, and reading the
        file twice would double the startup cost while both maps then raced to
        overwrite each other's contents on the next flush.
        """
        entries = _load_cache_file_once()
        if not entries:
            return

        now = time.time()
        loaded = 0
        with self._mem_lock:
            for key, value in entries.items():
                if not isinstance(value, (list, tuple)) or len(value) < 2:
                    continue
                try:
                    mbid = str(value[0] or "")
                    score = float(value[1] or 0)
                    cached_at = float(value[2]) if len(value) >= 3 else now
                except (TypeError, ValueError):
                    continue
                # Apply the same TTLs the live lookup uses, so an expired entry
                # does not sit in memory looking fresh.
                ttl = _MBID_CACHE_TTL_SECONDS if mbid else _MBID_NEGATIVE_TTL_SECONDS
                if now - cached_at >= ttl:
                    continue
                self._mbid_cache[key] = [mbid, score, cached_at]
                loaded += 1
                if len(self._mbid_cache) > _MBID_CACHE_MAX_SIZE:
                    self._mbid_cache.popitem(last=False)
        if loaded:
            Logger.debug("MBID cache restored from disk", entries=loaded, path=CACHE_FILE)

    @staticmethod
    def _cache_key(
        title: str,
        artist: str,
        is_live: bool = False,
        annotation: str | None = None,
        is_remix: bool = False,
        length_bucket: int | None = None,
        limit: int = 15,
    ) -> str:
        base = f"{artist.casefold().strip()}::{title.casefold().strip()}"
        if is_live:
            base = f"{base}::live"
        if is_remix:
            base = f"{base}::remix"
        if annotation:
            base = f"{base}::{annotation}"
        if length_bucket is not None:
            base = f"{base}::len{length_bucket}"
        # The search WINDOW is part of the answer: a result chosen from the
        # first 5 candidates cannot stand for one chosen from 15 after the
        # canonical-recording rank was added. Including it also retires stale
        # pre-fix cache entries once, so a wrongly bound compilation recording
        # is re-resolved on the next scan instead of surviving for 30 days.
        base = f"{base}::limit{int(limit)}"
        return base

    def get_suggested_mbid(self, title: str, artist: str, limit: int = 15, **kwargs: Any) -> tuple[str, float]:
        is_live_release = bool(kwargs.get("is_live_release"))
        is_remix_release = bool(kwargs.get("is_remix_release"))
        if not is_remix_release:
            # A title that NAMES a remix is proof on its own. Callers such as
            # ``get_genres`` pass no album context, and without this they would
            # penalise the very remix recording the title points at.
            try:
                _base_title, _variants = Extract_version_info(title)
                is_remix_release = bool(_variants & _REMIX_TITLE_TOKENS)
            except Exception:
                pass
        edition_annotation = str(kwargs.get("edition_annotation") or "").strip() or None
        on_miss = kwargs.get("on_miss")
        try:
            duration_seconds = float(kwargs.get("duration_seconds") or 0) or None
        except (TypeError, ValueError):
            duration_seconds = None
        length_bucket = (
            int(round(duration_seconds / 5.0) * 5) if duration_seconds else None
        )
        context = {
            "artist": artist,
            "track": title,
            "limit": limit,
            "is_live_release": is_live_release,
            "is_remix_release": is_remix_release,
            "edition_annotation": edition_annotation,
        }
        if not self.enabled or not title or not artist:
            return "", 0.0
        # First real use: bring the persisted cache in (see the method note).
        self._ensure_cache_loaded()

        cache_key = self._cache_key(
            title,
            artist,
            is_live=is_live_release,
            annotation=edition_annotation,
            is_remix=is_remix_release,
            length_bucket=length_bucket,
            limit=limit,
        )
        now = time.time()
        with self._mem_lock:
            cached = self._mbid_cache.get(cache_key)
            if isinstance(cached, (list, tuple)) and len(cached) >= 2:
                mbid = str(cached[0] or "")
                score = float(cached[1] or 0)
                cached_at = float(cached[2]) if len(cached) >= 3 else None
                if mbid and (cached_at is None or now - cached_at < _MBID_CACHE_TTL_SECONDS):
                    self._mbid_cache.move_to_end(cache_key)
                    return mbid, round(score, 3)
                if (
                    not mbid
                    and cached_at is not None
                    and now - cached_at < _MBID_NEGATIVE_TTL_SECONDS
                ):
                    self._mbid_cache.move_to_end(cache_key)
                    try:
                        if callable(on_miss):
                            on_miss()
                    except Exception:
                        pass
                    return "", 0.0

        query_title = Normalize_title_for_lucene_query(Strip_search_keywords(title))
        query = (
            f'recording:"{Escape_lucene_special_chars(query_title)}" '
            f'AND artist:"{Escape_lucene_special_chars(artist)}"'
        )
        # Snapshot the breaker's drop counter so an EMPTY result caused by a
        # provider outage cannot be mistaken for a confirmed miss below.
        _drops_before = circuit_drop_count()
        try:
            recordings = _call_with_heartbeat(
                "recording.search",
                self.http.search_recordings,
                query,
                # The ranking only inspects the top candidates, while the wire
                # payload repeats releases+release-groups for every result.
                limit=min(int(limit), _MBID_SEARCH_PAGE_LIMIT),
                inc="releases+release-groups",
                log_context=context,
            ) or []
            best_mbid, best_score = "", 0.0
            best_rank: tuple[int, int, int, int, int, float] | None = None
            normalized_title = Normalize_title_for_mbid_match(title)
            track_annotation = Extract_edition_annotation(title)
            album_annotation = edition_annotation if track_annotation is None else None
            try:
                _requested_core = Normalize_core_title(title)
                _requested_variants = Extract_version_info(title)[1]
            except Exception:
                _requested_core = ""
                _requested_variants = set()
            
            for recording in recordings:
                if not isinstance(recording, dict):
                    continue
                # A music-video recording is not the audio track. It has no LB
                # audience (the reported Placebo "Every You Every Me" MBID) and
                # must never win a recording search for an audio row.
                if bool(recording.get("video")):
                    continue
                candidate_title = str(recording.get("title") or "")
                candidate_annotation = Extract_edition_annotation(candidate_title)
                annotation_ok = bool(album_annotation) and candidate_annotation == album_annotation
                if not annotation_ok and not Edition_annotations_compatible(title, candidate_title):
                    continue
                score = _mbid_similarity(
                    normalized_title,
                    Normalize_title_for_mbid_match(candidate_title),
                )
                if score <= 0:
                    continue

                _affinity = _recording_live_affinity(recording)
                if _affinity is None:
                    _live_rank = 1
                else:
                    _live_rank = 2 if _affinity == is_live_release else 0

                # ⭐ A remix album must match its REMIX recordings, not the
                # original song. Without this, a track on "New Old Songs"
                # (Limp Bizkit's remix collection) matched the studio original
                # whenever the local title carried only a remixer's name:
                # the live/annotation/score ranking had no remix preference,
                # and the original often won on title similarity.
                _remix_affinity = _recording_remix_affinity(recording)
                if _remix_affinity is None:
                    _remix_rank = 1
                else:
                    _remix_rank = 2 if _remix_affinity == is_remix_release else 0

                # Title/version intent: a candidate with extra words or an
                # unrequested live/remix marker must not outrank the plain
                # studio recording just because its title is similar.
                try:
                    _candidate_core = Normalize_core_title(candidate_title)
                    _candidate_variants = Extract_version_info(candidate_title)[1]
                except Exception:
                    _candidate_core = ""
                    _candidate_variants = set()
                _unrequested_variants = (
                    set(_candidate_variants) - set(_requested_variants)
                )
                _title_rank = int(
                    (
                        not _requested_core
                        or not _candidate_core
                        or _candidate_core == _requested_core
                    )
                    and not _unrequested_variants
                )

                # Length is a strong identity signal when the album batch did
                # not already supply a position-verified recording.
                _length_rank = 1
                if duration_seconds and recording.get("length"):
                    try:
                        _recording_seconds = float(recording.get("length")) / 1000.0
                        _length_rank = (
                            2
                            if abs(_recording_seconds - float(duration_seconds)) <= 5.0
                            else 0
                        )
                    except (TypeError, ValueError):
                        _length_rank = 1

                _rank = (
                    _live_rank,
                    _remix_rank,
                    1 if annotation_ok else 0,
                    _title_rank,
                    _length_rank,
                    _recording_canonical_rank(recording),
                    score,
                )

                if best_rank is None or _rank > best_rank:
                    best_rank = _rank
                    best_mbid = str(recording.get("id") or "")
                    best_score = score

            if best_mbid and best_score >= _MBID_CACHE_SIMILARITY_FLOOR:
                self._record_mbid(cache_key, best_mbid, round(best_score, 3))
            else:
                # ⚠️ DID THE SEARCH ACTUALLY RUN? When the circuit breaker is
                # open, ``search_recordings`` returns ``[]`` without ever
                # reaching MusicBrainz. Recording that as a negative cache
                # entry and calling ``on_miss`` makes the caller stamp a
                # durable ``recording_mbid_checked_at`` miss, so the album is
                # treated as complete (or, worse, is forced through the pipeline
                # again) while the recording was never searched. The stamp is
                # only honest when a request actually happened: compare the
                # breaker's drop counter across the search.
                _drops_after = circuit_drop_count()
                if _drops_after > _drops_before:
                    Logger.info(
                        "MusicBrainz search dropped during a provider outage "
                        "— not recording a miss",
                        artist=artist,
                        track=title,
                        dropped=_drops_after - _drops_before,
                    )
                    return "", 0.0
                self._record_mbid(cache_key, "", 0.0)
                try:
                    if callable(on_miss):
                        on_miss()
                except Exception:
                    pass
            self._maybe_flush_cache()
            return best_mbid, round(best_score, 3)
        except Exception:
            return "", 0.0

    def _known_mbid_backoff_active(self, mbid: str) -> bool:
        if not mbid:
            return False
        with self._mem_lock:
            return float(self._known_mbid_transient_until.get(mbid, 0.0)) > time.monotonic()

    def _remember_known_mbid_transient_failure(self, mbid: str) -> None:
        if not mbid:
            return
        with self._mem_lock:
            self._known_mbid_transient_until[mbid] = (
                time.monotonic() + _KNOWN_MBID_TRANSIENT_BACKOFF_SECONDS
            )

    def lookup_recording_metadata(
        self,
        title: str,
        artist: str,
        *,
        album: str | None = None,
        is_live_release: bool = False,
        is_remix_release: bool = False,
        edition_annotation: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        context = {
            "title": title,
            "artist": artist,
            "album": album,
            "is_live_release": bool(is_live_release),
            "is_remix_release": bool(is_remix_release),
            "edition_annotation": edition_annotation,
        }
        if not title or not artist:
            return {}
        on_miss = kwargs.get("on_miss")
        duration_seconds = kwargs.get("duration_seconds")
        _known_mbid = str(kwargs.get("mbid") or "").strip()
        if _known_mbid and self._known_mbid_backoff_active(_known_mbid):
            Logger.debug(
                "Saved recording lookup skipped during transient backoff",
                mbid=_known_mbid,
                **context,
            )
            return {}
        try:
            if _known_mbid:
                mbid, confidence = _known_mbid, 1.0
            else:
                mbid, confidence = self.get_suggested_mbid(
                    title,
                    artist,
                    is_live_release=is_live_release,
                    is_remix_release=is_remix_release,
                    edition_annotation=edition_annotation,
                    duration_seconds=duration_seconds,
                    on_miss=on_miss,
                )
            if not mbid:
                return {}
            try:
                from api_clients.musicbrainz_http import clear_last_lookup_outcome

                clear_last_lookup_outcome()
            except Exception:
                pass
            recording = _call_with_heartbeat(
                "recording.get",
                self.http.get_recording,
                mbid,
                inc="artist-credits+releases+release-groups+work-rels+work-level-rels+artist-rels+genres",
                log_context={**context, "mbid": mbid},
            )
            if not recording:
                if _known_mbid:
                    # A KNOWN MBID IS AUTHORITATIVE. Never turn an empty
                    # response (503, timeout, breaker, 404) into a title
                    # search: that burns another provider call, can return the
                    # wrong studio recording for a live track, and on a 503
                    # simply fails again. Back off so the next forced scan does
                    # not retry the same MBID immediately.
                    from api_clients.musicbrainz_http import last_lookup_outcome

                    outcome = last_lookup_outcome()
                    raw_outcome = str(outcome.get("outcome") or "").strip()
                    status_code = outcome.get("status_code")
                    transient = raw_outcome in {
                        "http_5xx", "transport_error", "error", "failed",
                        "dropped_breaker", "queue_deferred_breaker",
                    }
                    try:
                        transient = transient or int(status_code or 0) >= 500
                    except (TypeError, ValueError):
                        pass
                    self._remember_known_mbid_transient_failure(_known_mbid)
                    Logger.debug(
                        "Known recording MBID did not resolve — no title search fallback",
                        mbid=_known_mbid,
                        outcome=raw_outcome or "empty",
                        transient=transient,
                        **context,
                    )
                return {}
            if bool(recording.get("video")):
                # A stored/searched music-video MBID is not the audio track.
                # Known MBIDs are not re-searched; the caller can repair the
                # identity explicitly if needed.
                if _known_mbid:
                    self._remember_known_mbid_transient_failure(_known_mbid)
                return {}
            return self._recording_to_metadata(recording, mbid, confidence, album_name=album)
        except Exception:
            if _known_mbid:
                self._remember_known_mbid_transient_failure(_known_mbid)
            return {}

    def lookup_recordings_by_mbid_bulk(self, mbids: list[str], *, album_name: str | None = None, original_release_year: int | None = None, **kwargs: Any) -> dict[str, dict[str, Any]]:
        if not self.enabled or not mbids:
            return {}

        context = {
            "mbid_count": len(mbids),
            "authoritative_album_name": album_name,
            "original_release_year": original_release_year,
        }
        try:
            _bulk_kwargs: dict[str, Any] = {}
            _release_mbid = str(kwargs.get("release_mbid") or "").strip()
            if _release_mbid:
                _bulk_kwargs["release_mbid"] = _release_mbid
            try:
                payload = _call_with_heartbeat(
                    "recording.bulk_get",
                    self.http.get_recordings_bulk,
                    mbids,
                    inc="artist-credits+releases+release-groups+work-rels+genres",
                    log_context=context,
                    **_bulk_kwargs,
                ) or {}
            except TypeError:
                payload = _call_with_heartbeat(
                    "recording.bulk_get",
                    self.http.get_recordings_bulk,
                    mbids,
                    inc="artist-credits+releases+release-groups+work-rels+genres",
                    log_context=context,
                ) or {}
            results: dict[str, dict[str, Any]] = {}
            for recording in payload.get("recordings", []) or []:
                if not isinstance(recording, dict):
                    continue
                mbid = str(recording.get("id") or "").strip()
                if not mbid:
                    continue
                results[mbid] = self._recording_to_metadata(
                    recording,
                    mbid,
                    1.0,
                    album_name=album_name,
                    original_release_year=original_release_year,
                )
            return results
        except Exception:
            return {}

    def recording_metadata_from_release_track(
        self,
        release: dict[str, Any],
        track: dict[str, Any],
        *,
        album_name: str | None = None,
        confidence: float = 1.0,
    ) -> dict[str, Any]:
        """Metadata for one track of a release already fetched.

        ⭐ THE ALBUM IS THE SOURCE, SO IT MUST NOT BE LOOKED UP AGAIN.

        ``_recording_to_metadata`` reads the release a recording belongs to from
        ``recording["releases"]``, which a release lookup does not return (that
        would recurse). Rather than a SECOND per-recording request to obtain those
        releases, the release already in hand is attached as the recording's release
        context and the same extraction authority is used — so writer/composer/
        lyricist, genres, ISRC, work and remix fields are produced by exactly one
        code path, whichever way the recording was obtained.
        """
        recording = dict((track or {}).get("recording") or {})
        mbid = str(
            recording.get("id") or (track or {}).get("recording_mbid") or ""
        ).strip()
        if not mbid or not isinstance(release, dict):
            return {}
        recording["id"] = mbid
        group = release.get("release-group")
        recording["releases"] = [{
            "id": release.get("id"),
            "title": release.get("title"),
            "date": release.get("date"),
            "country": release.get("country"),
            "status": release.get("status"),
            "artist-credit": release.get("artist-credit") or [],
            "release-group": group if isinstance(group, dict) else {},
        }]
        try:
            return self._recording_to_metadata(
                recording, mbid, confidence, album_name=album_name
            )
        except Exception:
            return {}

    def _recording_to_metadata(self, recording: dict[str, Any], mbid: str, confidence: float, *, album_name: str | None = None, original_release_year: int | None = None, **kwargs: Any) -> dict[str, Any]:
        credits = recording.get("artist-credit") or []
        full_artist_string = build_artist_credit_string(credits)
        
        first = credits[0] if credits else {}
        if isinstance(first, dict):
            artist = full_artist_string or str(first.get("name") or "").strip()
            artist_data = first.get("artist") or {}
            artist_mbid = (
                str(artist_data.get("id") or "").strip()
                if isinstance(artist_data, dict)
                else ""
            )
        else:
            artist = full_artist_string or str(first or "").strip()
            artist_mbid = ""
            
        releases = recording.get("releases") or []
        authoritative_album = str(album_name or "").strip()

        specific_release = _select_primary_release(releases, authoritative_album)
        specific_title = str(specific_release.get("title") or "").strip()
        # ⭐ The release THIS recording belongs to. Fetched by the lookup's
        # ``releases`` include and previously discarded — which left cover
        # detection on an unmatched VA compilation with no deterministic
        # route to the recording (it fell back to an artist+title search).
        specific_release_mbid = str(specific_release.get("id") or "").strip()
        _release_group = specific_release.get("release-group") or {}
        specific_release_group_mbid = (
            str(_release_group.get("id") or "").strip()
            if isinstance(_release_group, dict)
            else ""
        )
        specific_release_group_disambiguation = (
            str(_release_group.get("disambiguation") or "").strip()
            if isinstance(_release_group, dict)
            else ""
        )
        specific_release_disambiguation = str(
            specific_release.get("disambiguation") or ""
        ).strip()
        version_release_year = _year_of(specific_release.get("date"))

        release_group_title = _release_group_title_of(specific_release)
        _rg_secondary_types = (
            {
                str(item).strip().casefold()
                for item in (_release_group.get("secondary-types") or [])
                if str(item).strip()
            }
            if isinstance(_release_group, dict)
            else set()
        )
        #: A live release's recordings often carry no "(Live)" in their own
        #: title (the album title/type carries it). This is what lets the track
        #: stage persist `is_live` and apply the live popularity penalty.
        is_live_recording = "live" in _rg_secondary_types
        effective_album = authoritative_album or release_group_title or specific_title
        effective_year = (
            original_release_year
            if original_release_year is not None
            else version_release_year
        )

        writers: list[str] = []
        composers: list[str] = []
        lyricists: list[str] = []
        work_mbid = ""
        cover_work_mbid = ""
        remix_of_recording_mbid = ""
        remix_of_title = ""
        remixers: list[str] = []
        try:
            remix_of_recording_mbid = remix_of_recording_id(recording)
            remixers = remixers_of_recording(recording)

            def _collect_credit(relation: dict[str, Any]) -> None:
                # ⚠️ ROLE-AWARE. This used to append every composer/writer/
                # lyricist name to ``writers`` only, so the scan could never
                # populate the two columns that carry the distinction. The
                # album review then offered "Lyricist: empty → Brian Fair"
                # forever, because the scan had no value to apply.
                role = str(relation.get("type") or "").casefold()
                if role not in {"composer", "writer", "lyricist"}:
                    return
                target = relation.get("artist") or {}
                name = (
                    str(target.get("name") or "").strip()
                    if isinstance(target, dict)
                    else ""
                ) or str(relation.get("target-credit") or "").strip()
                if not name:
                    return
                if role == "composer":
                    composers.append(name)
                elif role == "lyricist":
                    lyricists.append(name)
                writers.append(name)

            for relation in recording.get("relations") or []:
                if not isinstance(relation, dict):
                    continue
                _rel_type = str(relation.get("type") or "").casefold()
                if _rel_type == "remix of":
                    _target = relation.get("recording") or {}
                    if isinstance(_target, dict) and _target.get("title"):
                        remix_of_title = str(_target["title"])
                    continue
                if _rel_type not in {"performance", "recording of"}:
                    continue
                work = relation.get("work") or {}
                if not isinstance(work, dict):
                    continue
                if work.get("id"):
                    _attrs = {
                        str(a).strip().casefold()
                        for a in (relation.get("attributes") or [])
                        if str(a).strip()
                    }
                    if "cover" in _attrs:
                        cover_work_mbid = str(work.get("id"))
                        work_mbid = cover_work_mbid
                    elif not work_mbid:
                        work_mbid = str(work.get("id"))
                for work_relation in work.get("relations") or []:
                    if not isinstance(work_relation, dict):
                        continue
                    _collect_credit(work_relation)
        except Exception:
            pass

        genres = [
            str(item.get("name") or "").strip()
            for item in recording.get("genres") or []
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        genres = list(dict.fromkeys(genres))

        genres = [
            str(item.get("name") or "").strip()
            for item in recording.get("genres") or []
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        genres = list(dict.fromkeys(genres))

        return {
            "title": recording.get("title"),
            "artist": artist,
            "artist_mbid": artist_mbid or None,
            "album": effective_album,
            "album_artist": primary_album_artist(specific_release.get("artist-credit") or recording.get("artist-credit") or []),
            "isrc": _first_isrc(recording),
            "year": effective_year,
            "original_release_year": original_release_year,
            "version_release_year": version_release_year,
            "musicbrainz_release_title": specific_title,
            "release_title": specific_title,
            "release_year": version_release_year,
            "recording_mbid": mbid,
            # The release specific to this recording (NOT the album's release
            # group). Persisted per track so cover detection can resolve the
            # recording from a release tracklist.
            "release_mbid": specific_release_mbid or None,
            "release_group_mbid": specific_release_group_mbid or None,
            "release_group_disambiguation": specific_release_group_disambiguation,
            "release_disambiguation": specific_release_disambiguation,
            "is_live": is_live_recording,
            "video": bool(recording.get("video")),
            "vocalists": _vocalists_from_recording(recording),
            "confidence": confidence,
            "writer": ", ".join(dict.fromkeys(writers)),
            "composer": ", ".join(dict.fromkeys(composers)),
            "lyricist": ", ".join(dict.fromkeys(lyricists)),
            "work_mbid": work_mbid,
            "is_cover": bool(cover_work_mbid),
            "is_cover_relation": bool(cover_work_mbid),
            "cover_work_mbid": cover_work_mbid,
            "genres": genres,
            "is_remix": bool(remix_of_recording_mbid),
            "remix_of_recording_mbid": remix_of_recording_mbid,
            "remix_of_title": remix_of_title,
            "remixer": ", ".join(dict.fromkeys(remixers)),
        }

    def lookup_original_album_year(self, artist: str, album: str, **kwargs: Any) -> int | None:
        context = {"artist": artist, "album": album}
        if not self.enabled or not artist or not album:
            return None

        cache_key = f"{artist.casefold().strip()}::{album.casefold().strip()}"
        with self._mem_lock:
            if cache_key in self._album_year_cache:
                return self._album_year_cache[cache_key]

        clean_album = Strip_search_keywords(album)
        query = (
            f'artist:"{Escape_lucene_special_chars(artist)}" '
            f'AND releasegroup:"{Escape_lucene_special_chars(clean_album)}"'
        )
        try:
            groups = _call_with_heartbeat(
                "album.original_year_search",
                self.http.search_release_groups,
                query,
                limit=5,
                log_context={**context, "query": query},
            ) or []

            if not groups and clean_album and _client_available(self.http):
                terms = Normalize_title_for_lucene_query(clean_album)
                if terms:
                    fallback_query = (
                        f'artist:"{Escape_lucene_special_chars(artist)}" '
                        f"AND releasegroup:{terms}"
                    )
                    groups = _call_with_heartbeat(
                        "album.original_year_fallback_search",
                        self.http.search_release_groups,
                        fallback_query,
                        limit=5,
                        log_context={**context, "query": fallback_query},
                    ) or []

            ranked: list[tuple[float, int, dict[str, Any]]] = []
            for group in groups:
                if not isinstance(group, dict):
                    continue
                year = _year_of(group.get("first-release-date"))
                if year is None:
                    continue
                score = calculate_match_score(
                    str(group.get("title") or ""),
                    group.get("artist-credit") or [],
                    album,
                    artist,
                )
                ranked.append((score, year, group))

            ranked.sort(key=lambda item: item[0], reverse=True)

            if not ranked:
                with self._mem_lock:
                    self._album_year_cache[cache_key] = None
                return None

            score, year, group = ranked[0]
            if score < _RELEASE_GROUP_MATCH_FLOOR:
                with self._mem_lock:
                    self._album_year_cache[cache_key] = None
                return None

            with self._mem_lock:
                self._album_year_cache[cache_key] = year
            return year
        except Exception:
            return None

    def lookup_album_metadata(self, entries: list[tuple[str, str]], candidates_per_entry: int = 5, album: str = "", original_release_year: int | None = None, **kwargs: Any) -> dict[str, dict[str, Any]]:
        if not self.enabled:
            return {}

        album = str(album or "").strip()
        unique = sorted({
            (str(title or "").strip(), str(artist or "").strip())
            for title, artist in entries or []
            if title and artist
        })
        if not unique:
            return {}

        album_artist = unique[0][1]
        effective_year = original_release_year
        if effective_year is None and album and album_artist:
            effective_year = self.lookup_original_album_year(album_artist, album)

        local_track_count = len(unique)

        results: dict[str, dict[str, Any]] = {}
        for chunk_start in range(0, len(unique), _MB_BATCH_CHUNK):
            chunk = unique[chunk_start:chunk_start + _MB_BATCH_CHUNK]
            query_groups = [
                f'(recording:"{Escape_lucene_special_chars(Normalize_title_for_lucene_query(title))}" '
                f'AND artist:"{Escape_lucene_special_chars(artist)}")'
                for title, artist in chunk
            ]
            chunk_context = {
                "chunk_start": chunk_start,
                "chunk_size": len(chunk),
                "authoritative_album_name": album,
                "original_release_year": effective_year,
            }

            try:
                recordings = _call_with_heartbeat(
                    "recording.batch_search",
                    self.http.search_recordings,
                    " OR ".join(query_groups),
                    limit=min(100, len(chunk) * candidates_per_entry),
                    inc="releases+release-groups+work-rels+genres",
                    log_context=chunk_context,
                ) or []
            except Exception:
                continue

            batch: list[tuple[str, str, float]] = []
            for title, artist in chunk:
                normalized = Normalize_title_for_mbid_match(title)
                candidates_ranked = []
                for recording in recordings:
                    if not isinstance(recording, dict):
                        continue
                    candidate_title = str(recording.get("title") or "")
                    if not Edition_annotations_compatible(title, candidate_title):
                        continue

                    base_score = _mbid_similarity(
                        normalized,
                        Normalize_title_for_mbid_match(candidate_title),
                    )
                    if base_score < _MB_BATCH_SIMILARITY_FLOOR:
                        continue

                    anchor = _recording_matches_album(recording, album)
                    penalty = 0.0
                    if local_track_count > 0:
                        best_diff = 999
                        for rel in recording.get("releases") or []:
                            rel_track_count = _release_track_count(rel)
                            if rel_track_count > 0:
                                diff = abs(local_track_count - rel_track_count)
                                if diff < best_diff:
                                    best_diff = diff
                        if best_diff != 999:
                            penalty = best_diff * 0.05

                    candidates_ranked.append((base_score - penalty, base_score, anchor, recording))

                if not candidates_ranked:
                    continue

                candidates_ranked.sort(key=lambda x: (x[0], x[2], x[1]), reverse=True)
                best_final_score, best_base_score, best_anchor, best_recording = candidates_ranked[0]
                mbid = str(best_recording.get("id") or "").strip()
                if not mbid:
                    continue

                key = self._cache_key(title, artist)
                confidence = round(best_base_score, 3)
                batch.append((key, mbid, confidence))
                self._record_mbid(key, mbid, confidence)

            if batch:
                metadata = self.lookup_recordings_by_mbid_bulk(
                    [item[1] for item in batch],
                    album_name=album,
                    original_release_year=effective_year,
                )
                for key, mbid, confidence in batch:
                    if mbid not in metadata:
                        continue
                    track_metadata = {**metadata[mbid], "confidence": confidence}
                    if album:
                        track_metadata["album"] = album
                    if effective_year is not None:
                        track_metadata["year"] = effective_year
                        track_metadata["original_release_year"] = effective_year
                    results[key] = track_metadata
                self._maybe_flush_cache()

        return results

    def single_match_details(
        self,
        title: str,
        artist: str,
        album_track_count: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """``{"matched": bool, "promo_only": bool}`` for a MusicBrainz single."""
        del album_track_count, kwargs
        if not self.enabled or not title or not artist:
            return {"matched": False, "promo_only": False}

        result_key = self._cache_key(title, artist)
        with self._mem_lock:
            if result_key in self._single_result_cache:
                return {
                    "matched": bool(self._single_result_cache[result_key]),
                    "promo_only": bool(self._single_promo_cache.get(result_key, False)),
                }

        try:
            outcome = False
            promo_only = False
            _search_failed = False
            for candidate in _artist_lookup_candidates(artist):
                try:
                    from api_clients import musicbrainz_http as _mb

                    _drops_before = int(_mb.circuit_drop_count() or 0)
                except Exception:
                    _drops_before = 0

                matched, promo = self._recording_search_has_single_release_details(
                    title, candidate
                )
                if matched:
                    outcome, promo_only = True, promo
                    break

                mbid, _ = self.get_suggested_mbid(title, candidate)
                if mbid:
                    matched, promo = self._recording_has_single_release_details(
                        mbid, title
                    )
                    if matched:
                        outcome, promo_only = True, promo
                        break

                matched, promo = self._release_group_has_single_release_details(
                    title, candidate
                )
                if matched:
                    outcome, promo_only = True, promo
                    break

                try:
                    from api_clients import musicbrainz_http as _mb

                    if (
                        int(_mb.circuit_drop_count() or 0) != _drops_before
                        or float(_mb.circuit_remaining_seconds() or 0.0) > 0.0
                    ):
                        _search_failed = True
                except Exception:
                    pass
            if outcome or not _search_failed:
                with self._mem_lock:
                    self._single_result_cache[result_key] = outcome
                    self._single_promo_cache[result_key] = bool(promo_only)
            return {"matched": outcome, "promo_only": bool(outcome and promo_only)}
        except Exception:
            return {"matched": False, "promo_only": False}

    def is_single(self, title: str, artist: str, album_track_count: int | None = None, **kwargs: Any) -> bool:
        details = self.single_match_details(
            title, artist, album_track_count=album_track_count, **kwargs
        )
        return bool(details.get("matched"))

    def get_artist_country(self, artist: str, **kwargs: Any) -> str:
        if not self.enabled or not artist:
            return ""
        try:
            result = _call_with_heartbeat(
                "artist.country_search",
                self.http.search_artists,
                f'artist:"{Escape_lucene_special_chars(artist)}"',
                limit=1,
                inc="area",
                log_context={"artist": artist},
            ) or []
            data = result[0] if result and isinstance(result[0], dict) else {}
            # Fall back to ISO country code if available or ensure area type is explicitly country
            iso_code = str(data.get("country") or "").strip()
            if iso_code:
                return iso_code
            return _artist_country_name(data)
        except Exception:
            return ""

    def get_genres(self, title: str, artist: str, **kwargs: Any) -> list[str]:
        if not self.enabled:
            return []
        try:
            mbid, _ = self.get_suggested_mbid(title, artist)
            if not mbid:
                return []
            recording = _call_with_heartbeat(
                "recording.genres_get",
                self.http.get_recording,
                mbid,
                inc="genres",
                log_context={"artist": artist, "title": title, "mbid": mbid},
            )
            return [
                str(item["name"])
                for item in (recording or {}).get("genres") or []
                if isinstance(item, dict) and item.get("name")
            ]
        except Exception:
            return []

    def search_releasegroup_matches(self, artist_name: str, album_name: str, limit: int = 10, **kwargs: Any) -> list[dict[str, Any]]:
        context = {"artist": artist_name, "album": album_name, "limit": limit}

        if not self.enabled or not artist_name or not album_name:
            return []

        def _normalise_hint(value: Any) -> str:
            return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()

        # Local album hints let one shared TITLE (all the Weezer albums) pick
        # the right release group. Without them every candidate tied on
        # title/artist and the first answer was fanned out to every album.
        expected_track_count = kwargs.get("expected_track_count")
        if expected_track_count in (None, ""):
            expected_track_count = _get_local_track_count(artist_name, album_name) or None
        try:
            expected_count = int(expected_track_count) if expected_track_count else 0
        except (TypeError, ValueError):
            expected_count = 0
        expected_year = _as_int(kwargs.get("expected_year"), 0) or None
        disambiguation_hints = [
            _normalise_hint(h)
            for h in (kwargs.get("disambiguation_hints") or [])
            if _normalise_hint(h)
        ]
        context_key = "|".join(
            part
            for part in (
                f"y={expected_year}" if expected_year else "",
                f"n={expected_count}" if expected_count else "",
                ("h=" + ",".join(disambiguation_hints))
                if disambiguation_hints
                else "",
            )
            if part
        )

        # ⭐ A RECENTLY CONFIRMED MISS SHORT-CIRCUITS BOTH QUERIES.
        #
        # This is the most expensive MusicBrainz call the scan makes, and an
        # album MusicBrainz does not have will never match — so without this
        # every scan paid two requests to re-learn the same "no". See
        # ``_RELEASE_GROUP_MISS_CACHE`` for why only a SUCCESSFUL search may
        # write to it.
        #
        # ⚠️ ``force_refresh=True`` SKIPS THE NEGATIVE CACHE, AND INTERACTIVE
        # CALLERS MUST PASS IT.
        #
        # A scan re-walks the same albums on a schedule, so a remembered miss is
        # pure saving. A USER asking for release candidates is different: they
        # are watching a spinner and may be retrying precisely BECAUSE the album
        # was recently added to MusicBrainz. Serving them a six-hour-old "no"
        # would look like a broken button. The parameter only bypasses the
        # negative cache — the positive ETag cache is still used, since a payload
        # that WAS found does not become wrong.
        if not kwargs.get("force_refresh"):
            if _release_group_miss_is_cached(artist_name, album_name):
                Logger.debug(
                    "Release-group search skipped — a miss is cached for this album",
                    **context,
                )
                return []
            _cached_matches = _release_group_hit_get(
                artist_name, album_name, limit, context_key
            )
            if _cached_matches is not None:
                Logger.debug(
                    "Release-group search served from the hit cache",
                    **context,
                )
                return _cached_matches

        clean_album = Strip_search_keywords(album_name)
        escaped_artist = Escape_lucene_special_chars(artist_name)
        exact_query = (
            f'artist:"{escaped_artist}" '
            f'AND releasegroup:"{Escape_lucene_special_chars(clean_album)}"'
        )
        # ⚠️ THESE FLAGS ARE THE WHOLE CORRECTNESS OF THE NEGATIVE CACHE.
        #
        # ``search_ok`` records that MusicBrainz actually ANSWERED. A 5xx is
        # converted to an empty payload by the HTTP client (it does not raise),
        # so the breaker's drop counter decides whether a request really ran:
        # a drop must leave ``search_ok`` False, because the resulting ``[]`` is
        # "we do not know" — not "there is nothing there". Remembering it would
        # hide the album from every later scan for the cache TTL, and the next
        # pass would see no drop and stamp the album as a confirmed miss.
        _drops_before = circuit_drop_count()
        search_ok = False
        try:
            groups = _call_with_heartbeat(
                "release_group.exact_search",
                self.http.search_release_groups,
                exact_query,
                limit=limit,
                log_context={**context, "query": exact_query},
            ) or []
            search_ok = circuit_drop_count() == _drops_before
        except Exception:
            groups = []

        if not groups and clean_album and _client_available(self.http):
            terms = Normalize_title_for_lucene_query(clean_album)
            if terms:
                fallback_query = f'artist:"{escaped_artist}" AND releasegroup:{terms}'
                _drops_before_fallback = circuit_drop_count()
                try:
                    groups = _call_with_heartbeat(
                        "release_group.fallback_search",
                        self.http.search_release_groups,
                        fallback_query,
                        limit=limit,
                        log_context={**context, "query": fallback_query},
                    ) or []
                    # The looser query ANSWERED too; an empty result from it is
                    # still a confirmed miss.
                    search_ok = circuit_drop_count() == _drops_before_fallback
                except Exception:
                    groups = []

        matches: list[dict[str, Any]] = []

        with _logged_section(
            "release_group.scoring", candidate_count=len(groups), **context
        ):
            for group in groups:
                if not isinstance(group, dict):
                    continue
                try:
                    secondary_types = _parse_secondary_types(group.get("secondary-types"))
                    primary_lower = str(group.get("primary-type") or group.get("primary_type") or "").strip().casefold()
                    group_title = str(group.get("title") or "")
                    
                    score = calculate_match_score(
                        group_title,
                        group.get("artist-credit") or [],
                        album_name,
                        artist_name,
                    )

                    # Penalize subset-inflated titles that add extra song/tour words (e.g. live tour DVDs)
                    if _title_adds_a_second_song(
                        Normalize_title_for_lookup(album_name),
                        Normalize_title_for_lookup(group_title),
                    ):
                        score *= 0.65

                    # Penalize non-audio / untyped release groups (e.g. video DVDs with primary_type="")
                    if not primary_lower:
                        score *= 0.7

                    # ⭐ AN 11-TRACK ALBUM IS NOT AN EP.
                    #
                    # MusicBrainz often carries an Album and an EP under the
                    # SAME title (reported: "The Unauthorized Biography of
                    # Reinhold Messner"). An EP/Single candidate must not win
                    # an album-sized local release just because its name
                    # scores marginally better.
                    if _is_album_sized_track_count(expected_count) and primary_lower in {
                        "single", "ep",
                    }:
                        score *= 0.5

                    sec_lower = {str(t).casefold() for t in secondary_types}
                    if "live" in sec_lower and not is_live_or_alternate_album(album_name):
                        score *= 0.7
                    # ⚠️ A COMPILATION CANDIDATE IS NO LONGER PENALISED FOR A
                    # NAME THAT DOES NOT ANNOUNCE IT.
                    #
                    # This used to multiply by 0.8 unless the album title said
                    # "compilation" or matched a greatest-hits token. The name
                    # guess is gone, so that condition would have penalised EVERY
                    # genuinely-compilation candidate — demoting correct answers
                    # for a band's untitled rarities set or a label collection.
                    #
                    # The track-count and title-similarity terms above/below
                    # already separate a compilation from the studio album the
                    # folder holds; the secondary type is what MusicBrainz IS,
                    # not evidence against it.
                    if not secondary_types and primary_lower == "album":
                        score *= 1.15

                    group_disambiguation = str(
                        group.get("disambiguation") or ""
                    ).strip()
                    group_disambiguation_norm = _normalise_hint(
                        group_disambiguation
                    )
                    group_year = _year_of(group.get("first-release-date"))
                    if expected_year and group_year:
                        year_diff = abs(int(group_year) - int(expected_year))
                        if year_diff == 0:
                            score += 0.25
                        elif year_diff == 1:
                            score += 0.08
                        elif year_diff >= 4:
                            score = max(0.05, score - 0.30)
                        elif year_diff > 1:
                            score = max(0.05, score - 0.12)
                    if group_disambiguation_norm and disambiguation_hints:
                        if any(
                            hint == group_disambiguation_norm
                            or hint in group_disambiguation_norm
                            or group_disambiguation_norm in hint
                            for hint in disambiguation_hints
                        ):
                            score += 0.35

                    matches.append({
                        "id": group.get("id"),
                        "title": group_title,
                        "disambiguation": group_disambiguation,
                        "primary_type": group.get("primary-type"),
                        "match_score": score,
                        "secondary_types": secondary_types,
                        "first_release_date": group.get("first-release-date") or "",
                    })
                except Exception:
                    continue

        matches.sort(key=lambda item: item.get("match_score", 0.0), reverse=True)

        if expected_count and matches:
            for match in matches[:_TRACK_COUNT_REFINE_LIMIT]:
                group_id = str(match.get("id") or "")
                if not group_id:
                    continue
                releases = _browse_group_releases(group_id, "release_group.track_count_refine")
                counts = [_as_int(r.get("track_count"), 0) for r in releases if _as_int(r.get("track_count"), 0) > 0]
                if counts:
                    match["match_score"] -= _track_count_penalty(counts, expected_count)

        for match in matches:
            match["match_score"] = round(float(match.get("match_score") or 0.0), 3)

        matches.sort(key=lambda item: item.get("match_score", 0.0), reverse=True)

        # ⭐ REMEMBER THE MISS — BUT ONLY A CONFIRMED ONE.
        #
        # ``search_ok`` is False when either query raised (timeout, open circuit
        # breaker, 5xx). In that case the empty result means "we could not ask",
        # and caching it would blind the scan to this album for the whole TTL
        # over one bad minute. MusicBrainz genuinely having no release group is
        # the only outcome worth remembering.
        #
        # A hit clears any remembered miss for the same album, so a stale
        # negative can never shadow a real answer.
        if matches:
            _release_group_miss_forget(artist_name, album_name)
            _release_group_hit_remember(
                artist_name, album_name, limit, matches, context_key
            )
        elif search_ok:
            _release_group_miss_remember(artist_name, album_name)
            Logger.debug(
                "Release-group search confirmed no match — remembered so the "
                "next scan does not re-ask",
                **context,
            )

        return matches

    @staticmethod
    def merge_metadata(base: dict[str, Any], mb: dict[str, Any], overrides: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        overrides = overrides or {}
        def pick(*values: Any) -> Any:
            return next((value for value in values if value not in (None, "")), None)
        return {
            "title": pick(overrides.get("title"), mb.get("title"), base.get("title")),
            "artist": pick(overrides.get("artist"), mb.get("artist"), base.get("artist")),
            "album": pick(overrides.get("album"), mb.get("album"), base.get("album")),
            "album_artist": pick(overrides.get("album_artist"), base.get("album_artist"), mb.get("album_artist")),
            "year": pick(overrides.get("year"), mb.get("original_release_year"), mb.get("year"), base.get("year")),
        }

    def get_artist_relationships(self, artist_mbid: str, relation_type: str = "artist", **kwargs: Any) -> list[dict[str, Any]]:
        if not self.enabled or not artist_mbid:
            return []
        try:
            data = _call_with_heartbeat(
                "artist.relationships_get",
                self.http.get_artist,
                artist_mbid,
                inc="artist-rels",
                log_context={
                    "artist_mbid": artist_mbid,
                    "relation_type": relation_type,
                },
            ) or {}
            relations = data.get("relations") or []
            return [
                relation for relation in relations
                if isinstance(relation, dict)
                and str(relation.get("type") or "").casefold() == relation_type.casefold()
            ]
        except Exception:
            return []

    def get_recording_relationships(self, recording_mbid: str, **kwargs: Any) -> list[dict[str, Any]]:
        if not self.enabled or not recording_mbid:
            return []
        try:
            data = _call_with_heartbeat(
                "recording.relationships_get",
                self.http.get_recording,
                recording_mbid,
                inc=_RECORDING_RELATIONSHIP_INC,
                log_context={"recording_mbid": recording_mbid},
            ) or {}
            return data.get("relations", []) or []
        except Exception:
            return []

    def get_composers_for_recording(self, recording_mbid: str, **kwargs: Any) -> list[str]:
        composers: list[str] = []
        def _collect(artist: Any) -> None:
            if isinstance(artist, dict) and artist.get("name"):
                composers.append(str(artist["name"]))

        for relation in self.get_recording_relationships(recording_mbid):
            if not isinstance(relation, dict):
                continue
            if str(relation.get("type") or "").casefold() in {
                "composer", "writer", "lyricist",
            }:
                _collect(relation.get("artist"))
            work = relation.get("work") or {}
            if not isinstance(work, dict):
                continue
            for work_relation in work.get("relations") or []:
                if not isinstance(work_relation, dict):
                    continue
                if str(work_relation.get("type") or "").casefold() in {
                    "composer", "writer", "lyricist",
                }:
                    _collect(work_relation.get("artist"))
        return list(dict.fromkeys(composers))

    def get_credit_roles_for_recording(
        self, recording_mbid: str, **kwargs: Any
    ) -> dict[str, list[str]]:
        """``{"writer", "composer", "lyricist"}`` names for a recording.

        ⭐ ROLE-AWARE, unlike :meth:`get_composers_for_recording`, which
        collapses every writing role into one list. The track page and the file
        tags carry three separate columns, so a download import must know which
        name is the composer and which is the lyricist — the reported "Writer /
        Composer / Lyricist are empty after a Soulseek download" was the import
        fetching none of them, and a flat list could not have filled them
        correctly anyway.

        ``writer`` is the union of every writing role: that is what the broad
        WRITER credit means. The names come from the recording's own relations
        and its work's relations.
        """
        roles: dict[str, list[str]] = {
            "writer": [],
            "composer": [],
            "lyricist": [],
        }

        def _collect(relation: Any) -> None:
            if not isinstance(relation, dict):
                return
            role = str(relation.get("type") or "").casefold()
            if role not in {"composer", "writer", "lyricist"}:
                return
            artist = relation.get("artist")
            name = ""
            if isinstance(artist, dict):
                name = str(artist.get("name") or "").strip()
            if not name:
                name = str(relation.get("target-credit") or "").strip()
            if not name:
                return
            if role == "composer":
                roles["composer"].append(name)
            elif role == "lyricist":
                roles["lyricist"].append(name)
            roles["writer"].append(name)

        try:
            for relation in self.get_recording_relationships(recording_mbid):
                _collect(relation)
                if not isinstance(relation, dict):
                    continue
                work = relation.get("work") or {}
                if not isinstance(work, dict):
                    continue
                for work_relation in work.get("relations") or []:
                    _collect(work_relation)
        except Exception:
            pass

        return {role: list(dict.fromkeys(names)) for role, names in roles.items()}

    def get_track_identity_for_recording(
        self, recording_mbid: str, **kwargs: Any
    ) -> dict[str, str]:
        """ISRC + artist MBID for one RECORDING — no release needed.

        ⭐ WHY THIS EXISTS. Reported: a track imported from the download queue
        arrived with these still empty:

            MusicBrainz Artist ID: empty -> 142b343d-…
            ISRC:                  empty -> US5TA1800090

        Both are RECORDING-level facts, but the import only ever filled them
        from a RELEASE tracklist (``_apply_stored_metadata`` gates that fill on
        ``release_mbid``). A single-track download often has a recording MBID
        and no release at all, so nothing filled them.

        ⚠️ The RELEASE TRACK ID is deliberately NOT returned here: it is the
        entity that ties a recording to a POSITION on a specific release, so it
        is meaningless without knowing which release the file now belongs to.
        Guessing one would write a position on the wrong album; the caller's
        release path (or the album import) remains the only writer of it.

        Empty values are omitted rather than returned as "", so the caller can
        merge the result with ``setdefault`` semantics.
        """
        out: dict[str, str] = {}
        recording_mbid = str(recording_mbid or "").strip()
        if not recording_mbid or not self.enabled:
            return out
        try:
            recording = self.http.get_recording(recording_mbid) or {}
        except Exception as exc:
            Logger.debug(
                "Recording identity fetch failed",
                recording_mbid=recording_mbid,
                error=str(exc),
            )
            return out
        if not isinstance(recording, dict) or not recording:
            return out

        isrc = _first_isrc(recording)
        if isrc:
            out["isrc"] = isrc
        artist_mbid = credit_artist_mbid(recording.get("artist-credit"))
        if artist_mbid:
            out["musicbrainz_artistid"] = artist_mbid
        return out


    def get_recording_genres(self, title: str, artist: str, **kwargs: Any) -> list[str]:
        if not self.enabled or not title or not artist:
            return []
        try:
            query_title = Normalize_title_for_lucene_query(Strip_search_keywords(title))
            query = (
                f'recording:"{Escape_lucene_special_chars(query_title)}" '
                f'AND artist:"{Escape_lucene_special_chars(artist)}"'
            )
            recordings = _call_with_heartbeat(
                "recording.genre_search",
                self.http.search_recordings,
                query,
                limit=5,
                log_context={"artist": artist, "title": title, "query": query},
            ) or []
            genres: list[str] = []
            for recording in recordings:
                if not isinstance(recording, dict):
                    continue
                for item in recording.get("genres") or []:
                    if isinstance(item, dict) and item.get("name"):
                        genres.append(str(item["name"]))
            return list(dict.fromkeys(genres))
        except Exception:
            return []

    def _maybe_flush_cache(self, force: bool = False) -> None:
        with self._mem_lock:
            if not self._cache_dirty:
                return
            if not force and (time.monotonic() - self._cache_last_save) < _CACHE_FLUSH_SECONDS:
                return
            payload = {
                "entries": {
                    key: list(value)
                    for key, value in self._mbid_cache.items()
                    if isinstance(value, (list, tuple))
                }
            }
            self._cache_dirty = False
            self._cache_last_save = time.monotonic()
        path = os.path.dirname(CACHE_FILE)
        if path:
            try:
                os.makedirs(path, exist_ok=True)
            except Exception:
                pass
        try:
            with _CACHE_IO_LOCK:
                # ⚠️ MERGE WITH WHAT IS ALREADY ON DISK, then write atomically.
                #
                # Two ``MusicBrainzService`` instances share this file (see
                # ``_load_cache_file_once``). Writing only ``self._mbid_cache``
                # meant the last flush silently DELETED every entry the other
                # instance had resolved — so the file never accumulated, and
                # restoring it would have restored a fraction of the work.
                # Merging keeps both maps' newest values.
                existing: dict[str, Any] = {}
                try:
                    if os.path.exists(CACHE_FILE):
                        with open(CACHE_FILE, "r", encoding="utf-8") as handle:
                            prior = json.load(handle)
                        prior_entries = (
                            prior.get("entries") if isinstance(prior, dict) else None
                        )
                        if isinstance(prior_entries, dict):
                            existing = prior_entries
                except Exception:
                    existing = {}
                merged = {**existing, **payload["entries"]}
                # A truncated write must not destroy a good cache: write beside
                # the target and rename over it.
                tmp_path = f"{CACHE_FILE}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as handle:
                    json.dump({"entries": merged}, handle)
                os.replace(tmp_path, CACHE_FILE)
        except Exception:
            pass

    def _record_mbid(self, key: str, mbid: str, confidence: float) -> None:
        with self._mem_lock:
            self._mbid_cache[key] = [mbid, round(float(confidence), 3), time.time()]
            self._mbid_cache.move_to_end(key)
            while len(self._mbid_cache) > _MBID_CACHE_MAX_SIZE:
                self._mbid_cache.popitem(last=False)
            self._cache_dirty = True

    def _artist_singles_fallback(self, artist: str) -> list[dict[str, Any]]:
        key = str(artist or "").casefold().strip()
        if not key:
            return []
        with self._mem_lock:
            cached = self._artist_singles_cache.get(key)
        if cached is not None:
            return cached

        if not _client_available(self.http):
            return []

        try:
            from api_clients import musicbrainz_http as _mb

            _drops_before = int(_mb.circuit_drop_count() or 0)
        except Exception:
            _drops_before = 0
        groups = _call_with_heartbeat(
            "single.release_group_artist_fallback",
            self.http.search_release_groups,
            f'artist:"{Escape_lucene_special_chars(artist)}"',
            limit=100,
            log_context={"artist": artist},
        ) or []
        groups = [group for group in groups if isinstance(group, dict)]
        try:
            from api_clients import musicbrainz_http as _mb

            _clean = (
                int(_mb.circuit_drop_count() or 0) == _drops_before
                and float(_mb.circuit_remaining_seconds() or 0.0) <= 0.0
            )
        except Exception:
            _clean = True
        if _clean:
            with self._mem_lock:
                self._artist_singles_cache[key] = groups
        return groups

    def _promo_detail_group(self, group: Any) -> dict[str, Any] | None:
        if not isinstance(group, dict):
            return None
        if release_group_statuses(group):
            return group
        group_id = str(group.get("id") or "").strip()
        getter = getattr(self.http, "get_release_group", None)
        if not group_id or not callable(getter):
            return None
        try:
            try:
                detail = getter(group_id, inc="releases")
            except TypeError:
                detail = getter(group_id, inc="releases", timeout=10.0)
        except Exception:
            return None
        if isinstance(detail, dict) and detail:
            return {**group, **detail}
        return None

    def _release_is_promotion_only(self, release: Any) -> bool:
        if not isinstance(release, dict):
            return False
        status = str(release.get("status") or "").strip().casefold()
        if status:
            return status == "promotion"
        group = release.get("release-group") or {}
        detail = self._promo_detail_group(group)
        return bool(detail and release_group_is_promotion_only(detail))

    def _release_group_has_single_release_details(
        self, title: str, artist: str
    ) -> tuple[bool, bool]:
        query_title = Normalize_title_for_lucene_query(Strip_search_keywords(title))
        query = (
            f'releasegroup:"{Escape_lucene_special_chars(query_title)}" '
            f'AND artist:"{Escape_lucene_special_chars(artist)}"'
        )
        context = {"artist": artist, "title": title}
        groups = _call_with_heartbeat(
            "single.release_group_search",
            self.http.search_release_groups,
            query,
            limit=10,
            log_context=context,
        ) or []
        if not groups:
            groups = self._artist_singles_fallback(artist)
        normalized = Normalize_title_for_lookup(title)
        matched_groups: list[dict[str, Any]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            if _release_group_primary_type(group) not in {"single", "ep"}:
                continue
            group_title = str(group.get("title") or "")
            if not Edition_annotations_compatible(title, group_title):
                continue
            if _similarity(normalized, Normalize_title_for_lookup(group_title)) >= 0.7:
                matched_groups.append(group)
        if not matched_groups:
            return False, False
        promo_only = True
        for group in matched_groups:
            detail = self._promo_detail_group(group)
            if not (detail and release_group_is_promotion_only(detail)):
                promo_only = False
                break
        return True, promo_only

    def _release_group_has_single_release(self, title: str, artist: str) -> bool:
        matched, _promo = self._release_group_has_single_release_details(title, artist)
        return matched

    def _recording_search_has_single_release_details(
        self, title: str, artist: str
    ) -> tuple[bool, bool]:
        query_title = Normalize_title_for_lucene_query(Strip_search_keywords(title))
        query = (
            f'recording:"{Escape_lucene_special_chars(query_title)}" '
            f'AND artist:"{Escape_lucene_special_chars(artist)}"'
        )
        recordings = _call_with_heartbeat(
            "single.recording_search",
            self.http.search_recordings,
            query,
            limit=10,
            log_context={"artist": artist, "title": title},
        ) or []
        matched_releases: list[dict[str, Any]] = []
        for recording in recordings:
            if not isinstance(recording, dict):
                continue
            for release in recording.get("releases") or []:
                if not isinstance(release, dict):
                    continue
                group = release.get("release-group") or {}
                if _release_group_primary_type(group) in {
                    "single",
                    "ep",
                } and self._rg_title_matches(title, str(group.get("title") or "")):
                    matched_releases.append(release)
        if not matched_releases:
            return False, False
        return True, all(self._release_is_promotion_only(r) for r in matched_releases)

    def _recording_search_has_single_release(self, title: str, artist: str) -> bool:
        matched, _promo = self._recording_search_has_single_release_details(title, artist)
        return matched

    @staticmethod
    def _rg_title_matches(title: str, release_group_title: str) -> bool:
        if not title or not release_group_title:
            return False
        if not Edition_annotations_compatible(title, release_group_title):
            return False
        left = Normalize_title_for_lookup(Strip_single_release_suffix(title) or title)
        right = Normalize_title_for_lookup(
            Strip_single_release_suffix(release_group_title) or release_group_title
        )
        return left == right or _similarity(left, right) >= 0.85

    def _recording_has_single_release_details(
        self, mbid: str, title: str = ""
    ) -> tuple[bool, bool]:
        recording = _call_with_heartbeat(
            "single.recording_get",
            self.http.get_recording,
            mbid,
            inc="releases+release-groups",
            log_context={"mbid": mbid, "title": title},
        )
        releases = (recording or {}).get("releases") or []
        matched_releases: list[dict[str, Any]] = []
        for release in releases:
            if not isinstance(release, dict):
                continue
            group = release.get("release-group") or {}
            if _release_group_primary_type(group) not in {"single", "ep"}:
                continue
            if not title or self._rg_title_matches(
                title, str(group.get("title") or "")
            ):
                matched_releases.append(release)
        if not matched_releases:
            return False, False
        return True, all(self._release_is_promotion_only(r) for r in matched_releases)

    def _recording_has_single_release(self, mbid: str, title: str = "") -> bool:
        matched, _promo = self._recording_has_single_release_details(mbid, title)
        return matched

    def clear_transient_caches(self) -> None:
        with self._mem_lock:
            self._mbid_cache.clear()
            self._album_year_cache.clear()
            self._single_result_cache.clear()
            self._single_promo_cache.clear()
        clear_release_caches()
        clearer = getattr(self.http, "clear_caches", None)
        if callable(clearer):
            clearer()


def _get_service() -> MusicBrainzService:
    global _service
    if _service is not None:
        return _service
    with _INIT_LOCK:
        if _service is None:
            client = get_shared_mb_client()
            _service = MusicBrainzService(http_client=client, enabled=True)
    return _service


def get_shared_mb_service() -> MusicBrainzService:
    global _shared_mb_service
    if _shared_mb_service is not None:
        return _shared_mb_service
    with _INIT_LOCK:
        if _shared_mb_service is None:
            client = get_shared_mb_client()
            _shared_mb_service = MusicBrainzService(http_client=client, enabled=True)
    return _shared_mb_service


def lookup_recording_metadata(
    title: str,
    artist: str,
    *,
    album: str | None = None,
    is_live_release: bool = False,
    is_remix_release: bool = False,
    edition_annotation: str | None = None,
    mbid: str | None = None,
    on_miss: Any = None,
) -> dict[str, Any]:
    return _get_service().lookup_recording_metadata(
        title,
        artist,
        album=album,
        is_live_release=is_live_release,
        is_remix_release=is_remix_release,
        edition_annotation=edition_annotation,
        mbid=mbid,
        on_miss=on_miss,
    )


def merge_metadata(base: dict[str, Any], mb: dict[str, Any], overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    return _get_service().merge_metadata(base, mb, overrides)


def _unique_join(values: Any, *, limit: int = 8) -> str:
    seen: list[str] = []
    for value in values or []:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.append(text)
    return " / ".join(seen[:limit])


def _release_event_country(release: dict[str, Any]) -> str:
    events = release.get("release-events") or release.get("release_events") or []
    if isinstance(events, list):
        dates: list[tuple[str, str]] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            area = event.get("area") or {}
            name = str(area.get("name") or "").strip() if isinstance(area, dict) else ""
            if name:
                dates.append((str(event.get("date") or "9999"), name))
        if dates:
            dates.sort(key=lambda item: item[0])
            return dates[0][1]
    return str(release.get("country") or "").strip()


def _release_extended_fields(release: dict[str, Any], media: Any) -> dict[str, str]:
    labels: list[str] = []
    catalogs: list[str] = []
    label_info = release.get("label-info") or release.get("label_info") or []
    if isinstance(label_info, list):
        for entry in label_info:
            if not isinstance(entry, dict):
                continue
            label = entry.get("label") or {}
            if isinstance(label, dict) and label.get("name"):
                labels.append(str(label["name"]))
            if entry.get("catalog-number"):
                catalogs.append(str(entry["catalog-number"]))
            elif entry.get("catalog_number"):
                catalogs.append(str(entry["catalog_number"]))

    formats: list[str] = []
    if isinstance(media, list):
        for medium in media:
            if isinstance(medium, dict) and medium.get("format"):
                formats.append(str(medium["format"]))

    return {
        "recordlabel": _unique_join(labels),
        "catalognumber": _unique_join(catalogs),
        "barcode": str(release.get("barcode") or "").strip(),
        "releasedate": str(release.get("date") or "").strip(),
        "media": _unique_join(formats),
        "releasecountry": _release_event_country(release),
    }


_RELEASE_FETCH_INC = (
    "recordings+artist-credits+release-groups+media+labels"
    "+work-rels+recording-level-rels+work-level-rels+artist-rels+genres"
    "+isrcs"
)

#: Album-level identity only: no recordings, work/recording relations or ISRCs.
#: The metadata heal needs release/group/label/format identity and years, not
#: the full recording graph — asking for the full payload made each heal lookup
#: heavy enough to occupy the MB queue for tens of seconds and draw 503s.
_RELEASE_IDENTITY_INC = "artist-credits+release-groups+media+labels+genres"


def _persist_release_payloads(release_id: str, release: Any) -> None:
    """Persist the RAW release document and its flattened form in the database.

    ⭐ FIRST LOOKUP SAVES FOR EVERY LATER CONSUMER.

    The scan's ``AlbumReleaseSnapshot``, the tracklist guard, the album page,
    the download import and the missing-track pass all read a release from
    MusicBrainz. Persisting the raw document (plus the flattened payload the
    downloads/proposals read) the first time ANY of them fetches it means later
    scans and downloaded-track matching reuse the saved tracklist and metadata
    instead of asking MusicBrainz again (until the 30-day freshness window).

    Best-effort: a cache write failing must never fail the fetch that produced
    the payload.
    """
    if not isinstance(release, dict) or not release.get("id") or not release.get("media"):
        return
    rid = str(release_id or release.get("id") or "").strip()
    if not rid:
        return
    try:
        from db.repositories import release_payload_cache

        release_payload_cache.store_release_raw(rid, release)
        try:
            flattened = _flatten_release(release, rid)
        except Exception:
            flattened = None
        if isinstance(flattened, dict) and flattened.get("tracks"):
            release_payload_cache.store_release_payload(rid, flattened)
    except Exception as exc:
        Logger.debug(
            "Release payload persist failed", release_id=rid, error=str(exc)
        )


def _fetch_raw_release(release_id: str, client: Any = None) -> dict[str, Any] | None:
    client_obj = client or get_shared_mb_client()
    release = _call_with_heartbeat(
        "release.fetch_metadata",
        client_obj.get_release,
        release_id,
        inc=_RELEASE_FETCH_INC,
        log_context={"release_id": release_id},
    )
    _persist_release_payloads(release_id, release)
    return release


def fetch_release_raw_payload(release_id: str) -> dict[str, Any]:
    """The RAW MusicBrainz release document, served from the durable DB cache.

    The first lookup saves the raw document (and its flattened form) via
    ``_persist_release_payloads``; every later scan / download reads it from the
    database with no MusicBrainz request. On a miss the release is fetched once
    and saved for the next consumer (including the flattened payload the
    download path matches against).
    """
    release_id = str(release_id or "").strip()
    if not release_id:
        return {}
    try:
        from db.repositories import release_payload_cache

        cached = release_payload_cache.get_cached_release_raw(release_id)
        if cached:
            return cached
    except Exception:
        pass
    try:
        release = get_shared_mb_service().http.get_release(release_id) or {}
    except Exception as exc:
        Logger.debug(
            "Raw release payload fetch failed",
            release_mbid=release_id,
            error=str(exc),
        )
        return {}
    if isinstance(release, dict) and release.get("id"):
        _persist_release_payloads(release_id, release)
        return release
    return {}


def fetch_musicbrainz_release_metadata(release_id: str) -> dict[str, Any] | None:
    """The ONE reference point for a release payload.

    ⭐⭐ EVERY caller — the download import, the album page, the missing-track
    resolution, the scan, the Lookup flow — goes through here, so a live fetch
    and a cached one are the SAME object rather than two shapes that can drift.

    ⚠️ WHY THE CACHE LIVES HERE AND NOT IN A WRAPPER. It used to live in
    ``download_matching_service.get_musicbrainz_release_metadata``, which
    returned a cache hit EARLY and reconstructed it from an 8-column table — so
    a cached release permanently lost ``artist_mbid``, ``release_track_mbid``,
    ``work_mbid``, the writing credits and the totals, and only the callers that
    happened to use that wrapper ever benefited. 17 call sites called THIS
    function directly and always went to the network. Both halves of that are
    fixed by caching the flattened payload verbatim here.

    Freshness: a cached payload is served while younger than
    ``release_payload_cache.TTL_SECONDS``. Past that it is refreshed, and only
    used as a fallback when MusicBrainz cannot be reached — so a corrected
    release is picked up within the TTL instead of being frozen forever.
    """
    release_id = str(release_id or "").strip()
    if not release_id:
        return None

    from db.repositories import release_payload_cache

    cached = release_payload_cache.get_cached_release_payload(release_id)
    if cached is not None:
        # ⚠️ ``Logger`` (capital), not ``logger`` — this module defines
        # ``Logger = structlog.get_logger(__name__)``. Using the wrong name
        # raised NameError here, which only surfaced on a CACHE MISS and was
        # swallowed by the callers' try/except.
        Logger.debug("Release metadata served from cache", release_id=release_id)
        return cached

    try:
        release = _fetch_raw_release(release_id)
    except Exception as exc:
        # MusicBrainz unreachable: an expired cache entry still beats nothing.
        stale = release_payload_cache.get_cached_release_payload(
            release_id, max_age_seconds=None
        )
        if stale is None:
            stale = release_payload_cache.get_cached_release_payload_by_group(
                release_id, max_age_seconds=None
            )
        if stale is not None:
            Logger.debug(
                "Release metadata served from STALE cache (fetch failed)",
                release_id=release_id,
                error=str(exc),
            )
        return stale

    if not isinstance(release, dict) or not release.get("id"):
        stale = release_payload_cache.get_cached_release_payload(
            release_id, max_age_seconds=None
        )
        if stale is None:
            stale = release_payload_cache.get_cached_release_payload_by_group(
                release_id, max_age_seconds=None
            )
        return stale

    flattened = _flatten_release(release, release_id)
    # Only a payload with a tracklist is worth caching (every caller
    # reconstructs the release tracklist from it).
    if isinstance(flattened, dict) and flattened.get("tracks"):
        release_payload_cache.store_release_payload(release_id, flattened)
    return flattened


def fetch_musicbrainz_release_identity(release_id: str) -> dict[str, Any] | None:
    """Album-level release identity WITHOUT the recording graph.

    Used by the queue metadata heal, which only reconciles album-scoped fields
    (release/group ids, label, catalogue number, barcode, format, dates). A
    cached full payload is reused when present; otherwise this issues a much
    lighter ``release/{id}`` request and does NOT store it in the full-payload
    cache (that cache's contract requires a tracklist).
    """
    release_id = str(release_id or "").strip()
    if not release_id:
        return None

    from db.repositories import release_payload_cache

    cached = release_payload_cache.get_cached_release_payload(release_id)
    if cached is not None:
        return cached
    stale = release_payload_cache.get_cached_release_payload(
        release_id, max_age_seconds=None
    )
    if stale is None:
        stale = release_payload_cache.get_cached_release_payload_by_group(
            release_id, max_age_seconds=None
        )

    try:
        client = get_shared_mb_client()
        raw = _call_with_heartbeat(
            "release.fetch_identity",
            client.get,
            f"release/{release_id}",
            params={"fmt": "json", "inc": _RELEASE_IDENTITY_INC},
            log_context={"release_id": release_id},
        )
    except Exception as exc:
        Logger.debug(
            "Release identity fetch failed; using stale cache if available",
            release_id=release_id,
            error=_error(exc),
        )
        return stale

    if not isinstance(raw, dict) or not raw.get("id"):
        return stale
    return _flatten_release(raw, release_id)


def _join_genre_names(raw: Any) -> str:
    ranked: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        try:
            count = int(item.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        ranked.append((count, -index, name))
    ranked.sort(reverse=True)
    return ", ".join(name for _, _, name in ranked)


def _vocalists_from_recording(recording: dict[str, Any]) -> list[str]:
    """Confirmed recording-level vocalists.

    MusicBrainz performer relations carry the ROLE in ``attributes``
    (``vocals``, ``lead vocals``, ``background vocals``, …). A performer relation
    without a vocal role (guitar, drums) does NOT make someone a vocalist.

    When the recording has no performer relations at all, the only fallback is
    an artist credit that MusicBrainz marks as a **Person**. A band/group credit
    is not a vocalist — treating it as one created "Pantera"/"Queen" style
    Essential Vocalist playlists. Credits with no artist type are also ignored:
    the old behaviour of assuming "credited artist == vocalist" is exactly what
    produced those false collections.
    """
    names: list[str] = []

    def _add(name: Any) -> None:
        text = str(name or "").strip()
        if text and text.casefold() not in {n.casefold() for n in names}:
            names.append(text)

    has_performer_relation = False
    for relation in recording.get("relations") or []:
        if not isinstance(relation, dict):
            continue
        if str(relation.get("type") or "").casefold() not in {"performer", "vocalist"}:
            continue
        has_performer_relation = True
        roles = " ".join(
            [
                str(attr).casefold()
                for attr in (relation.get("attributes") or [])
                if str(attr).strip()
            ]
            + [str(relation.get("instrument") or "").casefold()]
        )
        if "vocal" not in roles:
            continue
        artist = relation.get("artist") or {}
        _add(artist.get("name") if isinstance(artist, dict) else "")
        _add(relation.get("target-credit"))

    if names:
        return names

    if has_performer_relation:
        # Roles were provided and none was vocal: this is an instrumental credit.
        return []

    for credit in recording.get("artist-credit") or []:
        if not isinstance(credit, dict):
            continue
        artist = credit.get("artist") or {}
        if not isinstance(artist, dict):
            continue
        if str(artist.get("type") or "").strip().casefold() != "person":
            continue
        _add(credit.get("name"))
        _add(artist.get("name"))
    return names


def _flatten_release(release: dict[str, Any], release_id: str) -> dict[str, Any]:
    artist_credit = release.get("artist-credit") or []
    release_group = release.get("release-group") or {}
    if not isinstance(release_group, dict):
        release_group = {}

    first_release_date = str(release_group.get("first-release-date") or "")
    original_release_year = _year_of(first_release_date) or _year_of(release.get("date"))
    version_release_year = _year_of(release.get("date"))

    secondary_types = _parse_secondary_types(
        release_group.get("secondary-types") or release_group.get("secondary_types")
    )
    album_type = _compose_album_type(_release_group_primary_type(release_group), secondary_types)

    first_artist = artist_credit[0] if artist_credit and isinstance(artist_credit[0], dict) else {}
    artist_ref = first_artist.get("artist") if isinstance(first_artist, dict) else None
    album_artist_mbid = str(artist_ref.get("id") or "") if isinstance(artist_ref, dict) else ""

    primary_artist = primary_album_artist(artist_credit) or _mb_artist_credit_name(artist_credit)
    joined_artist_credit = build_artist_credit_string(artist_credit)

    tracks: list[dict[str, Any]] = []
    media = release.get("media") or []
    absolute_track_number = 1
    for disc_index, medium in enumerate(media, start=1):
        if not isinstance(medium, dict):
            continue
        disc_number = _as_int(medium.get("position"), disc_index) or disc_index
        for track in medium.get("tracks") or []:
            if not isinstance(track, dict):
                continue
            recording = track.get("recording") or {}
            if not isinstance(recording, dict):
                recording = {}
            position = track.get("position") if track.get("position") is not None else track.get("number")
            length = track.get("length") if track.get("length") is not None else recording.get("length")
            track_title = str(track.get("title") or recording.get("title") or "")

            genres = [
                str(item.get("name") or "").strip()
                for item in recording.get("genres") or []
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            genres = list(dict.fromkeys(genres))

            _recording_credit = (
                build_artist_credit_string(recording.get("artist-credit") or [])
                if recording.get("artist-credit")
                else ""
            )
            _track_credit = (
                build_artist_credit_string(track.get("artist-credit") or [])
                if track.get("artist-credit")
                else ""
            )
            if is_track_artist_placeholder(_recording_credit):
                _recording_credit = ""
            if is_track_artist_placeholder(_track_credit):
                _track_credit = ""
            track_artist = (
                _recording_credit or _track_credit
                or joined_artist_credit or primary_artist
            )

            entry: dict[str, Any] = {
                "disc_number": disc_number,
                "track_number": _as_int(position, 0) or None,
                "absolute_track_number": absolute_track_number,
                "title": track_title,
                "artist": track_artist,
                "recording_mbid": str(recording.get("id") or ""),
                "duration": length,
                "mb_disc_number": disc_number,
                "mb_track_number": _as_int(position, 0),
                "mb_title": track_title,
                "mb_recording_mbid": str(recording.get("id") or ""),
                # The TRACK id (this recording's position on the release) is a
                # different entity from the recording id and must follow the
                # chosen release.
                "release_track_mbid": str(track.get("id") or ""),
                "mb_duration": length,
                "mb_genres": list(genres),
                "isrc": _first_isrc(recording),
                "tracktotal": (
                    str(medium.get("track-count"))
                    if _as_int(medium.get("track-count"), 0) > 0
                    else None
                ),
                "artist_mbid": credit_artist_mbid(
                    recording.get("artist-credit")
                ),
                "vocalists": _vocalists_from_recording(recording)
                or ([track_artist] if track_artist else []),
                "is_remix": bool(remix_of_recording_id(recording)),
                "remix_of_recording_mbid": remix_of_recording_id(recording),
            }
            if genres:
                entry["musicbrainz_genres"] = ", ".join(genres)

            try:
                writers: list[str] = []
                composers: list[str] = []
                lyricists: list[str] = []
                for relation in recording.get("relations") or []:
                    if not isinstance(relation, dict):
                        continue
                    if str(relation.get("type") or "").casefold() not in {"performance", "recording of"}:
                        continue
                    work = relation.get("work") or {}
                    if not isinstance(work, dict):
                        continue
                    # ⭐ THE AUTHORITATIVE COVER SIGNAL: MusicBrainz's own
                    # ``cover`` attribute on the performance relation
                    # ("this recording is a cover recording of that work").
                    # It is curated per recording, so unlike an artist-credit
                    # comparison it cannot be confused with songwriting.
                    _rel_attrs = {
                        str(a).strip().casefold()
                        for a in (relation.get("attributes") or [])
                        if str(a).strip()
                    }
                    if work.get("id"):
                        _work_id = str(work["id"])
                        if "cover" in _rel_attrs:
                            entry["is_cover"] = True
                            entry["is_cover_relation"] = True
                            entry["cover_work_mbid"] = _work_id
                            entry["work_mbid"] = _work_id
                        elif not entry.get("work_mbid"):
                            entry["work_mbid"] = _work_id
                    if work.get("title"):
                        entry["work_title"] = str(work["title"])
                    iswc = str(work.get("iswc") or "").strip()
                    if iswc:
                        entry["iswc"] = iswc
                    for work_relation in work.get("relations") or []:
                        if not isinstance(work_relation, dict):
                            continue
                        work_type = str(work_relation.get("type") or "").casefold()
                        target = work_relation.get("artist") or {}
                        if not isinstance(target, dict) or not target.get("name"):
                            continue
                        name = str(target["name"])
                        if work_type == "composer":
                            composers.append(name)
                        elif work_type == "lyricist":
                            lyricists.append(name)
                        if work_type in {"composer", "writer", "lyricist"}:
                            writers.append(name)
                    work_credit = work.get("artist-credit") or []
                    if work_credit:
                        work_artist = primary_album_artist(work_credit)
                        entry["work_artist"] = work_artist
                        release_artist_key = _normalise_artist_key(track_artist)
                        work_artist_key = _normalise_artist_key(work_artist)
                        # ⚠️⚠️ A WORK'S ARTIST-CREDIT IS NOT THE ORIGINAL
                        # PERFORMER, SO THIS IS NOT A COVER TEST.
                        #
                        # On MusicBrainz a work's artist-credit carries the
                        # COMPOSER(S) of the composition (Picard and the MB
                        # schema both treat it that way). Comparing it with the
                        # performing artist therefore asks "did the performer
                        # WRITE this song?", not "is this a cover" — and a band
                        # performing a song it did not write answered "cover".
                        #
                        # That is the reported Flaw case: all ten tracks of
                        # "Vol IV Because of the Brave" (the band's OWN 2019
                        # album) were labelled "<title> (Janet Gardner Cover)"
                        # because Janet Gardner is credited as a WRITER on those
                        # works. Every track on every album whose writers differ
                        # from the performer was mislabelled the same way.
                        #
                        # The authoritative signal is the ``cover`` ATTRIBUTE on
                        # the recording's performance relation (read above into
                        # ``cover_work_mbid`` / ``is_cover_relation``). The
                        # work_artist is still published so the review's title
                        # bar can EXPLAIN a comparative verdict — see
                        # ``metadata_proposal_service._cover_verdict`` — but it
                        # must never by itself set ``is_cover``.
                        _performer_wrote_work = bool(
                            release_artist_key
                            and work_artist_key
                            and release_artist_key == work_artist_key
                        )
                        if _performer_wrote_work:
                            entry["work_artist_is_performer"] = True
                        if work.get("title"):
                            entry["original_title"] = str(work["title"])
                if composers:
                    entry["composer"] = ", ".join(dict.fromkeys(composers))
                if lyricists:
                    entry["lyricist"] = ", ".join(dict.fromkeys(lyricists))
                if writers:
                    entry["writer"] = ", ".join(dict.fromkeys(writers))
            except Exception:
                pass

            tracks.append(entry)
            absolute_track_number += 1

    return {
        "release_mbid": str(release.get("id") or release_id),
        "release_group_mbid": str(release_group.get("id") or ""),
        "release_group_title": str(release_group.get("title") or ""),
        "release_group_disambiguation": str(
            release_group.get("disambiguation") or ""
        ).strip(),
        "release_title": str(release.get("title") or ""),
        "release_disambiguation": str(release.get("disambiguation") or "").strip(),
        # Fields the album page exposes and a Lookup MBID should be able to
        # propose. ``tracktotal`` is the RELEASE's track count (all media),
        # ``script`` and ``asin`` come off the release itself.
        "tracktotal": str(len(tracks)) if tracks else None,
        "script": str(
            (release.get("text-representation") or {}).get("script") or ""
        ).strip(),
        "asin": str(release.get("asin") or "").strip(),
        "language": str(
            (release.get("text-representation") or {}).get("language") or ""
        ).strip(),
        # A release-wide disc subtitle only exists when every medium shares it;
        # different per-disc titles cannot be represented by one form field.
        "discsubtitle": (
            str(media[0].get("title") or "").strip()
            if isinstance(media, list)
            and len({
                str(medium.get("title") or "").strip()
                for medium in media
                if isinstance(medium, dict)
            }) == 1
            else ""
        ),
        "release_group_genres": _join_genre_names(release_group.get("genres")),
        "release_genres": _join_genre_names(release.get("genres")),
        "specific_release_title": str(release.get("title") or ""),
        "compilation": 1 if "compilation" in {t.casefold() for t in secondary_types} else 0,
        "original_date": str(release_group.get("first-release-date") or release.get("date") or ""),
        "disctotal": str(len(media)) if media else None,
        "original_year": str(original_release_year or ""),
        "original_release_year": original_release_year,
        "release_year": version_release_year or original_release_year,
        "version_release_year": version_release_year,
        "artist": primary_artist,
        "artist_credit": joined_artist_credit,
        "album_artist_mbid": album_artist_mbid,
        "album_type": album_type,
        "status": str(release.get("status") or "").strip(),
        "disc_count": len(media),
        **_release_extended_fields(release, media),
        "tracks": tracks,
    }


def fetch_release_metadata(release_id: str) -> dict[str, Any] | None:
    if not release_id:
        return None
    try:
        client = getattr(_get_service(), "http", None) or get_shared_mb_client()
        release = _fetch_raw_release(release_id, client)
    except Exception:
        return None

    if not isinstance(release, dict) or not release.get("id"):
        return None

    return _flatten_release(release, release_id)


def resolve_release_id(
    release_id: str,
    expected_track_count: int | None = None,
    library_tracks: list[dict[str, Any]] | None = None,
) -> str:
    """A concrete RELEASE id for a release OR release-group id.

    ⭐ ``expected_track_count`` — prefer the EDITION THE LIBRARY HOLDS.
    A release group routinely holds a standard and deluxe/bonus versions, and
    picking the largest (the old behaviour) made every missing-track comparison
    measure a 14-track library against a 17-track deluxe edition, so the bonus
    cuts were reported as missing album tracks (reported: "Planets").
    When the caller knows how many tracks the library has, an edition with
    exactly that count wins over the biggest one.

    ⭐⭐ ``library_tracks`` — choose the edition by TRACKLIST SIMILARITY, NOT
    COUNT ALONE. Two editions in one group often have the same track count but
    different songs (a reissue, an alternate pressing, a re-recording). A cached
    release payload for this group (the one the tracklist guard just verified)
    wins when its tracks resemble the library; otherwise any candidate whose
    cached payload resembles the library beats a same-counted edition with
    different songs. Count remains the fallback when no tracklist is known.
    """
    if not release_id:
        return release_id

    if library_tracks:
        # ⭐ FIRST: a cached release payload for this group whose tracklist
        # resembles the library. This is the release the guard verified, and it
        # needs NO MusicBrainz request (not even the concrete-release probe).
        try:
            from db.repositories import release_payload_cache

            cached = release_payload_cache.get_cached_release_payload_by_group(
                release_id
            )
            if cached and cached.get("tracks"):
                cached_release = str(cached.get("release_mbid") or "").strip()
                if cached_release and (
                    _tracklist_title_similarity(library_tracks, cached["tracks"])
                    >= _TRACKLIST_MATCH_FLOOR
                ):
                    return cached_release
        except Exception:
            pass

    try:
        http = _get_service().http
        data = http.get_release(release_id, inc="")
        if data and data.get("id"):
            return release_id
    except Exception:
        pass

    try:
        releases = http.browse_releases_for_group(release_id, inc="media", limit=50)
        if releases:
            def _total_tracks(rel: dict[str, Any]) -> int:
                return sum(
                    _as_int(m.get("track-count"), 0)
                    for m in (rel.get("media") or [])
                    if isinstance(m, dict)
                )

            official = [
                r for r in releases
                if str(r.get("status") or "").strip().lower() == "official"
            ]
            candidates = [r for r in (official or releases) if _total_tracks(r) > 0]
            candidates = candidates or (official or releases)

            if library_tracks:
                # ⭐ A CACHED TRACKLIST FOR A CANDIDATE EDITION DECIDES: the
                # edition whose tracks resemble the library beats a
                # same-counted edition whose songs do not.
                best_similarity = 0.0
                best_similar_id = ""
                for candidate in candidates:
                    candidate_id = str(candidate.get("id") or "").strip()
                    if not candidate_id:
                        continue
                    try:
                        from db.repositories import release_payload_cache

                        payload = release_payload_cache.get_cached_release_payload(
                            candidate_id
                        )
                    except Exception:
                        payload = None
                    if not payload or not payload.get("tracks"):
                        continue
                    similarity = _tracklist_title_similarity(
                        library_tracks, payload["tracks"]
                    )
                    if similarity > best_similarity:
                        best_similarity = similarity
                        best_similar_id = candidate_id
                if (
                    best_similar_id
                    and best_similarity >= _TRACKLIST_MATCH_FLOOR
                ):
                    return best_similar_id

            # ⭐ AN EDITION MATCHING THE LIBRARY BEATS THE BIGGEST ONE.
            if expected_track_count and int(expected_track_count) > 0:
                exact = [
                    r for r in candidates
                    if _total_tracks(r) == int(expected_track_count)
                ]
                if exact:
                    # Prefer an official edition, then MB's own order (the
                    # original is usually first), never a bootleg for the count.
                    exact_official = [
                        r for r in exact
                        if str(r.get("status") or "").strip().lower() == "official"
                    ]
                    # English edition wins a tie on count/official status.
                    pool = exact_official or exact
                    best = min(pool, key=_language_preference)
                    return str(best.get("id") or "") or release_id
            best = max(
                candidates,
                key=lambda r: (_total_tracks(r), -_language_preference(r)),
            )
            resolved = str(best.get("id") or "")
            return resolved or release_id
    except Exception:
        pass

    return release_id


def _lookup_existing_mbid(existing_mbid: str, artist: str, album: str) -> dict[str, Any] | None:
    if not existing_mbid:
        return None
    client = get_shared_mb_client()
    context = {"existing_mbid": existing_mbid, "artist": artist, "album": album}

    def _try_release() -> dict[str, Any] | None:
        try:
            data = _call_with_heartbeat(
                "album.existing_release_get",
                client.get_release,
                existing_mbid,
                inc="artist-credits+release-groups+media",
                log_context=context,
            )
            if data:
                group = data.get("release-group") or {}
                mb_track_count = sum(
                    _as_int(m.get("track-count"), 0)
                    for m in (data.get("media") or [])
                    if isinstance(m, dict)
                )
                return {
                    "mbid": existing_mbid,
                    "title": group.get("title") or data.get("title", album),
                    "artist": primary_album_artist(data.get("artist-credit") or []) or artist,
                    "primary_type": group.get("primary-type", "Album"),
                    "secondary_types": _parse_secondary_types(group.get("secondary-types")),
                    "first_release_date": group.get("first-release-date") or data.get("date") or "",
                    "cover_art_url": _cover_art_url(str(group.get("id") or ""), existing_mbid),
                    "confidence": 1.0,
                    "source": "musicbrainz",
                    "is_stored_mbid": True,
                    "mbid_type": "release",
                    "track_count": mb_track_count,
                }
        except Exception:
            return None
        return None

    def _try_group() -> dict[str, Any] | None:
        try:
            data = _call_with_heartbeat(
                "album.existing_release_group_get",
                client.get_release_group,
                existing_mbid,
                inc="artist-credits",
                log_context=context,
            )
            if data:
                return {
                    "mbid": existing_mbid,
                    "title": data.get("title", album),
                    "artist": _mb_artist_credit_name(data.get("artist-credit") or []) or artist,
                    "primary_type": data.get("primary-type", "Album"),
                    "secondary_types": _parse_secondary_types(data.get("secondary-types")),
                    "first_release_date": data.get("first-release-date", ""),
                    "cover_art_url": _cover_art_url(existing_mbid),
                    "confidence": 1.0,
                    "source": "musicbrainz",
                    "is_stored_mbid": True,
                    "mbid_type": "release-group",
                }
        except Exception:
            return None
        return None

    if _album_mbid_role(artist, album, existing_mbid) == "release_group":
        return _try_group() or _try_release()
    return _try_release() or _try_group()


def lookup_musicbrainz_album(artist: str, album: str, existing_mbid: str = "") -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    if existing_mbid:
        stored = _lookup_existing_mbid(existing_mbid, artist, album)
        if stored:
            from services.metadata.album_mbid_guard import (
                guard_album_mbid as guard_album_mbid,
                log_verdict as log_mbid_verdict,
            )

            verdict = guard_album_mbid(
                artist=artist,
                album=album,
                mb_artist=str(stored.get("artist") or ""),
                mb_album=str(stored.get("title") or ""),
            )

            local_track_count = _get_local_track_count(artist, album)
            stored_track_count = stored.get("track_count") or 0

            if verdict["ok"] and local_track_count > 0 and stored_track_count > 0:
                if abs(local_track_count - stored_track_count) >= 4:
                    verdict = {
                        "ok": False,
                        "reason": f"Track count mismatch (Local: {local_track_count}, MBID: {stored_track_count})"
                    }

            if verdict["ok"]:
                results.append(stored)
            else:
                log_mbid_verdict(verdict, artist=artist, album=album, mbid=existing_mbid)

    from helpers.normalization_service import (
        strip_search_keywords as _strip_search_keywords,
    )

    _clean_album = _strip_search_keywords(album) or album
    query = (
        f'releasegroup:"{Escape_lucene_special_chars(_clean_album)}" '
        f'AND artist:"{Escape_lucene_special_chars(artist)}"'
    )
    try:
        groups = _call_with_heartbeat(
            "album.release_group_search",
            get_shared_mb_client().search_release_groups,
            query,
            limit=10,
            log_context={"artist": artist, "album": album},
        ) or []
    except Exception:
        groups = []

    seen = {item["mbid"] for item in results}
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_id = str(group.get("id") or "")
        if not group_id or group_id in seen:
            continue
        results.append({
            "mbid": group_id,
            "title": group.get("title", ""),
            "artist": _mb_artist_credit_name(group.get("artist-credit") or []),
            "primary_type": group.get("primary-type", "Album"),
            "secondary_types": _parse_secondary_types(group.get("secondary-types")),
            "first_release_date": group.get("first-release-date", ""),
            "cover_art_url": _cover_art_url(group_id),
            "confidence": round(
                calculate_match_score(
                    group.get("title") or "",
                    group.get("artist-credit") or [],
                    album,
                    artist,
                ),
                3,
            ),
            "source": "musicbrainz",
            "is_stored_mbid": False,
            "mbid_type": "release-group",
        })
        seen.add(group_id)

    stored_results = [item for item in results if item.get("is_stored_mbid")]
    other_results = sorted(
        [item for item in results if not item.get("is_stored_mbid")],
        key=lambda item: item.get("confidence") or 0.0,
        reverse=True,
    )
    return {"results": (stored_results + other_results)[:11]}


#: How many more tracks than the local folder a release may list before it stops
#: being "an edition with bonus tracks" and becomes a DIFFERENT RELEASE.
#:
#: A folder is usually a slightly incomplete rip, so a release a couple of tracks
#: longer is normal and desirable — it accounts for what is on disk plus the
#: bonus tracks the rip skipped. A live disc, a deluxe box or a compilation
#: roughly doubles the count, which is nowhere near this window.
#:
#: 6 is chosen against real shapes: a 10-14 track album with 2-4 bonus tracks
#: stays inside it, while a second live disc (which adds most of an album again,
#: typically +8 or more) falls outside.
_BONUS_TRACK_TOLERANCE = 6

#: Where the bonus-track reward PEAKS, in tracks more than the local folder.
#:
#: "I would like a version with bonus tracks recommended" — so the peak must NOT
#: be at +0. Two is the common shape (a b-side and a remix, or the two tracks a
#: rip typically drops), and it keeps the plain edition a close second so a
#: wrong-but-same-size release cannot sneak past on the format tie-break.
_PREFERRED_BONUS_TRACKS = 2

#: The largest multiple of the local track count that still counts as "a pressing
#: of THIS album" when asking the COMPLETENESS question.
#:
#: A double-CD whose disc one was imported is exactly 2.0x, and finding it is the
#: whole point of that question — so the bound must sit above 2, not at the
#: match curve's "+6 tracks". It still has to reject the case that motivated the
#: match curve: a 40-track compilation against a 12-track album is 3.3x.
#:
#: ⚠️ A RATIO, not an absolute count: "+6" is generous on a 6-track EP and
#: meaningless on a 40-track album, while 2.5x means the same thing at any size.
_COMPLETENESS_MAX_RATIO = 2.5


def _release_format_preference(release: dict[str, Any]) -> int:
    """Tie-break identical tracklists: Digital Media > CD > Vinyl > other."""
    formats = " ".join(
        str(value or "").casefold()
        for value in (release.get("formats") or [])
    )
    if any(token in formats for token in ("digital media", "digital", "download", "streaming", "file")):
        return 3
    if "cd" in formats:
        return 2
    if "vinyl" in formats or " lp" in f" {formats}" or "12\"" in formats:
        return 1
    return 0


def _release_summary(release: dict[str, Any]) -> dict[str, Any]:
    media = release.get("media") or []
    release_id = str(release.get("id") or "")
    return {
        "id": release_id,
        "title": release.get("title", ""),
        "date": release.get("date", ""),
        "country": release.get("country", ""),
        "status": release.get("status", ""),
        "disambiguation": release.get("disambiguation", ""),
        "language": _release_language(release),
        "track_count": _release_track_count(release),
        "disc_count": len(media),
        "formats": sorted({str(medium.get("format") or "").strip() for medium in media if isinstance(medium, dict) and medium.get("format")}),
        "cover_art_url": _cover_art_url(release_id=release_id),
    }


def _browse_group_releases(release_group_mbid: str, section: str) -> list[dict[str, Any]]:
    cache_key = f"browse::{release_group_mbid}"
    cached = _best_release_cache_get(cache_key)
    if cached is not None:
        return list(cached.get("releases") or [])
    try:
        from api_clients import musicbrainz_http as _mb

        _drops_before = int(_mb.circuit_drop_count() or 0)
    except Exception:
        _drops_before = 0
    raw = _call_with_heartbeat(
        section,
        get_shared_mb_client().browse_releases_for_group,
        release_group_mbid,
        inc="media+labels",
        limit=100,
        log_context={"release_group_mbid": release_group_mbid},
    ) or []
    releases = [_release_summary(release) for release in raw if isinstance(release, dict)]
    try:
        from api_clients import musicbrainz_http as _mb

        _clean = (
            int(_mb.circuit_drop_count() or 0) == _drops_before
            and float(_mb.circuit_remaining_seconds() or 0.0) <= 0.0
        )
    except Exception:
        _clean = True
    if _clean:
        _best_release_cache_set(cache_key, {"releases": releases})
    return releases


def get_release_group_releases(release_group_mbid: str, include_track_counts: bool = False) -> dict[str, Any]:
    if not release_group_mbid:
        return {"success": False, "error": "release_group_mbid required", "releases": []}

    try:
        client = get_shared_mb_client()
        payload = _call_with_heartbeat(
            "release_group.releases",
            client.get_release_group,
            release_group_mbid,
            inc="releases",
            log_context={"release_group_mbid": release_group_mbid},
        ) or {}
        raw = payload.get("releases") or []
        releases = [_release_summary(release) for release in raw if isinstance(release, dict)]

        if include_track_counts and releases:
            try:
                browsed = client.browse_releases_for_group(
                    release_group_mbid, inc="media", limit=100,
                ) or []
            except TypeError:
                browsed = client.browse_releases_for_group(release_group_mbid) or []
            counts = {
                str(release.get("id")): _release_summary(release)
                for release in browsed
                if isinstance(release, dict) and release.get("id")
            }
            for release in releases:
                enriched = counts.get(str(release.get("id")))
                if not enriched:
                    continue
                release["track_count"] = enriched["track_count"]
                release["disc_count"] = enriched["disc_count"]
                release["formats"] = enriched["formats"]

        return {"success": True, "releases": releases, "release_count": len(releases)}
    except Exception as exc:
        return {"success": False, "error": _error(exc), "releases": []}


def _get_local_track_count(artist: str, album: str) -> int:
    """How many DISTINCT tracks this album holds — duplicates counted ONCE.

    ⚠️ A plain ``COUNT(*)`` counts ROWS, and a double download puts two rows on
    one album. This number feeds the "does the stored release still match this
    album?" guard below, which rejects a release when the local and MusicBrainz
    counts differ by >= 4 — so one duplicated track inflated the local count and
    could push a correct release past that threshold. The album then lost its
    release identity, and the missing-track comparison ran against the wrong
    release (or none), which is the reported "a duplicate makes it find extra
    tracks as missing".

    Distinctness is keyed on the same identity the duplicate detector uses:
    title + track artist + disc/track position. Two genuinely different songs
    keep their own row, so this does not merge real tracks.
    """
    try:
        from db.engine import db_session
        from sqlalchemy import text
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT COUNT(*) FROM ("
                    "  SELECT DISTINCT "
                    "    LOWER(TRIM(COALESCE(title, ''))), "
                    "    LOWER(TRIM(COALESCE(artist, ''))), "
                    "    COALESCE(TRIM(CAST(disc_number AS TEXT)), ''), "
                    "    COALESCE(TRIM(CAST(track_number AS TEXT)), '') "
                    "  FROM tracks "
                    "  WHERE LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist) "
                    "    AND LOWER(COALESCE(album, '')) = LOWER(:album)"
                    ") AS distinct_tracks"
                ),
                {"artist": artist, "album": album},
            ).fetchone()
            return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        return 0


def _fetch_library_tracks(artist: str, album: str) -> list[dict[str, Any]]:
    try:
        from db.engine import db_session
        from sqlalchemy import text
        with db_session() as session:
            rows = session.execute(
                text(_COMPARE_LIBRARY_TRACKS_SQL),
                {"artist": artist, "album": album},
            ).fetchall()
    except Exception as exc:
        from db.engine import DatabaseUnavailable, db_outage_retry_after, is_db_outage_active

        if isinstance(exc, DatabaseUnavailable):
            raise
        message = str(exc).lower()
        if (
            is_db_outage_active()
            or "database unavailable" in message
            or "recovering from a restart" in message
        ):
            raise DatabaseUnavailable(db_outage_retry_after()) from exc
        return []
    return [dict(zip(_LIBRARY_TRACK_COLUMNS, row)) for row in rows]


def get_musicbrainz_best_release(
    artist: str,
    album: str,
    release_group_mbid: str,
    *,
    purpose: str = "match",
) -> dict[str, Any]:
    """The best release in a group for one of TWO opposing questions.

    ⚠️⚠️ ``purpose`` IS NOT A KNOB FOR TASTE — THE TWO CALLERS WANT OPPOSITE
    ANSWERS, AND CONFLATING THEM BROKE ONE OF THEM.

    ``"match"`` (the default) — "which edition IS this album?" Used by the album
    page, metadata proposals and the scan. The answer should be the edition the
    files correspond to, so it uses the tolerance curve below: a couple of bonus
    tracks is the better answer, a live disc is not.

    ``"completeness"`` — "which edition should I MEASURE THE LIBRARY AGAINST, so
    that a whole missing disc can be seen?" Used by the missing-tracks feature.
    That question wants the LARGEST sensible pressing: a double-CD whose disc one
    was imported must resolve to the double, or the second disc can never be
    reported as missing at all:

        "When doing a Lookup MBID on the album page, it's not correctly pulling
         in the missing tracks for albums that are sometimes double cd and also
         longer single cd."

    Applying the match curve there is self-defeating — it picks the edition with
    nothing left to find. Both behaviours are correct for their own question;
    the defect was that only one could be expressed.
    """
    if not release_group_mbid:
        return {"success": False, "error": "No release-group MBID supplied"}

    result_key = (
        f"best::{purpose}::{release_group_mbid}::{str(artist).casefold().strip()}"
        f"::{str(album).casefold().strip()}"
    )
    cached_result = _best_release_cache_get(result_key)
    if cached_result is not None:
        return cached_result

    try:
        releases = _browse_group_releases(
            release_group_mbid, "release_group.best_release_browse"
        )
        releases.sort(key=lambda item: (not bool(item.get("date")), item.get("date") or ""))

        original_track_count = next(
            (_as_int(r.get("track_count"), 0) for r in releases if _as_int(r.get("track_count"), 0) > 0),
            None
        )

        if not releases:
            empty = {
                "success": True,
                "releases": [],
                "best_release": None,
                "confidence": 0,
                "local_track_count": None,
                "original_track_count": None,
            }
            _best_release_cache_set(result_key, empty)
            return empty

        expected_count = _get_local_track_count(artist, album)
        expected_count = expected_count if expected_count > 0 else None

        def score(item: dict[str, Any]) -> float:
            value = 0.0
            count = _as_int(item.get("track_count"), 0)

            # ⭐ THE COMPLETENESS QUESTION WANTS THE OPPOSITE ANSWER.
            #
            # "Which edition should I measure against so a missing disc is
            # visible?" — the LARGEST sensible pressing, so a double-CD whose
            # disc one was imported resolves to the double and the second disc
            # can be reported missing. The match curve below would pick the
            # edition with nothing left to find, which is the reported
            # "not correctly pulling in the missing tracks for albums that are
            # sometimes double cd and also longer single cd".
            #
            # ⚠️ SO THE TOLERANCE CEILING DOES **NOT** APPLY HERE. That ceiling
            # exists to stop a MATCH choosing a live disc; applying it to this
            # question re-created the very bug — measured: 12 local rows, editions
            # of 12 and 24, the ceiling rejected the 24 and picked the 12, so the
            # second disc stayed invisible. A double-CD is exactly twice the
            # folder and is exactly what this question must find.
            #
            # The bound is instead a MULTIPLE: a real second disc can double the
            # count, but a 40-track "Greatest Hits" against a 12-track album
            # (3.3x) is a different release and must not be measured against.
            if purpose == "completeness":
                if count <= 0:
                    value -= 1000.0
                elif expected_count:
                    ratio = count / float(expected_count)
                    if ratio <= _COMPLETENESS_MAX_RATIO:
                        # Inside the plausible band: MORE is better, because every
                        # track we do not hold is one the report can surface.
                        value += 500.0 + min(count - expected_count, 40) * 20.0
                    else:
                        # Too big to be a pressing of this album.
                        value += max(0.0, 200.0 - (ratio - _COMPLETENESS_MAX_RATIO) * 100.0)
                else:
                    value += 500.0 + float(count)
                if str(item.get("status") or "").casefold() == "official":
                    value += 50.0
                if _language_preference(item) == 0:
                    value += 40.0
                date_c = str(item.get("date") or "")
                if date_c[:4].isdigit():
                    value += max(0.0, 2100.0 - int(date_c[:4])) * 0.01
                if album and item.get("title"):
                    value += _similarity(album.casefold(), str(item["title"]).casefold()) * 30.0
                return value

            # ⭐⭐ QUALITY OVER QUANTITY: A TOLERANCE WINDOW, NOT RAW SIZE.
            #
            # This used to be ``count * 1000`` — an unbounded reward for having
            # MORE tracks than anything else. Combined with a text search that
            # matches on the album NAME, it meant a 40-track "Greatest Hits"
            # sharing an album's name beat the 12-track album that actually
            # matched, so a scan moved the album onto the compilation:
            #
            #     "some try to move to the incorrect release from an album to a
            #      compilation based on the name, even though the tracklist and
            #      release year are completely different"
            #
            # ``expected_count`` was already computed below and passed into this
            # closure — it was only ever used AFTERWARDS to report a confidence
            # number, never to pick. It is the strongest signal available (the
            # files actually on disk), so it now decides.
            #
            # ⚠️ SIMPLE CLOSENESS WOULD BE WRONG TOO. "Closest to the local
            # count" would prefer the plain 12-track edition over the 14-track
            # one — but a folder is usually an INCOMPLETE rip, so a release with
            # a small number of bonus tracks is the better answer and should win:
            #
            #     "I would like a version with bonus tracks recommended, but a
            #      large change with a lot of bonus tracks like a live disk, etc
            #      shouldn't be recommended over the base one."
            #
            # So the reward PEAKS a couple of tracks above the local count, and
            # then falls off a cliff. The shape is the whole point:
            #
            #     extra tracks   score    example
            #     ------------   -----    -------
            #     -1              480     release missing a track we own
            #      0              880     the base edition
            #     +1              960     base + 1 bonus track
            #     +2             1000     base + 2 bonus tracks   <- preferred
            #     +4              950     a generous deluxe
            #     +6              900     still "bonus tracks"
            #     +7              320     CLIFF: a live disc
            #    +12                0     live disc on a 12-track album
            #
            # The slopes are ASYMMETRIC on purpose: rising 60/step but falling
            # only 25/step. A bonus edition must never tie with the base one (a
            # tie is decided by MusicBrainz listing order, which is arbitrary),
            # and "+6 with bonus tracks" should still beat the plain base. Both
            # are satisfied while every bonus edition stays inside the window.
            #
            # A live disc roughly doubles the count, which is far past
            # ``_BONUS_TRACK_TOLERANCE``, so the base edition beats it even
            # though it is "smaller".
            if count > 0:
                if expected_count:
                    extra = count - expected_count
                    if extra < 0:
                        # The release lists FEWER tracks than the folder holds:
                        # it is missing something that is actually on disk. Not
                        # as damning as a live disc — loose bonus files in a
                        # folder are common — but it must lose to a release that
                        # accounts for what is there.
                        value += max(0.0, 600.0 + extra * 120.0)
                    elif extra <= _BONUS_TRACK_TOLERANCE:
                        # A handful of bonus tracks: the BETTER release. Peaks at
                        # _PREFERRED_BONUS_TRACKS, rises steeply to there and
                        # falls gently after, so every edition inside the window
                        # scores above the plain base.
                        if extra <= _PREFERRED_BONUS_TRACKS:
                            value += 1000.0 - (_PREFERRED_BONUS_TRACKS - extra) * 60.0
                        else:
                            value += 1000.0 - (extra - _PREFERRED_BONUS_TRACKS) * 25.0
                    else:
                        # A live disc / deluxe box: far more than the folder
                        # holds. Sharp cliff, so the base edition wins even
                        # though it is smaller — this is the reported pathology.
                        value += max(
                            0.0, 400.0 - (extra - _BONUS_TRACK_TOLERANCE) * 80.0
                        )
                else:
                    # No local tracklist to compare against. Fall back to a weak
                    # size term rather than the old dominating one: with no
                    # evidence of what the album should contain, a bigger release
                    # is marginally more likely to be the fuller edition, but it
                    # must not run away with the choice.
                    value += float(count)
            else:
                value -= 1000.0
            if str(item.get("status") or "").casefold() == "official":
                value += 50.0
            # English release preferred on an equal tracklist (tie-break, like
            # the single-disc bonus — below any tracklist difference).
            if _language_preference(item) == 0:
                value += 40.0
            date = str(item.get("date") or "")
            if date[:4].isdigit():
                value += max(0.0, 2100.0 - int(date[:4])) * 0.01
            if album and item.get("title"):
                value += _similarity(album.casefold(), str(item["title"]).casefold()) * 30.0
            # Same tracklist → prefer the practical digital edition, then CD,
            # then vinyl. The closeness term above still dominates (one track of
            # difference costs 250), so this never prefers an incomplete edition
            # over one that matches.
            value += _release_format_preference(item) * 5.0
            # ── ONE DISC WINS OVER MULTI-DISC ON THE SAME TRACKLIST ────────
            # A 2-disc repackaging and a 1-disc digital edition can expose the
            # same total number of tracks with the same names. The one-disc
            # edition is the practical target: the multi-disc one is usually a
            # reissue that splits the same album across media (and its disc
            # numbers are meaningless for a single-folder rip).
            #
            # +100 is deliberately BELOW the 250 penalty for one track of
            # difference, so it can only break an equal-track-count tie — it can
            # never save a release whose tracklist disagrees.
            disc_count = _as_int(item.get("disc_count"), 0)
            if disc_count == 1:
                value += 100.0
            elif disc_count > 1:
                value -= 10.0 * (disc_count - 1)
            return value

        best = max(releases, key=score)
        if expected_count is None:
            confidence = 0.5
        else:
            difference = abs(expected_count - _as_int(best.get("track_count"), 0))
            confidence = 1.0 if difference == 0 else max(0.0, 1.0 - difference * 0.2)

        result = {
            "success": True,
            "releases": releases,
            "best_release": best,
            "confidence": round(confidence, 2),
            "local_track_count": expected_count,
            "original_track_count": original_track_count,
        }
        _best_release_cache_set(result_key, result)
        return result
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def _titles_agree_for_pairing(library_title: Any, mb_title: Any) -> bool:
    library = Normalize_title_for_lookup(str(library_title or ""))
    musicbrainz = Normalize_title_for_lookup(str(mb_title or ""))
    if not library or not musicbrainz:
        return True
    if library == musicbrainz:
        return True
    if _title_adds_a_second_song(library, musicbrainz):
        return False
    return _similarity(library, musicbrainz) >= _TRACKLIST_PAIRING_TITLE_FLOOR


_TITLE_EXTENSION_TOKENS = frozenset({
    "live", "acoustic", "unplugged", "remix", "remixed", "remaster",
    "remastered", "demo", "instrumental", "orchestral", "karaoke",
    "version", "edit", "mix", "radio", "extended", "deluxe", "bonus",
    "mono", "stereo", "single", "album", "reissue", "anniversary", "edition",
    "and", "the", "of", "a", "de", "la",
})

_CREDIT_LEAD_TOKENS = frozenset({"feat", "featuring", "ft"})

#: Words that NAME a version of a song rather than the song itself.
#:
#: ⚠️ ``_TITLE_EXTENSION_TOKENS`` treats these as ignorable so that
#: "Song (Remastered)" and "Song" compare equal. That is right for deciding
#: whether two titles are the SAME SONG, and wrong for deciding WHICH VERSION a
#: file is. On a remix EP every file collapses to one lookup key, so the matcher
#: has to be able to tell them apart — which is what this set is for.
_VERSION_MARKER_TOKENS = frozenset({
    "sleigh", "sway", "sped", "speed", "up", "slow", "fast",
    "instrumental", "acoustic", "live", "remix", "remixed", "mix",
    "edit", "version", "ver", "demo", "orchestral", "symphonic",
    "karaoke", "acapella", "cappella", "extended", "radio",
    "mono", "stereo", "rehearsal", "alternate", "alt",
    "remaster", "remastered", "a", "b", "part", "pt",
})

#: Filler that carries no identity: articles and the "version"/"ver" suffix.
_VERSION_MARKER_NOISE = frozenset({"a", "b", "part", "pt", "ver", "version"})


def _version_marker_tokens(title: Any) -> frozenset[str]:
    """The version-defining words a title carries, e.g. ``{sleigh, ver}``.

    Used to keep two DIFFERENT versions of one song apart when their names
    collapse to the same lookup key. "Walkin On Water (Sleigh Ver.)" yields
    ``{sleigh}`` and the plain "Walkin On Water" yields ``{}`` - so the plain
    release track can no longer be paired with the Sleigh file.
    """
    text = Normalize_title_for_mbid_match(str(title or ""))
    return frozenset(
        token for token in text.split()
        if token in _VERSION_MARKER_TOKENS and token not in _VERSION_MARKER_NOISE
    )


def _version_markers_compatible(
    row_markers: frozenset[str],
    mb_markers: frozenset[str],
    *,
    release_is_live: bool = False,
) -> bool:
    """Whether a local row may take a release track with these version markers.

    A row with no markers, or with exactly the release track's markers, always
    fits. On a LIVE release the "(Live)" suffix on the file is not a marker for
    a different recording — every track on the release is live, and MusicBrainz
    routinely leaves the word out of the release titles — so the only
    difference allowed is that word.
    """
    if row_markers in (mb_markers, frozenset()):
        return True
    if release_is_live:
        return (row_markers - {"live"}) == (mb_markers - {"live"})
    return False


def _title_adds_a_second_song(norm_a: str, norm_b: str) -> bool:
    tokens_a = set(norm_a.split())
    tokens_b = set(norm_b.split())
    if not tokens_a or not tokens_b or tokens_a == tokens_b:
        return False
    if tokens_a < tokens_b:
        extra = tokens_b - tokens_a
    elif tokens_b < tokens_a:
        extra = tokens_a - tokens_b
    else:
        return False
    if extra & _CREDIT_LEAD_TOKENS:
        return False
    return bool(extra - _TITLE_EXTENSION_TOKENS)


def _lengths_agree_for_pairing(library_duration: Any, mb_duration: Any) -> bool | None:
    library = Track_duration_seconds(library_duration)
    musicbrainz = Track_duration_seconds(mb_duration)
    if library is None or musicbrainz is None:
        return None
    return abs(library - musicbrainz) <= length_tolerance_seconds()


def _track_number_pairing_allowed(
    library_title: Any,
    mb_title: Any,
    library_duration: Any,
    mb_duration: Any,
    *,
    release_is_live: bool = False,
) -> bool:
    if _titles_agree_for_pairing(library_title, mb_title):
        # ⚠️⚠️ A TITLE MATCH MUST NOT OUTRANK A CONTRADICTING LENGTH WHEN THE
        # TITLES DIFFER ONLY BY A VERSION MARKER.
        #
        # ``Normalize_title_for_lookup`` STRIPS the parenthesised qualifier, so
        #
        #     "Wicked Witch (slow version)"  -> wicked witch
        #     "Wicked Witch"                 -> wicked witch
        #
        # compare as an exact match and ``_title_adds_a_second_song`` says no,
        # because "version"/"edit"/"mix" are listed as ignorable extension
        # tokens. That is right for a title, and WRONG for an identity: on
        # "Touched by the Crimson King" only the regular copy existed locally
        # and the slow version was genuinely missing, and the matcher handed the
        # regular file to the slow version's slot — then offered to rename and
        # re-tag it. The user-visible result is "it tries to move the wrong one
        # to take its place", and the track that really is missing is never
        # reported.
        #
        # When the LOOKUP keys agree but the VERBATIM keys do not, the two
        # titles differ by exactly such a marker. That is a different recording
        # unless the release's own length confirms it, so the length decides.
        lookup_same = (
            Normalize_title_for_lookup(str(library_title or ""))
            == Normalize_title_for_lookup(str(mb_title or ""))
        )
        verbatim_differs = (
            Normalize_title_for_mbid_match(str(library_title or ""))
            != Normalize_title_for_mbid_match(str(mb_title or ""))
        )
        if lookup_same and verbatim_differs:
            # ⭐ A "(Live)" SUFFIX ON A LIVE RELEASE'S TRACK IS NOT A VERSION
            # MARKER. "Sequel (Live)" beside the live album's "Sequel" is the
            # same recording; the length CANNOT confirm it — a live take runs
            # to applause, and the rip and the release can differ by tens of
            # seconds. Without this the comparison refused the pairing and the
            # album page showed the track as "not in the release" beside a
            # phantom "Missing" row.
            if release_is_live:
                row_markers = _version_marker_tokens(library_title)
                mb_markers = _version_marker_tokens(mb_title)
                if (row_markers - {"live"}) == (mb_markers - {"live"}):
                    return True
            lengths = _lengths_agree_for_pairing(library_duration, mb_duration)
            if lengths is False:
                return False
        return True
    lengths = _lengths_agree_for_pairing(library_duration, mb_duration)
    if lengths is None:
        # ⚠️ A POSITION IS A TIE-BREAKER, NOT PROOF — but with neither a
        # disagreeing length nor a blank title there is nothing to contradict
        # it. Callers that CAN read the file (the Missing-tracks calculation)
        # pass the on-disk duration so a wrong recording at the number is not
        # mistaken for the release's track.
        return True
    return bool(lengths)


def _match_mb_tracks_to_library(
    mb_tracks: list[dict[str, Any]],
    library_tracks: list[dict[str, Any]],
    *,
    release_is_live: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    remaining = list(library_tracks)
    comparison: list[dict[str, Any]] = []

    def _disc_of(row: dict[str, Any]) -> str:
        return str(row.get("disc_number") or "1").strip() or "1"

    def _track_num_of(row: dict[str, Any]) -> str:
        return str(row.get("track_number") or "").split("/")[0].strip()

    def _matching_title(row: dict[str, Any]) -> str:
        """The row's title with a leading credited-artist prefix removed.

        A split/covers release stores the performer in the TITLE as well as the
        artist ("Trike Kill - Sk8er Boi (Avril Lavigne cover)"). Comparing the
        raw title to MB's "Sk8r Boi" failed, so the name match missed and the
        position fallback paired files with whatever the release had at that
        number — the reported "matching the wrong files". The same strip the
        queue cleaner uses is applied here, to the match key only; the display
        title and the rename diff keep the original.
        """
        title = str(row.get("title") or "")
        for artist in (row.get("artist"), row.get("album_artist")):
            stripped = Strip_credited_artist_prefix(artist, title)
            if stripped:
                return stripped
        return title

    for mb_track in mb_tracks:
        mb_disc = str(mb_track.get("mb_disc_number") or 1)
        mb_number = str(mb_track.get("mb_track_number") or "")
        mb_title = str(mb_track.get("mb_title") or "")
        mb_norm = Normalize_title_for_lookup(mb_title)
        mb_duration = mb_track.get("mb_duration")
        if mb_duration is None:
            mb_duration = mb_track.get("duration")

        # ⚠️⚠️ WHICH CANDIDATES ARE EVEN ALLOWED — AND IN WHAT ORDER.
        #
        # ``Normalize_title_for_lookup`` strips the parenthesised qualifier, so
        # every version of one song shares a lookup key:
        #
        #     "Walkin On Water (Sleigh Ver.)"   -> walkin on water
        #     "Walkin On Water (Sway Ver.)"     -> walkin on water
        #     "Walkin On Water (Sped Up Ver.)"  -> walkin on water
        #     "Walkin On Water (Instrumental)"  -> walkin on water
        #
        # Filtering that list by the length guard BEFORE preferring the verbatim
        # match loses the one file that actually names this version. Sway (228s)
        # and the plain track and the Instrumental are all 228s, so the guard
        # rejects nothing between them and the FIRST eligible row wins:
        # "Walkin On Water" was paired with the Sway file, then Sway with the
        # Instrumental, and the Instrumental was left unmatched — the reported
        # "keep trying to rename these".
        #
        # So rank FIRST: a row whose title matches INCLUDING the marker is the
        # right file for that slot, whatever the lengths say. Only when no row
        # names the marker does the length guard get to exclude anything.
        named: list[dict[str, Any]] = [
            row for row in remaining
            if mb_norm
            and Normalize_title_for_lookup(_matching_title(row)) == mb_norm
        ]
        mb_verbatim = Normalize_title_for_mbid_match(mb_title)
        named_verbatim = (
            [
                row for row in named
                if mb_verbatim
                and Normalize_title_for_mbid_match(_matching_title(row)) == mb_verbatim
            ]
            if named
            else []
        )
        match = None
        match_method = ""
        if named_verbatim:
            # The file names this exact version. Nothing else outranks that —
            # except the POSITION, when several rows spell the title the same
            # way. Twin rows ("My Mind's Eye" at 2 and at 10) are identical
            # verbatim, so only the number can tell them apart.
            positioned = [
                row for row in named_verbatim
                if mb_number
                and _disc_of(row) == mb_disc
                and _track_num_of(row) == mb_number
            ]
            match = (positioned or named_verbatim)[0]
            match_method = "title"
        else:
            # ⭐ NO FILE SPELLS THIS VERSION, SO COMPARE THE MARKERS.
            #
            # Length alone cannot separate these: on the "Walkin On Water"
            # remix EP the plain track, the Sway version and the Instrumental
            # were all 228s, so the length guard rejected nothing and the FIRST
            # eligible row won. The plain release track was paired with the Sway
            # file, Sway with the Instrumental, and the Instrumental was left
            # unmatched — so the page kept offering to rename correct files.
            #
            # A row that carries a DIFFERENT set of version words is a different
            # recording, whatever its length. Only rows whose markers match (or
            # which carry none) may take this slot.
            mb_markers = _version_marker_tokens(mb_title)
            allowed = [
                row for row in named
                if _version_markers_compatible(
                    _version_marker_tokens(_matching_title(row)),
                    mb_markers,
                    release_is_live=release_is_live,
                )
                and _track_number_pairing_allowed(
                    row.get("title"),
                    mb_title,
                    row.get("duration"),
                    mb_duration,
                    release_is_live=release_is_live,
                )
            ]
            if allowed:
                positioned = [
                    row for row in allowed
                    if mb_number
                    and _disc_of(row) == mb_disc
                    and _track_num_of(row) == mb_number
                ]
                match = (positioned or allowed)[0]
                match_method = "title"

        if match is None and mb_number:
            for row in remaining:
                if _disc_of(row) != mb_disc or _track_num_of(row) != mb_number:
                    continue
                if not _track_number_pairing_allowed(
                    row.get("title"),
                    mb_title,
                    row.get("duration"),
                    mb_duration,
                    release_is_live=release_is_live,
                ):
                    continue
                match = row
                match_method = "position"
                break

        if match is None:
            same_disc = [row for row in remaining if _disc_of(row) == mb_disc] or remaining
            best_row: dict[str, Any] | None = None
            best_score = 0.0
            for row in same_disc:
                row_norm = Normalize_title_for_lookup(_matching_title(row))
                if _title_adds_a_second_song(row_norm, mb_norm):
                    continue
                score = _similarity(row_norm, mb_norm)
                if score > best_score:
                    best_row, best_score = row, score
            if best_row is not None and best_score >= 0.55:
                # ⚠️ A NAME-ONLY fallback must not contradict a known length.
                # Without this guard a coincidental token overlap paired a
                # 4:05 file with a 3:04 recording, and the Compare then offered
                # to rename it — the reported "matching the wrong files".
                if _lengths_agree_for_pairing(
                    best_row.get("duration"), mb_duration
                ) is False:
                    best_row = None
                if best_row is not None:
                    match = best_row
                    match_method = "fuzzy"

        if match is not None:
            remaining.remove(match)

        entry: dict[str, Any] = {
            "mb_track_number": _as_int(mb_track.get("mb_track_number"), 0),
            "mb_disc_number": _as_int(mb_track.get("mb_disc_number"), 1),
            "mb_title": mb_title,
            "mb_recording_mbid": str(mb_track.get("mb_recording_mbid") or ""),
            "mb_duration": mb_track.get("mb_duration"),
            "mb_artist": str(mb_track.get("artist") or ""),
            "matched": match is not None,
            # How the pairing was found: "title" (name match), "position"
            # (same disc/number only) or "fuzzy" (weak name similarity).
            "match_method": match_method,
            # A pairing whose local name does NOT confirm the release title is
            # FLAGGED: the row is still shown for review (the user may want the
            # rename), but the UI marks it and the blind write paths (Align /
            # Link MBIDs) skip it instead of silently treating a mismatch as a
            # confirmed release track.
            "title_confirmed": False,
            "mismatch": False,
        }

        if match is not None:
            try:
                ignored = set(json.loads(match.get("mb_ignored_fields") or "[]") or [])
            except (TypeError, ValueError):
                ignored = set()

            library_title = str(match.get("title") or "")
            library_track_number = match.get("track_number")
            library_disc_number = match.get("disc_number")
            library_mbid = str(match.get("mbid") or "")
            library_duration = match.get("duration")

            diff_fields: list[str] = []
            # A confirmed cover's "(X Cover)" suffix is OUR annotation. The MB
            # title without it is the same song; a later cover-detection scan
            # owns the verdict, so the Compare must not report a title rename.
            #
            # ⚠️ Compare with the CREDIT-STRIPPED title: "Trike Kill - Sk8r Boi"
            # against MB's "Sk8r Boi" is the same song, and reporting the artist
            # prefix as a rename only proposes deleting information the artist
            # column already holds.
            titles_confirmed = Titles_match_for_review(
                _matching_title(match),
                mb_title,
                local_is_cover=bool(_as_int(match.get("is_cover"), 0)),
            )
            entry["title_confirmed"] = bool(titles_confirmed)
            entry["mismatch"] = not bool(titles_confirmed)
            if not titles_confirmed:
                diff_fields.append("title")
            if (
                str(library_track_number or "").split("/")[0].strip()
                != str(entry["mb_track_number"])
                and titles_confirmed
            ):
                diff_fields.append("track_number")
            if entry["mb_recording_mbid"] and library_mbid != entry["mb_recording_mbid"]:
                diff_fields.append("mbid")
            if str(library_disc_number or "1").strip() != str(entry["mb_disc_number"]):
                diff_fields.append("disc_number")

            library_duration_seconds = Track_duration_seconds(library_duration)
            mb_duration_seconds = Track_duration_seconds(entry["mb_duration"])
            entry["library_duration_seconds"] = library_duration_seconds
            entry["mb_duration_seconds"] = mb_duration_seconds
            entry["library_duration_display"] = Format_duration_mmss(library_duration)
            entry["mb_duration_display"] = Format_duration_mmss(entry["mb_duration"])

            if library_duration_seconds is not None and mb_duration_seconds is not None:
                if abs(library_duration_seconds - mb_duration_seconds) > length_tolerance_seconds():
                    diff_fields.append("duration")

            diff_fields = [field for field in diff_fields if field not in ignored]

            entry.update({
                "library_track_id": str(match.get("id") or ""),
                "library_title": library_title,
                "library_track_number": library_track_number,
                "library_disc_number": library_disc_number,
                "library_mbid": library_mbid,
                "library_duration": library_duration,
                "library_artist": str(match.get("artist") or ""),
                "diff_fields": diff_fields,
                "needs_update": bool(diff_fields),
            })
        else:
            entry.update({
                "library_track_id": "",
                "library_title": "",
                "library_track_number": None,
                "library_disc_number": None,
                "library_mbid": "",
                "library_duration": None,
                "library_artist": "",
                "diff_fields": [],
                "needs_update": False,
            })

        comparison.append(entry)

    extra_tracks = [
        {
            "library_track_id": str(row.get("id") or ""),
            "library_title": str(row.get("title") or ""),
            "library_track_number": row.get("track_number"),
            "library_disc_number": row.get("disc_number"),
        }
        for row in remaining
    ]

    return comparison, extra_tracks


def match_mb_tracks_to_files(
    release_metadata: dict[str, Any] | None,
    files: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not isinstance(release_metadata, dict) or not files:
        return []
    release_is_live = "live" in str(
        release_metadata.get("album_type") or ""
    ).casefold()

    def _track_number(value: Any) -> int | None:
        text = str(value).split("/")[0].strip() if value is not None else ""
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    def _disc_number(value: Any) -> int | None:
        text = str(value).split("/")[0].strip() if value is not None else ""
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    album_artist = str(release_metadata.get("artist") or "").strip()
    album_title = str(
        release_metadata.get("release_group_title")
        or release_metadata.get("release_title")
        or release_metadata.get("title")
        or ""
    ).strip()
    release_mbid = str(release_metadata.get("release_mbid") or "").strip()
    edition_year = str(release_metadata.get("release_year") or "").strip()
    original_year = str(
        release_metadata.get("original_year") or release_metadata.get("year") or ""
    ).strip()

    remaining = list(files)
    entries: list[dict[str, Any]] = []

    mb_tracks = [
        track
        for track in (release_metadata.get("tracks") or [])
        if isinstance(track, dict)
    ]

    def _identity(mb_track: dict[str, Any]) -> dict[str, Any]:
        mb_title = str(mb_track.get("mb_title") or mb_track.get("title") or "").strip()
        mb_number = mb_track.get("mb_track_number")
        if mb_number is None:
            mb_number = mb_track.get("track_number")
        mb_disc = mb_track.get("mb_disc_number")
        if mb_disc is None:
            mb_disc = mb_track.get("disc_number")
        return {
            "title": mb_title,
            "norm": Normalize_title_for_lookup(mb_title),
            "verbatim": Normalize_title_for_mbid_match(mb_title),
            "number": _track_number(mb_number),
            "number_raw": mb_number,
            "disc": _disc_number(mb_disc),
            "disc_raw": mb_disc,
            "duration": mb_track.get("mb_duration"),
        }

    identities = [_identity(track) for track in mb_tracks]
    chosen: list[dict[str, Any] | None] = [None] * len(mb_tracks)

    for index, identity in enumerate(identities):
        if not identity["norm"]:
            continue
        named = [
            candidate for candidate in remaining
            if Normalize_title_for_lookup(str(candidate.get("title") or ""))
            == identity["norm"]
        ]
        if not named:
            continue
        exact = (
            [
                candidate for candidate in named
                if identity["verbatim"]
                and Normalize_title_for_mbid_match(str(candidate.get("title") or ""))
                == identity["verbatim"]
            ]
            or named
        )
        positioned = (
            [
                candidate for candidate in exact
                if identity["number"] is not None
                and _track_number(candidate.get("track_number")) == identity["number"]
                and (
                    identity["disc"] is None
                    or _disc_number(candidate.get("disc_number")) is None
                    or _disc_number(candidate.get("disc_number")) == identity["disc"]
                )
                and _track_number_pairing_allowed(
                    candidate.get("title"),
                    identity["title"],
                    candidate.get("duration"),
                    identity["duration"],
                    release_is_live=release_is_live,
                )
            ]
            or exact
        )
        chosen[index] = positioned[0]
        remaining.remove(positioned[0])

    for index, identity in enumerate(identities):
        if chosen[index] is not None or identity["number"] is None:
            continue
        for candidate in remaining:
            if _track_number(candidate.get("track_number")) != identity["number"]:
                continue
            candidate_disc = _disc_number(candidate.get("disc_number"))
            if (
                identity["disc"] is not None
                and candidate_disc is not None
                and candidate_disc != identity["disc"]
            ):
                continue
            if not _track_number_pairing_allowed(
                candidate.get("title"),
                identity["title"],
                candidate.get("duration"),
                identity["duration"],
                release_is_live=release_is_live,
            ):
                continue
            chosen[index] = candidate
            remaining.remove(candidate)
            break

    for index, identity in enumerate(identities):
        if chosen[index] is not None or not identity["norm"]:
            continue
        best_candidate: dict[str, Any] | None = None
        best_score = 0.0
        for candidate in remaining:
            candidate_num = _track_number(candidate.get("track_number"))
            if (
                candidate_num is not None
                and identity["number"] is not None
                and candidate_num != identity["number"]
            ):
                continue
            score = _similarity(
                Normalize_title_for_lookup(str(candidate.get("title") or "")),
                identity["norm"],
            )
            if score > best_score:
                best_candidate, best_score = candidate, score
        if best_candidate is not None and best_score >= _TRACKLIST_TITLE_FLOOR:
            chosen[index] = best_candidate
            remaining.remove(best_candidate)

    for mb_track, identity, match in zip(mb_tracks, identities, chosen):
        mb_title = identity["title"]
        mb_number = identity["number_raw"]
        mb_disc = identity["disc_raw"]
        mb_disc_num = identity["disc"]

        entry: dict[str, Any] = {
            "mb_track_number": identity["number"],
            "mb_disc_number": mb_disc_num,
            "mb_title": mb_title,
            "mb_recording_mbid": str(
                mb_track.get("mb_recording_mbid") or mb_track.get("recording_mbid") or ""
            ).strip(),
            "matched": False,
            "file_path": "",
        }

        if match is None:
            entries.append(entry)
            continue

        file_artist = str(match.get("artist") or "").strip()
        resolved_artist = (
            str(mb_track.get("artist") or "").strip() or file_artist or album_artist
        )

        entry.update(
            {
                "matched": True,
                "file_path": str(match.get("file_path") or ""),
                "title": mb_title or str(match.get("title") or "").strip(),
                "artist": resolved_artist,
                "album": album_title,
                "album_artist": album_artist,
                "track_number": mb_number if mb_number is not None else match.get("track_number"),
                "disc_number": mb_disc if mb_disc is not None else match.get("disc_number"),
                "recording_mbid": entry["mb_recording_mbid"],
                "release_mbid": release_mbid,
                "release_year": edition_year,
                "originalyear": original_year or edition_year,
            }
        )

        for _source, _target in (
            ("musicbrainz_genres", "musicbrainz_genres"),
            ("writer", "writer"),
            ("work_mbid", "work_mbid"),
            ("original_cover_artist", "original_cover_artist"),
            ("original_title", "original_title"),
            ("iswc", "iswc"),
        ):
            _value = mb_track.get(_source)
            if _value not in (None, "", [], {}):
                entry[_target] = _value
        if mb_track.get("is_cover"):
            entry["is_cover"] = True

        entries.append(entry)

    return entries


def _title_present_in(
    title: str,
    candidates: list[str],
    floor: float = _TRACKLIST_TITLE_FLOOR,
) -> bool:
    normalised = Normalize_title_for_lookup(str(title or ""))
    if not normalised:
        return False
    for candidate in candidates:
        if not candidate:
            continue
        if _similarity(normalised, Normalize_title_for_lookup(candidate)) >= floor:
            return True
    return False

def matched_library_tracks(
    library_tracks: list[dict[str, Any]],
    mb_tracks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The library rows whose titles actually appear on the MusicBrainz release.

    ⭐ THE ROWS A RELEASE BINDING BELONGS ON.

    ``_persist_album_type_to_tracks`` used to fan the release-group / release
    MBID onto EVERY row of the album. A row that is not on the chosen release
    (an extra/bonus track, a wrong row) was then attached to a release it is
    not part of. The scan now fans the MBID only onto the rows matched here.
    """
    mb_titles = [
        str(track.get("mb_title") or "")
        for track in (mb_tracks or [])
        if isinstance(track, dict)
        and str(track.get("mb_title") or "").strip()
    ]
    if not mb_titles:
        return []
    return [
        track
        for track in library_tracks or []
        if isinstance(track, dict)
        and str(track.get("title") or "").strip()
        and _title_present_in(str(track.get("title") or ""), mb_titles)
    ]


def _tracklist_title_similarity(
    library_tracks: list[dict[str, Any]],
    mb_tracks: list[dict[str, Any]],
) -> float:
    if not library_tracks:
        return 0.0
    matched = matched_library_tracks(library_tracks, mb_tracks)
    return len(matched) / len(library_tracks)


def _tracklist_similarity_state(
    release_group_mbid: str,
    library_tracks: list[dict[str, Any]],
    artist: str = "",
    album: str = "",
    prefer_release_id: str | None = None,
) -> tuple[float | None, str]:
    """``(similarity, state)`` — ``similarity`` is ``None`` when the tracklist
    could not be READ.

    ⚠️ ``release_group_tracklist_similarity`` collapses two different answers
    into the same ``0.0``: "the release's tracklist is a different album" AND
    "the release/tracklist could not be fetched (MusicBrainz answered 503)".
    The album stage's tracklist guard used that 0.0 as a MISMATCH and refused
    to bind an otherwise good name match — the reported "release-group rejected
    by tracklist check tracklist_similarity=0.0" warnings fired during a 503
    burst, leaving the album unbound and re-checked on every later scan.

    ``state`` is ``"ok"`` when a real comparison was made, ``"no_input"`` when
    there is nothing to compare, and ``"release_unavailable"`` when the
    release (or its track titles) could not be obtained.
    """
    if not release_group_mbid or not library_tracks:
        return None, "no_input"

    # ⭐ FIRST: a release payload already persisted for this group.
    # The first lookup of a release (any scan, the album page, a download, the
    # missing-track pass) saves its payload in the database; confirming the
    # tracklist on a later scan then costs NO MusicBrainz request.
    metadata: dict[str, Any] | None = None
    if not str(prefer_release_id or "").strip():
        try:
            from db.repositories import release_payload_cache

            cached = release_payload_cache.get_cached_release_payload_by_group(
                release_group_mbid
            )
            if cached and cached.get("tracks"):
                metadata = cached
        except Exception:
            metadata = None

    if metadata is None:
        release_id = str(prefer_release_id or "").strip()
        if not release_id and artist and album:
            try:
                best = get_musicbrainz_best_release(artist, album, release_group_mbid)
            except Exception:
                best = {}
            if isinstance(best, dict):
                release_id = str(
                    ((best.get("best_release") or {}).get("id")) or ""
                ).strip()

        if not release_id:
            try:
                releases = _browse_group_releases(
                    release_group_mbid, "tracklist.verify_browse"
                )
            except Exception:
                return None, "release_unavailable"
            if not releases:
                return None, "release_unavailable"
            release_id = str(releases[0].get("id") or "").strip()
        if not release_id:
            return None, "release_unavailable"

        try:
            metadata = fetch_musicbrainz_release_metadata(release_id)
        except Exception:
            return None, "release_unavailable"
    if not metadata:
        return None, "release_unavailable"

    mb_titles = [
        str(track.get("mb_title") or "")
        for track in (metadata.get("tracks") or [])
        if isinstance(track, dict)
    ]
    if not mb_titles:
        return None, "release_unavailable"

    return (
        _tracklist_title_similarity(library_tracks, metadata.get("tracks") or []),
        "ok",
    )


def release_group_tracklist_similarity(
    release_group_mbid: str,
    library_tracks: list[dict[str, Any]],
    artist: str = "",
    album: str = "",
    prefer_release_id: str | None = None,
) -> float:
    similarity, _state = _tracklist_similarity_state(
        release_group_mbid,
        library_tracks,
        artist=artist,
        album=album,
        prefer_release_id=prefer_release_id,
    )
    return float(similarity) if similarity is not None else 0.0


def release_group_tracklist_passes(
    release_group_mbid: str,
    library_tracks: list[dict[str, Any]],
    floor: float | None = None,
    artist: str = "",
    album: str = "",
    prefer_release_id: str | None = None,
) -> tuple[bool, float]:
    threshold = _TRACKLIST_MATCH_FLOOR if floor is None else float(floor)
    similarity, _state = _tracklist_similarity_state(
        release_group_mbid,
        library_tracks,
        artist=artist,
        album=album,
        prefer_release_id=prefer_release_id,
    )
    if similarity is None:
        return False, 0.0
    return similarity >= threshold, similarity


def release_group_tracklist_verdict(
    release_group_mbid: str,
    library_tracks: list[dict[str, Any]],
    floor: float | None = None,
    artist: str = "",
    album: str = "",
    prefer_release_id: str | None = None,
) -> tuple[bool | None, float, str]:
    """``(passed, similarity, state)`` with a tri-state verdict.

    ``passed`` is ``None`` when the tracklist could not be READ (provider
    outage) — the caller must treat that as "unknown", not as a mismatch.
    """
    threshold = _TRACKLIST_MATCH_FLOOR if floor is None else float(floor)
    similarity, state = _tracklist_similarity_state(
        release_group_mbid,
        library_tracks,
        artist=artist,
        album=album,
        prefer_release_id=prefer_release_id,
    )
    if similarity is None:
        return None, 0.0, state
    return similarity >= threshold, similarity, state

def _album_mbid_role(artist: str, album: str, mbid: str) -> str:
    """Return ``"release"``, ``"release_group"`` or ``""`` from local rows.

    MusicBrainz release and release-group ids are both UUIDs, so the client
    cannot tell them apart syntactically. Local tracks usually store both
    columns; reading the role first avoids a guaranteed 404 on the wrong
    endpoint. A missing column set (old SQLite test schemas) degrades to "".
    """
    value = str(mbid or "").strip().lower()
    if not value:
        return ""
    try:
        from db.engine import db_session
        from sqlalchemy import text

        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT "
                    "  COALESCE(MAX(CASE "
                    "    WHEN LOWER(TRIM(COALESCE(musicbrainz_releasegroupid, ''))) = :mbid "
                    "    THEN 1 ELSE 0 END), 0) AS is_group, "
                    "  COALESCE(MAX(CASE "
                    "    WHEN LOWER(TRIM(COALESCE(NULLIF(musicbrainz_album_mbid, ''), "
                    "                              musicbrainz_albumid, ''))) = :mbid "
                    "    THEN 1 ELSE 0 END), 0) AS is_release "
                    "FROM tracks "
                    "WHERE LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))) = LOWER(:artist) "
                    "  AND LOWER(TRIM(COALESCE(album, ''))) = LOWER(:album)"
                ),
                {"mbid": value, "artist": str(artist or ""), "album": str(album or "")},
            ).first()
        if row is not None:
            is_group = int(row[0] or 0)
            is_release = int(row[1] or 0)
            if is_group:
                return "release_group"
            if is_release:
                return "release"
    except Exception:
        return ""
    return ""


def compare_musicbrainz_release(
    artist: str,
    album: str,
    release_group_mbid: str,
) -> dict[str, Any]:
    context = {
        "artist": artist,
        "album": album,
        "release_group_mbid": release_group_mbid,
    }
    try:
        from api_clients.musicbrainz_http import circuit_remaining_seconds

        # A breaker opened by background traffic must not fail a foreground
        # page action; browser work probes through it. Background traffic waits
        # for the breaker window in the HTTP client instead of returning empty.
        circuit_open = circuit_remaining_seconds() > 0
        try:
            from services.foreground_priority import is_foreground

            foreground = is_foreground()
        except Exception:
            foreground = False
        if circuit_open and foreground:
            Logger.debug("Foreground compare probing through open breaker")

        cached_group_payload: dict[str, Any] | None = None
        if release_group_mbid:
            try:
                from db.repositories import release_payload_cache

                cached_group_payload = release_payload_cache.get_cached_release_payload_by_group(
                    release_group_mbid, max_age_seconds=None
                )
            except Exception:
                cached_group_payload = None

        best_result: dict[str, Any] = {}
        if circuit_open and foreground and cached_group_payload:
            # Foreground action during an outage: reuse the cached release
            # instead of probing the failing provider again.
            mb_release = cached_group_payload
            release_id = str(
                mb_release.get("release_mbid")
                or cached_group_payload.get("release_id")
                or release_group_mbid
            )
            original_track_count = None
        else:
            client = get_shared_mb_client()
            mbid_role = _album_mbid_role(artist, album, release_group_mbid)
            is_group_mbid = mbid_role == "release_group"
            if mbid_role != "release" and callable(
                getattr(client, "get_release_group", None)
            ):
                if not is_group_mbid:
                    try:
                        group_probe = _call_with_heartbeat(
                            "compare.release_group_get",
                            client.get_release_group,
                            release_group_mbid,
                            inc="",
                            timeout=8.0,
                            log_context=context,
                        )
                    except Exception:
                        group_probe = None
                    if group_probe and group_probe.get("id"):
                        is_group_mbid = True
            direct = None
            if not is_group_mbid:
                try:
                    direct = _call_with_heartbeat(
                        "compare.direct_release_get",
                        client.get_release,
                        release_group_mbid,
                        inc="",
                        timeout=8.0,
                        log_context=context,
                    )
                except Exception:
                    direct = None

            # The existence check only confirms a concrete release. Background
            # callers wait for the breaker window inside the HTTP client, so only
            # a genuine empty result falls through to best-release resolution.
            if direct and direct.get("id"):
                release_id = release_group_mbid
            elif mbid_role == "release":
                # Local rows already confirm this is a concrete release id.
                # Browsing it as a release-group is a guaranteed 404 and
                # wasted a slow round-trip on every transient direct-fetch
                # failure (reported alongside 503s during provider outages).
                release_id = release_group_mbid
            else:
                best_result = get_musicbrainz_best_release(artist, album, release_group_mbid)
                release_id = str(
                    ((best_result or {}).get("best_release") or {}).get("id") or ""
                )
                if not release_id:
                    release_id = resolve_release_id(release_group_mbid)

            original_track_count = (best_result or {}).get("original_track_count")

            mb_release = fetch_musicbrainz_release_metadata(release_id)
            if not mb_release and cached_group_payload:
                mb_release = cached_group_payload
        if not mb_release:
            return {
                "success": False,
                "error": "Could not fetch MusicBrainz release data",
            }
        release_id = str(mb_release.get("release_mbid") or release_id)

        library_tracks = _fetch_library_tracks(artist, album)
        if not library_tracks:
            return {
                "success": False,
                "error": "No library tracks found for this album",
            }

        _release_is_live = "live" in str(
            mb_release.get("album_type") or ""
        ).casefold()
        comparison, extra_tracks = _match_mb_tracks_to_library(
            mb_release.get("tracks") or [],
            library_tracks,
            release_is_live=_release_is_live,
        )
        tracks_needing_update = sum(1 for entry in comparison if entry.get("needs_update"))
        mismatched_tracks = sum(1 for entry in comparison if entry.get("mismatch"))

        mb_year = str(mb_release.get("original_release_year") or mb_release.get("release_year") or "")

        result = {
            "success": True,
            "mb_title": str(mb_release.get("release_title") or ""),
            "mb_specific_release_title": str(mb_release.get("specific_release_title") or ""),
            "mb_release_group_title": str(mb_release.get("release_group_title") or ""),
            "mb_year": mb_year,
            "mb_original_release_year": str(mb_release.get("original_release_year") or ""),
            "mb_version_release_year": str(mb_release.get("version_release_year") or ""),
            "mb_artist": str(mb_release.get("artist") or ""),
            "mb_release_mbid": str(mb_release.get("release_mbid") or release_id),
            "mb_release_group_mbid": release_group_mbid,
            "release_group_mbid": release_group_mbid,
            "release_mbid": release_id,
            "mb_album_artist_mbid": str(mb_release.get("album_artist_mbid") or ""),
            "mb_albumtype": str(mb_release.get("album_type") or ""),
            "mb_disc_count": int(mb_release.get("disc_count") or 0),
            "mb_artist_credit": str(mb_release.get("artist_credit") or ""),
            "comparison": comparison,
            "extra_tracks": extra_tracks,
            "tracks_needing_update": tracks_needing_update,
            # Pairings whose local title does NOT confirm the release track
            # title (matched by position/fuzzy only). They are shown for
            # review but flagged, and the blind writers skip them.
            "mismatched_tracks": mismatched_tracks,
            "total_tracks": len(comparison),
            "mb_original_track_count": original_track_count,
        }
        return result
    except Exception as exc:
        from db.engine import DatabaseUnavailable

        if isinstance(exc, DatabaseUnavailable):
            Logger.warning(
                "MusicBrainz comparison skipped — database unavailable",
                artist=artist,
                album=album,
                release_group_mbid=release_group_mbid,
                error=_error(exc),
            )
            return {
                "success": False,
                "error": "Database unavailable — cannot compare library tracks",
            }
        Logger.debug(
            "MusicBrainz comparison failed",
            artist=artist,
            album=album,
            release_group_mbid=release_group_mbid,
            error=_error(exc),
        )
        return {"success": False, "error": "Could not fetch MusicBrainz release data"}


def _update_track_fields(track_id: str, fields: dict[str, Any]) -> None:
    if not track_id or not fields:
        return
    
    allowed_columns = _ALIGN_WRITABLE_FIELDS + _LINK_WRITABLE_FIELDS
    safe_fields = {k: v for k, v in fields.items() if k in allowed_columns}
    
    if not safe_fields:
        return

    from db.engine import db_session
    from sqlalchemy import text
    set_clause = ", ".join(f"{column} = :{column}" for column in safe_fields)
    params = dict(safe_fields)
    params["id"] = track_id
    with db_session() as session:
        session.execute(text(f"UPDATE tracks SET {set_clause} WHERE id = :id"), params)
        session.commit()

def link_album_mbids(artist: str, album: str, release_mbid: str) -> dict[str, Any]:
    if not release_mbid:
        return {
            "success": False,
            "error": 'No MusicBrainz release linked yet. Use "Lookup on MusicBrainz" first, then save.',
        }

    result = compare_musicbrainz_release(artist, album, release_mbid)
    if not result.get("success"):
        return result

    linked = 0
    already_linked = 0
    skipped_mismatched = 0
    for entry in result.get("comparison") or []:
        if not entry.get("matched"):
            continue
        # ⭐ A FLAGGED MISMATCH IS NOT LINKED. The pairing's own local title
        # does not confirm the release track (position/fuzzy match only), so
        # writing that recording MBID would claim a different song is this one.
        if entry.get("mismatch"):
            skipped_mismatched += 1
            continue
        new_mbid = entry.get("mb_recording_mbid")
        if not new_mbid:
            continue
        if entry.get("library_mbid") == new_mbid:
            already_linked += 1
            continue
        _update_track_fields(entry["library_track_id"], {"mbid": new_mbid})
        linked += 1

    unmatched = sum(1 for entry in result.get("comparison") or [] if not entry.get("matched"))

    return {
        "success": True,
        "linked": linked,
        "already_linked": already_linked,
        "unmatched": unmatched,
        "skipped_mismatched": skipped_mismatched,
        "extra_tracks": result.get("extra_tracks") or [],
        "total_tracks": result.get("total_tracks") or 0,
        "release_mbid": result.get("release_mbid"),
    }

def align_album_tracklist(artist: str, album: str, release_mbid: str) -> dict[str, Any]:
    if not release_mbid:
        return {
            "success": False,
            "error": 'No MusicBrainz release linked yet. Use "Lookup on MusicBrainz" first, then save.',
        }

    result = compare_musicbrainz_release(artist, album, release_mbid)
    if not result.get("success"):
        return result

    changes: list[dict[str, Any]] = []
    aligned = 0
    skipped_mismatched = 0
    for entry in result.get("comparison") or []:
        if not entry.get("matched") or not entry.get("needs_update"):
            continue
        # ⭐ FLAGGED MISMATCHES ARE NOT RENAMED OR RENUMBERED. The pairing's own
        # local title does not confirm the release track (position/fuzzy match
        # only), so a blind title/number write would relabel a different song.
        # Such rows stay visible for review; the user applies them explicitly.
        if entry.get("mismatch"):
            skipped_mismatched += 1
            continue

        diff_fields = entry.get("diff_fields") or []
        fields: dict[str, Any] = {}
        if "title" in diff_fields:
            fields["title"] = entry["mb_title"]
        if "track_number" in diff_fields:
            fields["track_number"] = str(entry["mb_track_number"])

        if not fields:
            continue

        fields["disc_number"] = str(entry.get("mb_disc_number") or 1)

        _update_track_fields(entry["library_track_id"], fields)
        changes.append({
            "library_track_id": entry["library_track_id"],
            "old_title": entry.get("library_title"),
            "new_title": fields.get("title", entry.get("library_title")),
            "old_track_number": entry.get("library_track_number"),
            "new_track_number": fields.get("track_number", entry.get("library_track_number")),
        })
        aligned += 1

    unmatched = sum(1 for entry in result.get("comparison") or [] if not entry.get("matched"))

    return {
        "success": True,
        "aligned": aligned,
        "unmatched": unmatched,
        "skipped_mismatched": skipped_mismatched,
        "changes": changes,
        "extra_tracks": result.get("extra_tracks") or [],
        "total_tracks": result.get("total_tracks") or 0,
        "release_mbid": result.get("release_mbid"),
    }

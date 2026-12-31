"""
Cover song detection module — implementation class.

Detects cover songs by analyzing songwriter/composer data from MusicBrainz,
then attributes the original artist and updates track metadata accordingly.

Rebuilt with the following corrections:

- ``_detect_via_isrc`` and ``_detect_via_recording_relation`` returned bare
  ``{artist, year, confidence}`` dicts, which ``_build_update`` then indexed
  with ``result["track_id"]``. Every successful high-confidence detection
  raised ``KeyError`` and aborted the whole album. Both paths now return
  fully-formed results.
- ``_resolve_recording_mbid`` called ``search_recordings(recording=..., artist=...)``
  while the client takes a positional Lucene query, so it raised ``TypeError``
  inside a bare ``except`` and always returned ``None``. All searches now use
  one escaped query-string form.
- Cover relation chains are followed to the root, so a cover of a cover
  resolves to the true original rather than the intermediate version.
- ``_find_original_recording`` shared ``earliest``/``earliest_year`` between
  writer-verified and unverified candidates, letting an unverified earlier
  recording overwrite a verified match. The buckets are now separate and
  writer-verified always wins.
- Work-relation candidates are filtered by relation type and cover annotation,
  because every cover of a song links to the same work as the original.
- ``_fetch_writers_from_musicbrainz`` called ``get_release(work_id)``; it now
  calls ``get_work``.
- Cover hints are read from the track title only. Reading the album title
  applied one hint to every track on the album.
- ``is_cover`` matched "cover" as a substring ("Cover Me", "Undercover").
- Writer-detected covers passed the writer-info dict to ``_build_update``,
  so ``file_path`` was always ``None`` and file tags were never written.
- The module-level release cache is bounded and no longer caches failures.
- Originals covered by later artists (e.g. AFI's "Totalimmortal" covered by
  The Offspring, or "The Boy Who Destroyed the World" covered by Punk Goes
  8-Bit) no longer get flipped into covers of their own cover bands:
  - ``_detect_via_work_id`` checks if the performer (or a band member / alias)
    wrote the work, seeds ``performer_key`` with the track's known release year,
    and treats same-or-earlier performer year as a conclusive negative.
  - ``_original_by_writer`` tracks when the performer is a writer-linked
    candidate and aborts if the performer recorded it first.
  - ``_find_original_recording`` and ``_earliest_work_recording`` track the
    performer's own earliest recording year and exclude candidates flagged
    with cover work relations.
  - ``_get_band_members`` no longer caches empty lists on transient failures.
  - ``_clear_unconfirmed_verdicts`` also strips stale ``(X Cover)`` suffixes
    from both the DB title and the audio file's TITLE tag when clearing a
    false cover verdict, and deletes the file's ``IS_COVER`` /
    ``ORIGINAL_COVER_ARTIST`` tags so a later Navidrome import cannot restore
    the flag.
"""

from __future__ import annotations

import copy
import json
import logging
import random
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable

import structlog

from api_clients.musicbrainz_http import escape_lucene_special_chars
from services.enrichment.musicbrainz_service import get_shared_mb_client
from db.repositories.cover_detection_repository import (
    apply_cover_metadata_batch,
    get_track_genres,
    get_track_writers_from_db,
    is_common_writer_for_artist,
    track_has_original_by_artist,
    writer_coverage_for_artist,
)
from helpers.musicbrainz_helpers import (
    artist_from_credit,
    extract_cover_work_ids,
    extract_work_ids,
    year_from_recording,
)
from helpers.normalization_service import (
    canonical_track_title,
    is_track_artist_placeholder,
    names_match,
    normalize_unicode_punctuation,
    normalize_writer_credits,
)

logger = structlog.get_logger(__name__)
# NOTE: the module used to force itself to DEBUG here regardless of the
# configured level, flooding the file logs on every scan. Verbosity now
# follows the global logging config like every other module.

# Matches a trailing "(X Cover)" annotation in a track title.
_COVER_SUFFIX_RE = re.compile(r"\s*\([^)]+\s+cover\)\s*$", re.IGNORECASE)

#: Acts whose name in "(X Cover)" names the COVER ARTIST, not the original.
#: "Hey Ya! (Kidz Bop Cover)" means a Kidz Bop performance, not a cover OF
#: Kidz Bop; treating the annotation as an original-artist hint produced
#: "originally by Kidz Bop".
_COVER_ACT_HINT_RE = re.compile(
    r"\b(?:"
    r"kidz\s*bop|"
    r"peter\s+hollens|"
    r"lindsey\s+stirling|"
    r"jonathan\s+young|"
    r"caleb\s+hyles|"
    r"leo\s+moracchioli|"
    r"boyce\s+avenue|"
    r"walk\s+off\s+the\s+earth|"
    r"scott\s+bradlee|"
    r"vitamin\s*string\s*quartet|"
    r"rockabye\s*baby|"
    r"postmodern\s*jukebox|"
    r"the\s*piano\s*guys|"
    r"8[-\s]?bit|"
    r"piano\s*tribute|"
    r"tribute\s*(?:band|players)|"
    r"lullaby\s*(?:players|renditions)|"
    r"cover\s*(?:band|project)"
    r")\b",
    re.IGNORECASE,
)


def _recording_query_titles(title: str) -> list[str]:
    """MusicBrainz query forms for a library title, most-canonical first.

    MusicBrainz is queried with a quoted Lucene *phrase*, so every token in the
    supplied text must appear in the recording's title. A library title that
    carries a ``(X Cover)`` annotation, a ``- Version`` suffix or a trailing
    ``— Artist`` therefore matches **nothing** — reported on the *Spotify -
    Metal Covers* compilation, where "Doomed (Bring Me the Horizon Cover)" and
    "Everytime We Touch - TEKKNO Version" both returned zero recordings while
    the bare song titles returned the exact recordings.

    The first variant strips bracketed annotations and a dash-delimited suffix
    (the same annotations ``canonical_track_title`` drops, but case-preserving
    so the emitted query stays readable in logs). The raw folded title is kept
    as a fallback for titles whose brackets are part of the real name.
    """
    text = normalize_unicode_punctuation(str(title or "").strip())
    if not text:
        return []

    cleaned = re.sub(r"\[[^\]]*\]", " ", text)
    cleaned = re.sub(r"\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\s+-\s+.*$", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    variants: list[str] = []
    for value in (cleaned, text):
        value = re.sub(r"\s+", " ", value or "").strip()
        if value and value.casefold() not in {v.casefold() for v in variants}:
            variants.append(value)
    return variants


# Word-boundary "cover" match, used instead of a bare substring test so that
# "Cover Me", "Undercover" and "Discover" are not treated as annotations.
_COVER_WORD_RE = re.compile(
    r"\((?:[^)]+\s+)?cover\)|\bcover\s+of\b|\boriginally\s+by\b",
    re.IGNORECASE,
)

# =============================================================================
# THREAD-SAFE SHARED CACHE
# =============================================================================
_CACHE_LOCK = threading.Lock()
_RELEASE_TRACKLIST_CACHE: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_RELEASE_TRACKLIST_CACHE_MAX = 512

# Compilation artist names used to decide when per-track-artist lookups are needed.
_COMPILATION_ARTIST_NAMES = frozenset({
    "various artists", "various", "v/a", "va", "compilation", "soundtrack",
})

# Maximum cover-relation hops followed when resolving a cover of a cover.
_MAX_COVER_CHAIN_DEPTH = 6

# Maximum candidate recordings inspected during a work/title search.
_MAX_CANDIDATE_INSPECTIONS = 12

#: Per-detector-instance cap for the cached work -> recordings browse.
_WORK_RECORDING_CACHE_MAX = 64

#: Sentinel so a cached EMPTY browse (inconclusive) is not re-fetched.
_MISS = object()

#: Process-wide artist lookups shared by every per-album detector instance.
#: The instance caches only span one album/pass, so the same artist (and the
#: same artist-rel payload) was re-searched for every album in a scan.
_ARTIST_LOOKUP_CACHE_TTL_SECONDS = 6 * 60 * 60
_ARTIST_LOOKUP_CACHE_MAX = 2048
_PROCESS_ARTIST_RELS_CACHE: "OrderedDict[str, tuple[float, list[dict[str, str]]]]" = OrderedDict()
_PROCESS_BAND_MEMBERS_CACHE: "OrderedDict[str, tuple[float, list[str]]]" = OrderedDict()
_ARTIST_CACHE_LOCK = threading.Lock()


def _artist_cache_get(cache: "OrderedDict[str, tuple[float, Any]]", key: str) -> Any:
    now = time.monotonic()
    with _ARTIST_CACHE_LOCK:
        entry = cache.get(key)
        if entry is None:
            return _MISS
        cached_at, value = entry
        if now - cached_at >= _ARTIST_LOOKUP_CACHE_TTL_SECONDS:
            cache.pop(key, None)
            return _MISS
        cache.move_to_end(key)
        return copy.deepcopy(value)


def _artist_cache_set(cache: "OrderedDict[str, tuple[float, Any]]", key: str, value: Any) -> None:
    with _ARTIST_CACHE_LOCK:
        cache[key] = (time.monotonic(), copy.deepcopy(value))
        cache.move_to_end(key)
        while len(cache) > _ARTIST_LOOKUP_CACHE_MAX:
            cache.popitem(last=False)


def _clear_process_artist_caches() -> None:
    with _ARTIST_CACHE_LOCK:
        _PROCESS_ARTIST_RELS_CACHE.clear()
        _PROCESS_BAND_MEMBERS_CACHE.clear()


_WRITER_RELATION_TYPES = frozenset({"composer", "writer", "lyricist"})


def _mb_circuit_drops_raw() -> int:
    """The MusicBrainz circuit breaker's running drop counter."""
    try:
        from api_clients.musicbrainz_http import circuit_drop_count

        return max(0, int(circuit_drop_count() or 0))
    except Exception:
        return 0


#: Raw circuit drop count, used by ``_mb_call`` to detect that its own request
#: received a 5xx (the HTTP client returns an empty payload). Other callers
#: read ``CoverDetector._drops_seen`` so a recovered transient 5xx does not
#: look like an incomplete provider outage.
_raw_mb_circuit_drops = _mb_circuit_drops_raw
#: Backwards-compatible alias used by existing callers/tests.
_mb_circuit_drops = _mb_circuit_drops_raw


def _mb_circuit_remaining() -> float:
    """Seconds until the MusicBrainz breaker closes (0 when closed)."""
    try:
        from api_clients.musicbrainz_http import circuit_remaining_seconds

        return max(0.0, float(circuit_remaining_seconds() or 0.0))
    except Exception:
        return 0.0


#: Bounded inline retries for one transient lookup failure while the circuit
#: breaker is CLOSED. When the breaker is open the failure is queued instead.
_INLINE_COVER_RETRY_ATTEMPTS = 2
_INLINE_COVER_RETRY_BASE_SECONDS = 0.1
#: Hard budget on inline retry sleeps per album pass: a flaky provider cannot
#: turn into a quiet_seconds blowout / stalled scan; remaining failures go to
#: the durable retry queue instead.
_INLINE_COVER_RETRY_PASS_BUDGET = 8


def _inline_retry_delay(attempt: int) -> float:
    delay = min(
        _INLINE_COVER_RETRY_BASE_SECONDS * (2 ** max(0, int(attempt))),
        2.0,
    )
    return delay + random.uniform(0.0, max(0.02, delay * 0.25))


def _is_transient_mb_error(exc: BaseException) -> bool:
    """Only provider/transport failures are retried inline.

    Stub/programming errors (``AttributeError``, ``TypeError``, bad arguments)
    are permanent and must fail once immediately instead of burning retries.
    """
    if isinstance(exc, (AttributeError, TypeError, KeyError, ValueError)):
        return False
    name = type(exc).__name__.casefold()
    text = str(exc or "").casefold()
    return any(
        needle in name or needle in text
        for needle in (
            "timeout", "timed out", "connection", "transport", "network",
            "503", "502", "504", "500", "temporarily", "busy", "unavailable",
            "remote", "reset", "http",
        )
    ) or isinstance(exc, (ConnectionError, TimeoutError, OSError))


def _extract_track_year(track: dict[str, Any]) -> int | None:
    """Extract a valid 4-digit release year from a track dict, if present."""
    for field in ("original_year", "year", "release_year", "date", "release_date"):
        raw = track.get(field)
        if not raw:
            continue
        s = str(raw).strip()
        if len(s) >= 4 and s[:4].isdigit():
            yr = int(s[:4])
            if 1900 <= yr <= 2100:
                return yr
    return None


def _cache_release(release_mbid: str, release: dict[str, Any]) -> None:
    """Store a release tracklist, bounding the shared cache."""
    if not release_mbid or not release:
        return
    with _CACHE_LOCK:
        _RELEASE_TRACKLIST_CACHE[release_mbid] = release
        _RELEASE_TRACKLIST_CACHE.move_to_end(release_mbid)
        while len(_RELEASE_TRACKLIST_CACHE) > _RELEASE_TRACKLIST_CACHE_MAX:
            _RELEASE_TRACKLIST_CACHE.popitem(last=False)


def _cached_release(release_mbid: str) -> dict[str, Any] | None:
    if not release_mbid:
        return None
    with _CACHE_LOCK:
        release = _RELEASE_TRACKLIST_CACHE.get(release_mbid)
        if release is not None:
            _RELEASE_TRACKLIST_CACHE.move_to_end(release_mbid)
        return release


_REL_LIST_KEY = {
    "recording": "recording-relation-list",
    "work": "work-relation-list",
    "artist": "artist-relation-list",
    "release": "release-relation-list",
    "release_group": "release_group-relation-list",
}


def _ngs_relations(entity: Any, _depth: int = 0) -> Any:
    """Give a MusicBrainz JSON entity the relation keys this module reads.

    ⚠️⚠️ THE REASON COVER DETECTION FOUND NOTHING. This module was written
    against the musicbrainzngs XML shape (``recording-relation-list``,
    ``work-relation-list``, ``artist-relation-list``, ``attribute-list``), but
    the shared client returns the JSON web service, which puts EVERY relation
    in one ``relations`` list tagged with ``target-type`` (see
    ``musicbrainz_service``, which reads ``recording.get("relations")``). So
    every relation lookup here read an empty list: no "cover of" recording
    relation, no work relation, no writers — the reported "0/20 settled" after
    every step, even for Feuerschwanz's "Gangnam Style", which MusicBrainz
    states is a "cover recording of 강남스타일".

    Builds the ngs-style lists from ``relations`` (keeping ``relations``
    intact) and recurses into the nested work/recording/artist, so both shapes
    and both helper styles work. Entities already in ngs shape pass through.
    Returns a COPY; the input is never mutated (it may be a cached object).
    """
    if not isinstance(entity, dict) or _depth > 3:
        return entity
    out = dict(entity)
    relations = out.get("relations")
    if not isinstance(relations, list):
        return out
    buckets: dict[str, list[dict[str, Any]]] = {}
    normalised: list[dict[str, Any]] = []
    for rel in relations:
        if not isinstance(rel, dict):
            continue
        rel = dict(rel)
        attrs = rel.get("attributes")
        if isinstance(attrs, list) and "attribute-list" not in rel:
            rel["attribute-list"] = list(attrs)
        target_type = str(rel.get("target-type") or "").strip().replace("-", "_")
        if not target_type:
            for candidate in ("recording", "work", "artist", "release"):
                if isinstance(rel.get(candidate), dict):
                    target_type = candidate
                    break
        nested = rel.get(target_type.replace("_", "-")) if target_type else None
        if isinstance(nested, dict):
            rel[target_type.replace("_", "-")] = _ngs_relations(nested, _depth + 1)
        key = _REL_LIST_KEY.get(target_type)
        if key:
            buckets.setdefault(key, []).append(rel)
        normalised.append(rel)
    out["relations"] = normalised
    for key, rels in buckets.items():
        if not out.get(key):
            out[key] = rels
    return out


def _rel_attributes(rel: dict[str, Any]) -> set[str]:
    raw = rel.get("attribute-list") or rel.get("attributes") or []
    if isinstance(raw, str):
        raw = [raw]
    return {str(a).strip().casefold() for a in raw if str(a).strip()}


def _cover_work_ids_local(recording: dict[str, Any]) -> set[str]:
    """Works this recording is a COVER performance of ("cover recording of").

    Read directly from the relation attributes, in either shape, so the
    verdict never depends on which shape ``extract_cover_work_ids`` expects.
    """
    found: set[str] = set()
    rec = _ngs_relations(recording)
    for rel in (rec or {}).get("work-relation-list") or []:
        if not isinstance(rel, dict):
            continue
        if str(rel.get("type") or "").strip().casefold() not in {"performance", "recording of"}:
            continue
        if "cover" not in _rel_attributes(rel):
            continue
        work_id = str((rel.get("work") or {}).get("id") or "").strip()
        if work_id:
            found.add(work_id)
    return found


def _work_ids_local(recording: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    rec = _ngs_relations(recording)
    for rel in (rec or {}).get("work-relation-list") or []:
        if not isinstance(rel, dict):
            continue
        work_id = str((rel.get("work") or {}).get("id") or "").strip()
        if work_id:
            found.add(work_id)
    return found


def _all_cover_work_ids(recording: dict[str, Any]) -> set[str]:
    ids = _cover_work_ids_local(recording)
    try:
        ids |= set(extract_cover_work_ids(recording) or ())
    except Exception:
        pass
    return ids


def _all_work_ids(recording: dict[str, Any]) -> set[str]:
    ids = _work_ids_local(recording)
    try:
        ids |= set(extract_work_ids(recording) or ())
    except Exception:
        pass
    return ids


def _release_date_key(rec: dict[str, Any]) -> str:
    """Earliest known release date as a sortable "YYYY-MM-DD" string.

    Comparing YEARS alone tied two 1997 recordings of "My Heart Will Go On"
    and two 2013 recordings of "Wake Me Up", and each tie went to the wrong
    artist. A missing month/day sorts last within its year; no date at all
    sorts after everything ("9999-99-99").
    """
    dates: list[str] = []
    for value in (rec.get("first-release-date"), rec.get("date")):
        if value:
            dates.append(str(value))
    for rel in rec.get("releases") or []:
        if isinstance(rel, dict) and rel.get("date"):
            dates.append(str(rel["date"]))
    keys: list[str] = []
    for d in dates:
        d = d.strip()
        if len(d) >= 4 and d[:4].isdigit():
            parts = (d.split("-") + ["99", "99"])[:3]
            parts = [p.zfill(2) if i else p for i, p in enumerate(parts)]
            keys.append("-".join(parts))
    return min(keys) if keys else "9999-99-99"


def _undated(key: str) -> bool:
    return key.startswith("9999")


def log_unified_safe(message: str) -> None:
    """Write to the scan log the operator watches; never raises."""
    try:
        from helpers.logging_config import log_unified

        log_unified(message)
    except Exception:
        logger.info(message)


def _has_cover_annotation(title: str) -> bool:
    return bool(_COVER_SUFFIX_RE.search(title or ""))


def _cover_suffix_artist(title: str) -> str:
    """The artist named by a trailing ``"(X Cover)"`` suffix, or ``""``."""
    match = re.search(r"\(([^)]+?)\s+cover\)\s*$", str(title or ""), re.IGNORECASE)
    return str(match.group(1)).strip() if match else ""


def _titles_match(left: str, right: str) -> bool:
    """Canonical title equality, or one side being a prefix of the other."""
    lt = canonical_track_title(left)
    rt = canonical_track_title(right)
    if not lt or not rt:
        return False
    return lt == rt or lt.startswith(rt) or rt.startswith(lt)


def _titles_match_exact(left: str, right: str) -> bool:
    """Canonical title EQUALITY — never a prefix.

    ``canonical_track_title`` already strips ``(…)``, ``[…]`` and `` - …``
    suffixes, so genuine version/edition variants still compare equal. A PREFIX
    is deliberately rejected: ``"Smooth"`` is a prefix of ``"Smooth Criminal"``,
    and that prefix rule allowed Santana's different song to be taken as the
    recording (and so the original) of "Smooth Criminal" — the reported
    "Smooth Criminal (Santana Cover)" that survived even a forced track-page
    detection. Identity checks are about THE SAME SONG; prefix tolerance belongs
    only to album/series name matching.
    """
    lt = canonical_track_title(left)
    rt = canonical_track_title(right)
    if not lt or not rt:
        return False
    if lt == rt:
        return True
    # Punctuation/spacing-only spelling differences are the same title:
    # Halocene's "Sleep Talk" is MusicBrainz's "Sleeptalk". A prefix is still
    # rejected, so "Smooth" != "Smooth Criminal".
    def _compact(value: str) -> str:
        folded = normalize_unicode_punctuation(value).casefold()
        return re.sub(r"[^a-z0-9]+", "", folded)

    lc = _compact(lt)
    rc = _compact(rt)
    return bool(lc) and lc == rc


def _same_artist(left: str, right: str) -> bool:
    """True when two credits name the same artist.

    ``names_match`` alone is not enough for the self-credit guard: it is
    punctuation- and accent-SENSITIVE, so a diacritic difference in the SAME
    name ("Ünloco" in the library vs "Unloco" on MusicBrainz) compared as two
    different artists and the track was recorded as a cover of itself. The
    Unicode-punctuation fold plus a diacritic fold (``normalize_string``)
    closes that without merging genuinely different names.
    """
    if not left or not right:
        return False
    if names_match(left, right):
        return True
    try:
        from helpers.normalization_service import normalize_string

        _l = normalize_string(normalize_unicode_punctuation(left))
        _r = normalize_string(normalize_unicode_punctuation(right))
        return bool(_l) and _l == _r
    except Exception:
        return False


#: Album-level artist values that name a COMPILATION rather than a performer.
#: NOT redefined here — ``is_track_artist_placeholder`` owns that list, and this
#: module already had a second copy (``_COMPILATION_ARTIST_NAMES``) that had
#: drifted from it. One list, one source of truth.


def _recording_has_own_release(rec: dict[str, Any], artist: str) -> bool:
    """Does the recording appear on a release credited to *artist* itself?

    ⭐ THE "FIRST COMMERCIAL RELEASE" SIGNAL. A genuine original is normally on
    the artist's own single/studio album; karaoke, tribute and Euro-house covers
    appear only on Various Artists compilations. On a huge work (320 recordings)
    the earliest DATED recording is routinely one of those covers — "My Heart
    Will Go On" returned "Deja Vu" (1998, "Mega Hits Dance Party") and then
    "WorldStar Music" — while Céline Dion's true original sits on her own album.
    Ranking an artist-owned release above an earlier compilation cover fixes
    that without weakening the composer-vs-performer rule.
    """
    artist = str(artist or "").strip()
    if not artist or is_track_artist_placeholder(artist):
        return False
    for rel in rec.get("releases") or []:
        if not isinstance(rel, dict):
            continue
        rel_artist = artist_from_credit(rel.get("artist-credit") or [])
        if (
            rel_artist
            and not is_track_artist_placeholder(rel_artist)
            and _same_artist(rel_artist, artist)
        ):
            return True
    return False


def _recording_has_single_release(rec: dict[str, Any], artist: str = "") -> bool:
    """Is this recording on a release whose release group is a SINGLE?

    ⭐ THE STRONGEST "ORIGINAL" SIGNAL after an explicit cover relation. A cover
    is normally based on a song that HAD a single release, and that single is
    the original artist's ("My Heart Will Go On" — Céline Dion, 1997 Single).
    Deep-cut covers do not have one: Davy Spillane's recording exists only on
    "The Sea of Dreams" (Album / Compilation); Jeff Leyton's only on his album;
    Deja Vu / WorldStar Music only on Various Artists compilations.

    When ``artist`` is given, the single must be credited to that artist — a
    cover artist's own single must not masquerade as the original's.
    """
    artist = str(artist or "").strip()
    for rel in rec.get("releases") or []:
        if not isinstance(rel, dict):
            continue
        group = rel.get("release-group") or {}
        if str(group.get("primary-type") or "").strip().casefold() != "single":
            continue
        if artist:
            rel_artist = artist_from_credit(rel.get("artist-credit") or [])
            if rel_artist and not _same_artist(rel_artist, artist):
                continue
        return True
    return False


def comparison_artist(track: dict[str, Any], album_artist: str) -> str:
    """The artist this row's cover verdict must be measured AGAINST.

    ⭐⭐ THE BUG THIS EXISTS FOR. A cover verdict is always a statement about a
    PERFORMER: "this recording is not by whoever wrote/released it first". On a
    Various Artists compilation the ALBUM artist is the placeholder
    ``"Various Artists"``, which matches no real credit — so every comparison
    made against it is vacuous:

    * ``_same_artist(candidate, "Various Artists")`` is never true, so the
      performer's OWN recording is never excluded from the candidate set and the
      "the performer released it first" conclusive negative can never fire;
    * ``_performer_wrote_work(work, "Various Artists")`` returns False by its
      own placeholder guard, so a track artist who WROTE the song is never
      recognised as the originator.

    Measured on "The Best 80's Car Songs…": Crowded House's own "Don't Dream
    It's Over" — which they wrote and released in 1986 — was attributed to a
    later cover by "(Denise Jannah Cover)", because the comparison artist was
    the album's "Various Artists" and nothing about Crowded House was ever
    consulted.

    The TRACK artist is the performer. The album artist is only a fallback for
    a single-artist release (where the two are the same anyway). Returns ``""``
    when neither names a real performer, which callers treat as "no performer to
    compare against" — never as a match.
    """
    performer = str(track.get("artist") or "").strip()
    if performer and not is_track_artist_placeholder(performer):
        return performer
    fallback = str(album_artist or "").strip()
    if fallback and not is_track_artist_placeholder(fallback):
        return fallback
    return ""


# ---------------------------------------------------------------------------
# CoverDetector
# ---------------------------------------------------------------------------

class CoverDetector:
    """Detect and attribute cover songs using MusicBrainz relations and writer/composer data."""

    def __init__(self, db_connection: Any = None):
        # Use the shared client singleton to enforce global rate limits and
        # connection pooling.
        self.mb = get_shared_mb_client()
        self.db_conn = db_connection
        self._band_members_cache: dict[str, list[str]] = {}
        self._artist_band_cache: dict[str, list[dict[str, str]]] = {}
        #: Per-pass negative caches. A failed artist lookup must not be
        #: re-attempted for every writer/track on the same album (that turned
        #: one flaky artist endpoint into minutes of repeated timeouts).
        self._pass_failed_artist_ids: set[str] = set()
        self._pass_band_member_attempted: set[str] = set()
        self._work_recording_cache: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
        #: work MBID -> (title, writers). The same work is consulted by the
        #: work-first step, the writer check and the original selection; without
        #: this cache each of those paid a separate ``get_work`` request.
        self._work_writer_cache: "OrderedDict[str, tuple[str, list[dict[str, str]]]]" = OrderedDict()
        #: work MBID -> base works linked by MusicBrainz 'based on' / 'version of'.
        #: A derivative work (e.g. Fall Out Boy's 2023 "We Didn't Start the
        #: Fire") is modelled as its OWN work, not as a cover of the original
        #: work. Following the work-work relation is what recovers the original.
        self._work_base_cache: dict[str, list[dict[str, str]]] = {}
        #: (album artist, album) -> release MBID resolved by name, for albums
        #: whose rows never logged one. One search per album per pass.
        self._album_release_cache: dict[tuple[str, str], str] = {}
        #: Per-pass memoization for expensive work/derivative-chain and
        #: earliest-recording lookups. The same work is consulted by multiple
        #: tracks on a compilation album; without these caches the derivative
        #: chain and "earliest original" browse/search fan-out ran once per
        #: track and repeated "has no writer credits" misses.
        self._cover_chain_cache: dict[tuple[str, str], dict[str, Any] | None] = {}
        self._earliest_across_pages_cache: dict[tuple[Any, ...], dict[str, Any] | None] = {}
        self._earliest_work_recording_cache: dict[tuple[Any, ...], dict[str, Any] | None] = {}
        self._earliest_performed_cache: dict[tuple[Any, ...], dict[str, Any] | None] = {}
        self._find_original_cache: dict[tuple[Any, ...], dict[str, Any] | None] = {}
        self._writer_fallback_cache: dict[tuple[Any, ...], dict[str, Any] | None] = {}
        #: Number of MusicBrainz lookups deferred because the breaker was open
        #: during the current pass (folded into ``dropped_requests`` so an
        #: already-open circuit still marks the pass incomplete).
        self._pass_deferred_lookups = 0
        self._pass_inline_retries = 0
        self._pass_failed_lookups = 0
        self._mem_lock = threading.Lock()
        #: Counts from the most recent ``detect_covers_for_album`` pass. The
        #: returned list holds only the verdicts WRITTEN this pass, so reporting
        #: callers that want the album's cover total (not just the new ones) read
        #: it here — see ``detect_covers_for_album_name``.
        self.last_pass_counts: dict[str, int] = {}

    def _drops_seen(self) -> int:
        """Circuit drops not already recovered by an inline retry."""
        recovered = int(getattr(self, "_pass_recovered_drops", 0) or 0)
        return max(0, _raw_mb_circuit_drops() - recovered)

    @staticmethod
    def _track_has_logged_identity(track: dict[str, Any]) -> bool:
        """True when the track row carries ANY MusicBrainz identity the scan logged.

        The metadata scan writes ``recording_mbid``/``mbid``/``musicbrainz_trackid``
        and (since the persist fix) ``musicbrainz_workid``; the Navidrome import
        writes ``recording_mbid``/``musicbrainz_trackid`` from the file tags. A
        track with NONE of these has NOT been resolved by MusicBrainz — no
        recording, no work.
        """
        return bool(
            str(
                track.get("mbid")
                or track.get("recording_mbid")
                or track.get("musicbrainz_trackid")
                or track.get("work_mbid")
                or track.get("musicbrainz_workid")
                or track.get("musicbrainz_album_mbid")
                or ""
            ).strip()
        )

    @staticmethod
    def _metadata_search_miss_is_fresh(track: dict[str, Any]) -> bool:
        """True when the metadata pass already confirmed no MB recording match.

        Only a fresh confirmed miss should suppress the cover pass's own
        title/artist resolution. An unresolved row with no stamp was never
        searched (or its lookup was interrupted), so skipping it hid covers on
        albums MusicBrainz had not indexed during the metadata pass.
        """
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
        return (
            datetime.now(timezone.utc) - checked
        ).total_seconds() < 7 * 24 * 3600

    @staticmethod
    def _is_va_compilation(album_artist: str) -> bool:
        """True when the album artist names a compilation, not a performer.

        ⭐ Reported: *"Various Artists compilations are struggling to match the
        cover detection when it wasn't an official album release. It should
        match these using artist name and track name."*

        The decision is PER TRACK, not per album. A cover verdict is a statement
        about one recording, and the fallback to the track's own ARTIST + TITLE
        is the only route an unresolved row has. This used to require that NO
        row on the album carried a release MBID, so on a mixed folder — one
        file tagged with a release by the importer, the others not — a single
        tagged row disabled the search for every unresolved row. That is the
        reported "some tracks match, the others don't".
        """
        if not album_artist:
            return False
        return bool(
            is_track_artist_placeholder(album_artist)
            or str(album_artist).strip().casefold() in _COMPILATION_ARTIST_NAMES
        )

    @staticmethod
    def _file_tag_performer(track: dict[str, Any]) -> str:
        """The ARTIST written in the track's own file, or ``""``.

        The DB row is not always the performer: a VA compilation keeps the
        album placeholder in ``artist`` until the metadata scan RESOLVES the
        track, so an unresolved row says "Various Artists" while its file (and
        the UI the operator reads) names the real performer. Only consulted for
        placeholder rows, so ordinary detections never open a file.
        """
        file_path = str(track.get("file_path") or "").strip()
        if not file_path:
            return ""
        try:
            from helpers.metadata_reader import read_mp3_metadata

            tags = read_mp3_metadata(file_path) or {}
        except Exception as exc:
            logger.debug("File tag read failed", file_path=file_path, error=str(exc))
            return ""
        artist = str(tags.get("artist") or "").strip()
        if artist and not is_track_artist_placeholder(artist):
            return artist
        return ""

    def _recording_performer(self, recording_mbid: str) -> str:
        """The artist MusicBrainz credits on this recording, or ``""``."""
        mbid = str(recording_mbid or "").strip()
        if not mbid:
            return ""
        recording = self._get_recording(mbid, "artist-credits")
        performer = str(
            artist_from_credit(recording.get("artist-credit", []) or []) or ""
        ).strip()
        if performer and not is_track_artist_placeholder(performer):
            return performer
        return ""

    # -- search helpers ---------------------------------------------------

    def _defer_album_cover_retry(
        self,
        artist: str,
        album: str,
        *,
        dropped: int = 1,
        reason: str = "",
    ) -> int:
        """Persist ONE album-scoped retry row for an outage-deferred pass.

        A full cover pass fans out into several lookups per track; enqueuing a
        row per track turned one 90-track outage into hundreds of rows and
        dropped-request counts. The drain worker already re-runs the whole
        album for a group, so a single `__album__` row is enough.
        """
        try:
            from services.enrichment import cover_retry_queue as _crq

            item = {
                "track_id": None,
                "scope_type": "track",
                "scope_key": f"{album}|__album__",
                "artist": artist,
                "album": album,
                "title": "",
                "lookup_metadata": {
                    "stage": "cover_detection",
                    "dropped_requests": int(dropped or 0),
                    "seat": "album_pass",
                },
                "last_error": (
                    "MusicBrainz lookups incomplete: "
                    f"{int(dropped or 0)} request(s) dropped during a provider outage"
                    + (f" ({reason})" if reason else "")
                ),
                "next_retry_at": datetime.now(),
                "attempt_count": 0,
            }
            queued = int(_crq.enqueue_cover_retries([item]) or 0)
            if queued:
                _crq.hold_rescan_for_cover_incomplete(
                    f"cover_retry_pending:{artist} - {album}"
                )
            return queued
        except Exception as exc:
            logger.debug("Cover album retry enqueue failed", error=str(exc))
            return 0

    def _mb_call(self, fn: Any, *, label: str = "") -> Any:
        """Call one MusicBrainz operation with a bounded inline retry.

        Retries are attempted while the shared circuit breaker is CLOSED
        (2 extra attempts with exponential backoff + jitter). A single 5xx is
        frequently transient — MusicBrainz reports overloaded requests even
        before its breaker threshold is reached — so a dropped response is
        retried inline like a transient exception instead of aborting every
        remaining track in the album. When the breaker is actually open we
        return ``None`` immediately and let the durable cover-retry queue handle
        the album later.

        ⚠️ A 5xx is converted to an EMPTY payload by the HTTP client (it does
        not raise), so the drop counter is snapshotted around the call to tell a
        dropped response from a confirmed miss. Only a still-unresolved drop
        after retries (or an open breaker) marks the pass incomplete.
        """
        if getattr(self, "_pass_breaker_deferred", False):
            logger.debug(
                "MusicBrainz breaker already deferred this cover pass",
                lookup=label or "",
            )
            return None
        attempts = max(0, int(_INLINE_COVER_RETRY_ATTEMPTS))
        recovered_drops = 0

        def _record_recovered(drops_before: int) -> None:
            nonlocal recovered_drops
            recovered_drops += max(0, _raw_mb_circuit_drops() - drops_before)

        def _retry_inline(attempt: int, *, error: str = "", dropped: bool = False) -> bool:
            if (
                attempt >= attempts
                or int(getattr(self, "_pass_inline_retries", 0) or 0)
                >= _INLINE_COVER_RETRY_PASS_BUDGET
            ):
                return False
            self._pass_inline_retries = int(
                getattr(self, "_pass_inline_retries", 0) or 0
            ) + 1
            delay = _inline_retry_delay(attempt)
            logger.debug(
                "Retrying MusicBrainz cover lookup inline",
                lookup=label or "",
                attempt=attempt + 1,
                delay_s=round(delay, 3),
                dropped=dropped,
                error=error or None,
            )
            time.sleep(delay)
            return True

        for attempt in range(attempts + 1):
            if _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                self._pass_deferred_lookups = int(
                    getattr(self, "_pass_deferred_lookups", 0) or 0
                ) + 1
                logger.debug(
                    "MusicBrainz breaker open — deferring cover lookup",
                    lookup=label or "",
                )
                return None
            drops_before = _raw_mb_circuit_drops()
            try:
                result = fn()
            except Exception as exc:
                transient = _is_transient_mb_error(exc)
                dropped = _raw_mb_circuit_drops() > drops_before
                if dropped:
                    _record_recovered(drops_before)
                if not transient:
                    logger.debug(
                        "MusicBrainz cover lookup failed",
                        lookup=label or "",
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    return None
                if _mb_circuit_remaining() > 0:
                    self._pass_breaker_deferred = True
                    self._pass_deferred_lookups = int(
                        getattr(self, "_pass_deferred_lookups", 0) or 0
                    ) + 1
                    logger.debug(
                        "MusicBrainz breaker open — deferring cover lookup",
                        lookup=label or "",
                        error=str(exc),
                    )
                    return None
                if not _retry_inline(attempt, error=str(exc), dropped=dropped):
                    if dropped:
                        self._pass_breaker_deferred = True
                    self._pass_failed_lookups = int(
                        getattr(self, "_pass_failed_lookups", 0) or 0
                    ) + 1
                    logger.debug(
                        "MusicBrainz cover lookup failed",
                        lookup=label or "",
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    return None
            else:
                dropped = _raw_mb_circuit_drops() > drops_before
                if dropped:
                    _record_recovered(drops_before)
                if not dropped:
                    if recovered_drops:
                        self._pass_recovered_drops = int(
                            getattr(self, "_pass_recovered_drops", 0) or 0
                        ) + recovered_drops
                    return result
                if _mb_circuit_remaining() > 0:
                    self._pass_breaker_deferred = True
                    self._pass_deferred_lookups = int(
                        getattr(self, "_pass_deferred_lookups", 0) or 0
                    ) + 1
                    logger.debug(
                        "MusicBrainz cover lookup dropped during a provider outage",
                        lookup=label or "",
                    )
                    return None
                if not _retry_inline(attempt, dropped=True):
                    self._pass_breaker_deferred = True
                    self._pass_failed_lookups = int(
                        getattr(self, "_pass_failed_lookups", 0) or 0
                    ) + 1
                    logger.debug(
                        "MusicBrainz cover lookup dropped after inline retries",
                        lookup=label or "",
                    )
                    return None
        return None

    def _search_recordings_by_title(
        self,
        title: str,
        limit: int = 15,
        artist: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search recordings using the client's positional Lucene query form.

        The previous keyword form (``recording=``, ``artist=``) did not match
        the client signature and raised ``TypeError`` inside a bare ``except``,
        so recording lookups silently returned nothing.

        The title is NOT sent verbatim: ``_recording_query_titles`` strips the
        annotations a library title carries (``(X Cover)``, ``- Version``) that
        a MusicBrainz phrase query would otherwise require to be present. The
        artist clause is retried unconstrained when the constrained search
        finds nothing — a file's ARTIST tag can name a performer MusicBrainz
        credits differently, and the caller re-filters candidates with
        ``_artist_matches`` anyway.
        """
        query_titles = _recording_query_titles(title)
        if not query_titles:
            return []

        # ⭐ ONE QUERY FOR EVERY TITLE VARIANT, NOT ONE PER VARIANT.
        #
        # ``_recording_query_titles`` returns the annotation-stripped title and
        # the raw one. They used to be issued as separate searches (and each
        # artist/no-artist mode repeated them), so one miss cost up to four
        # rate-limited requests for the same song. Lucene ORs them in a single
        # query; callers still filter the candidates by exact title, so the
        # extra rows the union can introduce are discarded as before.
        escaped_titles = [escape_lucene_special_chars(t) for t in query_titles]
        title_clause = " OR ".join(f'recording:"{t}"' for t in escaped_titles)
        if len(escaped_titles) > 1:
            title_clause = f"({title_clause})"

        artist_text = str(artist or "").strip()
        for require_artist in ((True, False) if artist_text else (False,)):
            query = title_clause
            if require_artist:
                query += (
                    f' AND artist:"{escape_lucene_special_chars(artist_text)}"'
                )
            results = self._mb_call(
                lambda: self.mb.search_recordings(query, limit=limit),
                label="search_recordings",
            )
            if results is None:
                continue
            results = list(results or [])
            if results:
                return results
        return []

    def _get_recording(self, mbid: str, inc: str) -> dict[str, Any]:
        raw = self._mb_call(
            lambda: self.mb.get_recording(mbid, inc=inc),
            label="get_recording",
        )
        if not raw:
            return {}
        return _ngs_relations(raw or {})

    def _get_recording_light(self, mbid: str, inc: str) -> dict[str, Any]:
        """Fetch one recording without folding onto the heavy superset.

        Uses the narrow-include client method when available (real client);
        test/fake clients without it still go through ``_get_recording`` so
        existing monkeypatches keep working.
        """
        if "_get_recording" in self.__dict__:
            return self._get_recording(mbid, inc)
        exact = getattr(self.mb, "get_recording_exact", None)
        if not callable(exact):
            return self._get_recording(mbid, inc)
        raw = self._mb_call(
            lambda: exact(mbid, inc=inc),
            label="get_recording",
        )
        if not raw:
            return {}
        return _ngs_relations(raw or {})

    def _recording_is_unflagged_performance(
        self, recording_mbid: str, work_mbid: str
    ) -> bool:
        """Is this a performance of the work that MusicBrainz does NOT flag as a cover?

        Used to tell a singer-songwriter's ORIGINAL recording (John Lennon's
        "Imagine", unflagged) from a composer's score recording and from the
        work's many covers (all flagged). A missing detail or a recording that
        is not of this work is NOT evidence — callers treat ``False`` as
        "unknown", never as proof.
        """
        if not recording_mbid or not work_mbid:
            return False
        detail = self._get_recording(recording_mbid, "work-rels+artist-credits")
        if not detail:
            return False
        if work_mbid not in _all_work_ids(detail):
            return False
        return not bool(_all_cover_work_ids(detail) & {work_mbid})

    @staticmethod
    def _result(
        track_id: str,
        title: str,
        core: dict[str, Any],
        writer: str = "",
    ) -> dict[str, Any]:
        """Build a fully-formed cover result.

        The ISRC and recording-relation paths previously returned only
        ``{artist, year, confidence}``, which ``_build_update`` then indexed
        with ``result["track_id"]`` — raising ``KeyError`` and aborting the
        entire album on every successful high-confidence detection.
        """
        return {
            "track_id": track_id,
            "title": title,
            "is_cover": True,
            "original_artist": core.get("artist", ""),
            "original_year": core.get("year"),
            "writer": writer,
            "confidence": core.get("confidence", "medium"),
            # Work-based detections name the work and keep its writers in the
            # ``writer`` column; the source rides into ``is_cover_reason``.
            "cover_detection_source": core.get("source", ""),
            "work": core.get("work", ""),
        }

    # -- work-first ------------------------------------------------------

    def _work_recordings(self, work_mbid: str, limit: int = 100) -> list[dict[str, Any]]:
        """Browse a work's recordings, cached per detector instance.

        ⚠️ 100 (the MusicBrainz browse maximum), not 25. A famous song has
        hundreds of recordings and the browse is NOT ordered by date, so a
        25-row page routinely missed the original altogether — "Gangnam
        Style" has well over 25 covers on MusicBrainz. It is still ONE request.
        """
        with self._mem_lock:
            cached = self._work_recording_cache.get(work_mbid, _MISS)
        if cached is not _MISS:
            return cached
        drops_before = self._drops_seen()
        raw = self._mb_call(
            lambda: self.mb.browse_work_recordings(
                work_mbid, inc="artist-credits+work-rels", limit=limit
            ),
            label="browse_work_recordings",
        )
        if raw is None:
            return []
        recordings = [_ngs_relations(r) for r in raw if isinstance(r, dict)]
        clean_answer = (
            self._drops_seen() == drops_before
            and _mb_circuit_remaining() <= 0
        )
        if recordings or clean_answer:
            with self._mem_lock:
                self._work_recording_cache[work_mbid] = recordings
                while len(self._work_recording_cache) > _WORK_RECORDING_CACHE_MAX:
                    self._work_recording_cache.popitem(last=False)
        return recordings

    def _performer_wrote_work(self, work_mbid: str, performer: str) -> bool:
        """True when the performer (or a band member / alias of the performer) wrote the work."""
        if not work_mbid or not performer or is_track_artist_placeholder(performer):
            return False
        _work_title, writers = self._work_writers(work_mbid)
        if not writers:
            return False
        for w in writers:
            w_name = w.get("name", "")
            if w_name and self._is_writer_same_as_artist(w_name, performer):
                return True
        ranked = self._ranked_writer_candidates(writers)
        return any(_same_artist(name, performer) for _aid, name in ranked if name)

    def _detect_via_work_id(
        self,
        work_mbid: str,
        performer: str,
        exclude_mbid: str = "",
        track_year: int | None = None,
        allow_writer_check: bool = True,
    ) -> dict[str, Any] | None:
        """Answer the cover question from the work the metadata scan logged.

        A cover and its original are BOTH performances of the SAME work, so the
        work's own recording list is the complete candidate set — no title
        search over the MusicBrainz index is needed. One ``browse`` call
        replaces the deep pipeline's per-track fan-out (ISRC lookup + recording
        fetches + up to ~9 requests per writer).

        Return contract (the caller treats these differently):

        * ``{"artist", "year", "confidence", "work", "source"}`` — the earliest
          recording of the work credited to a PERFORMER other than *performer*
          (writers' own score recordings are ranked separately): a cover.
        * ``{}`` — conclusive negative: the performer wrote the work or
          originated the earliest recording of the song. The caller skips the
          track's deep fan-out.
        * ``None`` — inconclusive (no usable work data); the caller falls
          through to the full deep pipeline.
        """
        # ── Derivative works ─────────────────────────────────────────────────
        # MusicBrainz models some covers/adaptations as a NEW work with a
        # "based on" relation (e.g. Fall Out Boy's 2023 "We Didn't Start the
        # Fire" → Billy Joel's work). Treat the base work as the covered work
        # when the title is the same; otherwise a performer credited as an
        # additional writer of the derivative work would incorrectly look like
        # the originator.
        #
        # This runs BEFORE the derivative work's own recording browse: a new
        # work can have no browsable recordings yet (the API returned nothing
        # for a709fc25…), and that must not hide the base-work relationship.
        base_works = self._work_base_ids(work_mbid)
        if base_works:
            # ⚠️ MusicBrainz can carry the SAME titled work-to-work relation in
            # both directions (Scar Tissue: RHCP's work says "based on" NTO's
            # work, while NTO's says it is based on RHCP's). Following it
            # blindly made the ORIGINAL track report the later remixer as the
            # original artist. A derived work cannot predate its base: when this
            # work has an earlier recording, ignore the relation.
            current_key = self._work_earliest_date_key(work_mbid)
            kept_bases: list[dict[str, str]] = []
            for base in base_works:
                base_key = self._work_earliest_date_key(
                    str(base.get("id") or "").strip()
                )
                if current_key and base_key and current_key <= base_key:
                    log_unified_safe(
                        "[COVER_DETECT] ignoring derivative relation "
                        f"{work_mbid} → {base.get('id')}: this work's earliest "
                        f"recording ({current_key[:10]}) is not later than the "
                        f"base's ({base_key[:10]})"
                    )
                    continue
                kept_bases.append(base)
            base_works = kept_bases

        if base_works:
            log_unified_safe(
                "[COVER_DETECT] derivative work "
                f"{work_mbid} is based on "
                + ", ".join(str(b.get("id") or "") for b in base_works)
            )
            for base in base_works:
                base_id = str(base.get("id") or "").strip()
                if not base_id:
                    continue
                # A writer's own earliest recording is the normal original of
                # a song (Billy Joel sings the song he wrote). The base work's
                # own recording pages are checked first; a title search is only
                # a fallback for a work whose browse returned nothing.
                base_title, base_writers = self._work_writers(base_id)
                base_title = base_title or str(base.get("title") or "").strip()

                # The base work's own recordings are the authoritative original
                # set. Prefer a recording by one of the base work's WRITERS
                # (Billy Joel performing "We Didn't Start the Fire"), before
                # falling back to the earliest recording of the work. A title
                # search can surface a later cover credited with the writer
                # relation — Elton John Band's version — as the "original".
                _writer_original = self._earliest_writer_recording(
                    base_id,
                    base_writers,
                    performer=performer,
                    exclude_mbid=exclude_mbid,
                    max_pages=2,
                )
                if _writer_original and not _same_artist(
                    str(_writer_original.get("artist") or ""), performer
                ):
                    log_unified_safe(
                        "[COVER_DETECT] original lookup: derivative work "
                        f"{work_mbid} based on {base_id} → "
                        f"{_writer_original.get('artist')} (writer recording)"
                    )
                    return {
                        **_writer_original,
                        "confidence": "medium",
                        "work": base_title,
                        "source": "musicbrainz_work_based_on",
                    }

                base_original = self._earliest_across_pages(
                    {base_id}, performer=performer, exclude_mbid=exclude_mbid,
                    max_pages=2,
                )
                if base_original and not _same_artist(
                    str(base_original.get("artist") or ""), performer
                ):
                    log_unified_safe(
                        "[COVER_DETECT] original lookup: derivative work "
                        f"{work_mbid} based on {base_id} → "
                        f"{base_original.get('artist')}"
                    )
                    return {
                        **base_original,
                        "confidence": "medium",
                        "work": base_title,
                        "source": "musicbrainz_work_based_on",
                    }

                for _base_writer in (base_writers or [])[:3]:
                    _writer_name = str(_base_writer.get("name") or "").strip()
                    if not _writer_name:
                        continue
                    _searched_base = self._find_original_recording(
                        base_title,
                        _writer_name,
                        album_artist=performer,
                        track_year=None,
                    )
                    if (
                        _searched_base
                        and _searched_base.get("artist")
                        and not _same_artist(
                            str(_searched_base.get("artist") or ""), performer
                        )
                    ):
                        # A derivative work's base is a different work; only a
                        # recording by one of ITS writers is the original. A
                        # writer RELATION on a later cover is not enough.
                        _is_base_writer = any(
                            _same_artist(
                                str(_searched_base.get("artist") or ""),
                                str(_bw.get("name") or ""),
                            )
                            for _bw in (base_writers or [])
                            if _bw.get("name")
                        )
                        if _is_base_writer:
                            log_unified_safe(
                                "[COVER_DETECT] original lookup: derivative work "
                                f"{work_mbid} based on {base_id} → "
                                f"{_searched_base.get('artist')}"
                            )
                            return {
                                **_searched_base,
                                "confidence": "medium",
                                "work": base_title,
                                "source": "musicbrainz_work_based_on",
                            }

        # ⭐ ONE PRINCIPLED PASS over the work's recordings.
        #
        # The old implementation ran six independent strategies here — an
        # "earliest non-cover" probe, a ranked title search, a Last.fm
        # popularity fallback, an extra-page scan and two writer heuristics —
        # and let a chain of guards decide which answer won. Each guard fixed
        # one reported case and broke another (Deja Vu, Moondog, Imagine).
        #
        # The replacement makes ONE decision:
        #
        #   1. inspect a bounded set of the work's recordings — the earliest by
        #      date, every writer-linked performance, and one representative per
        #      distinct performer;
        #   2. keep only performances of THIS work that MusicBrainz does NOT
        #      flag as covers;
        #   3. rank the survivors: writer-performer release > the song's own
        #      single > most-listened artist (huge works only) > artist-owned
        #      release > canonical release count > earliest date.
        #
        # Cover flags are the primary evidence; dates and popularity only order
        # the recordings that are not covers. When nothing can be inspected the
        # answer is INCONCLUSIVE (``None``) — never a guess.
        return self._resolve_original_for_work(
            work_mbid,
            performer,
            exclude_mbid,
            track_year,
            allow_writer_check=allow_writer_check,
        )

    #: Earliest recordings inspected per work, in date order.
    _WORK_CANDIDATE_INSPECTIONS = 2
    #: Writer-linked performances always inspected, even if later.
    _WORK_WRITER_INSPECTIONS = 1
    #: One representative recording per distinct performer, to catch UNDATED
    #: canonical recordings (Céline Dion's "My Heart Will Go On").
    _WORK_DISTINCT_ARTISTS = 2
    #: Hard ceiling on per-work recording-detail requests. A popular work can
    #: carry 300+ recordings; inspecting dozens per track (19 tracks on one
    #: album) turned cover detection into a multi-minute MusicBrainz grind.
    _WORK_MAX_INSPECTIONS = 4
    #: Writer artists whose band/alias memberships are resolved per work.
    _WORK_WRITER_ARTIST_LOOKUPS = 2
    #: Pages of a work's recordings browsed (100 each).
    _WORK_MAX_PAGES = 2
    #: Distinct performers considered for the popularity tie-break.
    _WORK_POPULARITY_CANDIDATES = 20

    def _resolve_original_for_work(
        self,
        work_mbid: str,
        performer: str,
        exclude_mbid: str = "",
        track_year: int | None = None,
        *,
        allow_writer_check: bool = True,
    ) -> dict[str, Any] | None:
        """The original artist of *work_mbid* from MusicBrainz.

        Tri-state contract (the caller distinguishes them):
          ``dict`` — a cover; the returned artist is the original.
          ``{}``   — conclusive negative: the performer originated/wrote it.
          ``None`` — inconclusive: no usable evidence; the caller falls through.
        """
        work_mbid = str(work_mbid or "").strip()
        performer = str(performer or "").strip()
        if not work_mbid or not performer or is_track_artist_placeholder(performer):
            return None

        drops_before = self._drops_seen()

        work_title, writers = self._work_writers(work_mbid)

        # If the performer wrote the work they are the originator, not a cover.
        if allow_writer_check and self._performer_wrote_work(work_mbid, performer):
            return {}

        writer_ids = {
            str(w.get("id") or "").strip()
            for w in writers
            if str(w.get("id") or "").strip()
        }
        ranked_writer_candidates = self._ranked_writer_candidates(writers)
        writer_candidate_names = [
            str(name or "").strip()
            for _aid, name in ranked_writer_candidates
            if str(name or "").strip()
        ]
        # Performing identities (bands/aliases) linked to a writer. A personal
        # writer credit is NOT the original performer when their band recorded
        # the song (Torn: Scott Cutler/Anne Preven → Ednaswap).
        writer_performer_names = [
            str(name or "").strip()
            for aid, name in ranked_writer_candidates
            if str(aid or "").strip() not in writer_ids and str(name or "").strip()
        ]

        recordings = self._collect_work_recordings(work_mbid)
        if not recordings:
            return None
        if self._drops_seen() != drops_before:
            # MusicBrainz dropped requests during the lookup: this is an
            # incomplete candidate set, not a verdict.
            return None

        performer_key = (
            f"{int(track_year):04d}-99-99"
            if isinstance(track_year, int) and 1900 <= track_year <= 2100
            else "9999-99-99"
        )
        performer_on_work = False
        performer_records: list[str] = []
        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for rec in recordings:
            if not isinstance(rec, dict) or not rec.get("id"):
                continue
            rec_id = str(rec.get("id") or "").strip()
            rec_artist = str(
                artist_from_credit(rec.get("artist-credit", []) or []) or ""
            ).strip()
            rec_key = _release_date_key(rec)

            if rec_id == exclude_mbid or (
                rec_artist and _same_artist(rec_artist, performer)
            ):
                performer_on_work = True
                if rec_key < performer_key:
                    performer_key = rec_key
                if rec_id != exclude_mbid:
                    performer_records.append(rec_id)
                continue

            if not rec_artist or is_track_artist_placeholder(rec_artist):
                continue
            if _has_cover_annotation(str(rec.get("title") or "")):
                continue
            if _all_cover_work_ids(rec) & {work_mbid}:
                continue
            if work_title and not _titles_match_exact(
                str(rec.get("title") or ""), work_title
            ):
                continue
            if rec_id in seen_ids:
                continue
            seen_ids.add(rec_id)
            candidates.append(
                {
                    "id": rec_id,
                    "artist": rec_artist,
                    "key": rec_key,
                    "recording": rec,
                    "is_writer": any(
                        _same_artist(rec_artist, name)
                        for name in writer_candidate_names
                    ),
                    "is_writer_performer": any(
                        _same_artist(rec_artist, name)
                        for name in writer_performer_names
                    ),
                }
            )

        if not candidates:
            if self._drops_seen() != drops_before:
                return None
            # Only the performer's own recordings (or nothing usable) are on
            # the work: a conclusive negative if the performer is present.
            return {} if performer_on_work else None

        # A performer whose OWN recording on the work is itself a flagged cover
        # must not get the "they came first" protection from its (often
        # misdated) date: Kidz Bop's misdated 2000 "Hey Ya!" is a cover.
        performer_is_cover_act = False
        for prec_id in performer_records[:2]:
            detail = self._get_recording_light(
                prec_id, "work-rels+artist-credits"
            )
            if detail and _all_cover_work_ids(detail) & {work_mbid}:
                performer_is_cover_act = True
                break

        inspect = self._select_inspection_set(candidates)

        unflagged: list[dict[str, Any]] = []
        detail_available = False
        for cand in inspect:
            detail = self._get_recording_light(
                cand["id"],
                "work-rels+artist-credits+releases+release-groups",
            )
            if not detail:
                continue
            detail_available = True
            if work_mbid not in _all_work_ids(detail):
                continue
            if _all_cover_work_ids(detail) & {work_mbid}:
                continue
            artist = str(
                artist_from_credit(detail.get("artist-credit", []) or [])
                or cand["artist"]
            ).strip()
            if not artist or is_track_artist_placeholder(artist):
                continue
            if _same_artist(artist, performer):
                continue
            unflagged.append(
                {
                    "id": cand["id"],
                    "artist": artist,
                    "key": _release_date_key(detail),
                    "year": year_from_recording(detail),
                    "own_release": _recording_has_own_release(detail, artist),
                    "single_release": _recording_has_single_release(detail, artist),
                    "release_count": len(detail.get("releases") or []),
                    "is_writer": any(
                        _same_artist(artist, name)
                        for name in writer_candidate_names
                    ),
                    "is_writer_performer": any(
                        _same_artist(artist, name)
                        for name in writer_performer_names
                    ),
                }
            )

        if self._drops_seen() != drops_before:
            return None

        # Is the performer's own recording able to prove they came first?
        # ``performer_is_cover_act`` matters: when the performer's own recording
        # is itself a flagged cover (Kidz Bop), their date is not evidence.
        performer_can_be_original = performer_on_work and not performer_is_cover_act

        if detail_available:
            if not unflagged:
                # Every inspected recording is a flagged cover, or provably
                # later than the performer's own. With the performer present on
                # the work (and not themselves a cover act) that is a conclusive
                # NEGATIVE: they are not covering someone else.
                #
                # ⚠️ The old code returned ``None`` for both cases, so a
                # performer demonstrably present on the work fell through to the
                # deep pipeline and was answered by weaker heuristics — one half
                # of the reported "picked up a song was a cover when it was the
                # original".
                return {} if performer_can_be_original else None
            best = self._best_unflagged_candidate(
                unflagged, use_popularity=len(recordings) >= 100
            )
        else:
            # The recording-detail endpoint returned nothing for every
            # candidate (outage/fake client): fall back to the browse payload.
            best = self._best_browse_candidate(candidates)

        if best is None:
            return None

        best_key = str(best.get("key") or "9999-99-99")
        # The performer's own dated recording is not later than the best
        # candidate: the performer originated the song.
        if (
            performer_on_work
            and not performer_is_cover_act
            and not _undated(performer_key)
            and not _undated(best_key)
        ):
            if performer_key <= best_key:
                return {}
            if (
                performer_key[:4] == best_key[:4]
                and performer_key.endswith("-99-99")
            ):
                return {}
        if (
            performer_on_work
            and not performer_is_cover_act
            and _undated(performer_key)
            and _undated(best_key)
        ):
            # Both undated: nothing proves the other recording came first.
            return None

        best_artist = str(best.get("artist") or "").strip()
        if not best_artist or _same_artist(best_artist, performer):
            return {}

        if self._drops_seen() != drops_before:
            return None

        return {
            "artist": best_artist,
            "year": best.get("year"),
            "confidence": "medium",
            "work": work_title,
            "source": "musicbrainz_work",
        }

    def _collect_work_recordings(self, work_mbid: str) -> list[dict[str, Any]]:
        """Up to ``_WORK_MAX_PAGES`` pages of a work's recordings."""
        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(self._WORK_MAX_PAGES):
            try:
                if page == 0:
                    page_recs = self._work_recordings(work_mbid)
                else:
                    page_recs = self._mb_call(
                        lambda: self.mb.browse_work_recordings(
                            work_mbid,
                            inc="artist-credits",
                            limit=100,
                            offset=page * 100,
                        ),
                        label="browse_work_recordings",
                    ) or []
            except TypeError:
                break
            except Exception as exc:
                logger.debug(
                    "Work recording page failed",
                    work_mbid=work_mbid,
                    page=page,
                    error=str(exc),
                )
                break
            if not page_recs:
                break
            for rec in page_recs:
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("id") or "").strip()
                if rid and rid in seen:
                    continue
                if rid:
                    seen.add(rid)
                collected.append(rec)
            if len(page_recs) < 100:
                break
        return collected

    def _select_inspection_set(
        self, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Choose which candidate recordings to fetch details for.

        Three groups, bounded: every writer-linked performance, the earliest
        recordings by date, and one representative per distinct performer. The
        last group is what catches an UNDATED canonical recording — Céline
        Dion's "My Heart Will Go On" carries no recording-level date in the
        work browse, so a date-only window never sees her.
        """
        inspect: list[dict[str, Any]] = []
        inspect_ids: set[str] = set()
        max_total = int(self._WORK_MAX_INSPECTIONS)

        def _add(cand: dict[str, Any]) -> None:
            if len(inspect) >= max_total:
                return
            if cand["id"] not in inspect_ids:
                inspect_ids.add(cand["id"])
                inspect.append(cand)

        writer_count = 0
        for cand in candidates:
            if not cand.get("is_writer"):
                continue
            if writer_count >= self._WORK_WRITER_INSPECTIONS:
                break
            _add(cand)
            writer_count += 1

        earliest_added = 0
        for cand in sorted(candidates, key=lambda c: (c["key"], c["artist"])):
            if (
                earliest_added >= self._WORK_CANDIDATE_INSPECTIONS
                or len(inspect) >= max_total
            ):
                break
            before = len(inspect)
            _add(cand)
            if len(inspect) > before:
                earliest_added += 1

        distinct: set[str] = set()
        # Undated performers first: they are the reason this group exists
        # (Céline Dion's undated recording on a huge work).
        for cand in sorted(
            candidates,
            key=lambda c: (
                0 if _undated(str(c.get("key") or "9999-99-99")) else 1,
                c["key"],
                c["artist"],
            ),
        ):
            if len(distinct) >= self._WORK_DISTINCT_ARTISTS or len(inspect) >= max_total:
                break
            artist = cand["artist"]
            if artist in distinct:
                continue
            distinct.add(artist)
            _add(cand)

        return inspect

    def _best_unflagged_candidate(
        self,
        unflagged: list[dict[str, Any]],
        *,
        use_popularity: bool,
    ) -> dict[str, Any] | None:
        """Rank recordings MusicBrainz does NOT flag as covers.

        Order: a performer linked to the work's writers (their band/alias)
        performing it, then a writer performing their own song on an
        artist-owned release or single (Lennon's "Imagine"), then the song's own
        single, then the most-listened performer (huge works only — dates are
        unreliable there), then an artist-owned release, then the canonical
        release count, then the earliest date.

        ⚠️ A WRITER IS NOT THE PERFORMING ARTIST. A work's composer/lyricist
        often has a bootleg or demo recording under their own name (Torn:
        "Anne Preven & Scott Cutler" on a Howard Stern bootleg) while the
        original is the writer's BAND (Ednaswap). Rank the writer-linked
        PERFORMER (band/alias) first, and never let a personal writer credit
        outrank an earlier artist-owned/single recording by someone else.

        ⚠️ THE BARE WRITER CASE. On Various Artists compilations a track was
        attributed to a LATER artist, because the true original's recording
        carried no release data at all. A writer-performer whose recording has
        NO release information (``release_count == 0``) is still eligible when
        no earlier commercial original exists.

        It is deliberately NOT "every writer wins". A COMPOSER's own score
        recording is also 'a writer performing the work', but it is not the
        song's commercial original: James Horner performs "My Heart Will Go On"
        in the film score while Céline Dion's single IS the original. Ranking
        Horner first would resurrect the reported "attributed to James Horner".
        A recording WITH release data is therefore judged by the rules below,
        which already prefer the song's own single and the canonical release.
        """
        if not unflagged:
            return None

        def _writer_rank(c: dict[str, Any]) -> tuple:
            return (
                0 if c.get("single_release") else 1,
                0 if c.get("own_release") else 1,
                c.get("key") or "9999-99-99",
            )

        writer_performers = [
            c for c in unflagged if c.get("is_writer_performer")
        ]
        if writer_performers:
            return min(writer_performers, key=_writer_rank)

        writer_originals = [
            c
            for c in unflagged
            if c.get("is_writer")
            and (
                c.get("own_release")
                or c.get("single_release")
                # No release data at all: MusicBrainz cannot say where this
                # recording appeared, so the songwriter performing it is the
                # best available answer rather than a later cover.
                or int(c.get("release_count") or 0) == 0
            )
        ]
        if writer_originals:
            best_writer = min(writer_originals, key=_writer_rank)
            writer_key = str(best_writer.get("key") or "9999-99-99")
            earlier_commercial = any(
                not c.get("is_writer")
                and (c.get("own_release") or c.get("single_release"))
                and str(c.get("key") or "9999-99-99") <= writer_key
                for c in unflagged
            )
            if not earlier_commercial:
                return best_writer

        singles = [c for c in unflagged if c.get("single_release")]
        if singles:
            return min(singles, key=lambda c: c.get("key") or "9999-99-99")

        if use_popularity:
            best_popular = self._most_listened_candidate(unflagged)
            if best_popular is not None:
                return best_popular

        owned = [c for c in unflagged if c.get("own_release")]
        if owned:
            return min(owned, key=lambda c: c.get("key") or "9999-99-99")

        canonical = [c for c in unflagged if int(c.get("release_count") or 0) >= 2]
        if canonical:
            return min(
                canonical,
                key=lambda c: (
                    -int(c.get("release_count") or 0),
                    c.get("key") or "9999-99-99",
                ),
            )

        return min(unflagged, key=lambda c: c.get("key") or "9999-99-99")

    def _most_listened_candidate(
        self, candidates: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """The most-listened performer among the candidates, if a key exists."""
        if len(candidates) < 2:
            return None
        try:
            from services.popularity.popularity_sources import (
                get_lastfm_artist_max_listeners,
            )
        except Exception:
            return None

        # Consider EVERY inspected performer, not the earliest by date: the
        # canonical recording of a huge work is often UNDATED in the browse
        # (Céline Dion's "My Heart Will Go On" sorts last by date), and a
        # date-ordered window would drop exactly the artist we need.
        by_artist: dict[str, dict[str, Any]] = {}
        for cand in candidates:
            artist = str(cand.get("artist") or "")
            if not artist or artist in by_artist:
                continue
            if len(by_artist) >= self._WORK_POPULARITY_CANDIDATES:
                break
            by_artist[artist] = cand

        if not by_artist:
            return None

        counts: dict[str, int] = {}
        for artist in by_artist:
            try:
                counts[artist] = int(get_lastfm_artist_max_listeners(artist) or 0)
            except Exception:
                counts[artist] = 0
        artist, count = max(counts.items(), key=lambda item: item[1])
        if count <= 0:
            return None
        return by_artist.get(artist)

    def _best_browse_candidate(
        self, candidates: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Best-effort ranking from browse data when details are unavailable.

        Keeps only rules that need no network: a writer-performer who clearly
        predates every non-writer recording is the original; otherwise prefer a
        single/artist-owned release present in the browse payload, then the
        earliest date.
        """
        dated = [
            c for c in candidates if not _undated(c.get("key") or "9999-99-99")
        ]
        if not dated:
            return None

        writers = [c for c in dated if c.get("is_writer")]
        others = [c for c in dated if not c.get("is_writer")]
        earliest_writer = min(writers, key=lambda c: c["key"]) if writers else None
        earliest_other = min(others, key=lambda c: c["key"]) if others else None

        if earliest_writer is not None and (
            earliest_other is None
            or int(earliest_other["key"][:4]) - int(earliest_writer["key"][:4]) >= 2
        ):
            return self._as_candidate(earliest_writer)

        if others:
            def _rank(c: dict[str, Any]) -> tuple:
                rec = c.get("recording") or {}
                return (
                    0 if _recording_has_single_release(rec, c["artist"]) else 1,
                    0 if _recording_has_own_release(rec, c["artist"]) else 1,
                    c["key"],
                )

            return self._as_candidate(min(others, key=_rank))
        if earliest_writer is not None:
            return self._as_candidate(earliest_writer)
        return None

    @staticmethod
    def _as_candidate(cand: dict[str, Any]) -> dict[str, Any]:
        return {
            "artist": cand.get("artist", ""),
            "year": year_from_recording(cand.get("recording") or {}),
            "key": cand.get("key") or "9999-99-99",
        }

    # -- album entry point ------------------------------------------------

    def detect_covers_for_album(
        self,
        album: str,
        artist: str,
        tracks: list[dict[str, Any]],
        force: bool = False,
        recording_details: dict[str, dict[str, Any]] | None = None,
        on_activity: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect cover songs in an album.

        ⚠️ THIS PASS EMITS ITS OWN PROGRESS, deliberately.

        It was reported as a static wait: *"add more output for the Cover
        Detection in the logs so we can see what's being checked rather than a
        static wait while it's happening."* The pass is the longest single
        operation in an album — six detection techniques, each capable of a
        MusicBrainz round trip, per track — and it emitted NOTHING to
        ``unified_scan.log`` (the Scanner tab's file) until it finished. Its
        structlog lines went to ``info.log``/``debug.log``, which the scan view
        does not tail, so a healthy run and a hung one looked identical for
        minutes.

        Three levels, so progress is visible without flooding the log:

        * ``log_unified`` — the START line (with the split between tracks that
          need checking and tracks whose verdict is already settled, which is
          what makes the duration predictable), one line per CONFIRMED cover
          (rare and actionable), a heartbeat while work is outstanding, and the
          SUMMARY;
        * ``log_scan_detail`` — per-track detail at debug level, following the
          same convention ``track_stage`` records (one line per track per stage
          flooded a 13-track album with output before any result was visible);
        * structlog, unchanged, for the existing file logs.
        """
        from helpers.logging_config import log_scan_detail, log_unified

        def _activity() -> None:
            if on_activity is None:
                return
            try:
                on_activity()
            except Exception:
                pass

        # Reset first: a pass that raises before the summary must not leave the
        # previous album's numbers in place for the caller to read.
        self.last_pass_counts = {}
        self._pass_deferred_lookups = 0
        self._pass_inline_retries = 0
        self._pass_failed_lookups = 0
        self._pass_recovered_drops = 0
        self._pass_breaker_deferred = False
        self._pass_failed_artist_ids.clear()
        self._pass_band_member_attempted.clear()

        # ⚡ ALBUM-LEVEL FAST FAIL. Walking every track's six techniques while
        # the shared breaker is already open only manufactured hundreds of
        # "dropped" lookups (the 2026-12-18 log recorded 857 for one album).
        # Stop before any work and queue ONE album retry.
        if _mb_circuit_remaining() > 0:
            self._pass_breaker_deferred = True
            _queued = self._defer_album_cover_retry(
                artist, album, dropped=1, reason="breaker open at pass start"
            )
            self.last_pass_counts = {
                "cover_total": 0,
                "new_count": 0,
                "repaired_count": 0,
                "dropped_requests": 1,
                "incomplete": True,
                "incomplete_reason": "musicbrainz_provider_outage",
                "deferred": True,
            }
            if _queued:
                self.last_pass_counts["retry_queued"] = _queued
            log_unified(
                f"[COVER_DETECT] {artist} - {album}: deferred — MusicBrainz "
                "circuit breaker is open; single album retry queued"
            )
            logger.debug(
                "Cover detection deferred at album scope",
                album=album,
                artist=artist,
                retry_queued=_queued,
            )
            return []

        logger.debug(
            "Starting cover detection",
            album=album,
            artist=artist,
            track_count=len(tracks),
        )

        # A provider outage makes this pass partial. Record the breaker's drop
        # counter so the summary can say so instead of confidently reporting
        # "0 covers" when lookups never happened.
        try:
            from api_clients.musicbrainz_http import circuit_drop_count

            _mb_drops_before = circuit_drop_count()
        except Exception:
            _mb_drops_before = 0

        # ⚠️ WORK ON COPIES WITH STRING IDS. Every set below
        # (``seen_track_ids``, ``_confirmed_skipped``, ``_fresh_skipped``) is
        # compared against ``str(id)`` in some places and the RAW id in others.
        # With integer ids those never matched, so ``_clear_unconfirmed_verdicts``
        # (which compares strings) saw confirmed covers as "assessed and found
        # nothing" and CLEARED them. Copies also stop this pass mutating the
        # caller's rows (it writes ``mbid`` onto them).
        tracks = [dict(t) for t in (tracks or []) if isinstance(t, dict)]
        for track in tracks:
            if track.get("id") is not None and str(track.get("id")).strip():
                track["id"] = str(track["id"]).strip()
            else:
                track["id"] = ""

        for track in tracks:
            track.setdefault("album", album)
            track.setdefault("album_artist", artist)
            if not str(track.get("work_mbid") or "").strip():
                _stored_work = str(track.get("musicbrainz_workid") or "").strip()
                if _stored_work:
                    # The metadata scan persists the work MBID under the REAL
                    # column name (``musicbrainz_workid``); this module reads
                    # ``work_mbid``. Normalise so the work-first step can see it.
                    track["work_mbid"] = _stored_work

        # Keep the source track for every id so updates always carry file_path.
        tracks_by_id: dict[str, dict[str, Any]] = {
            str(t.get("id")): t for t in tracks if t.get("id")
        }

        # ⭐ THE ALBUM RELEASE ALREADY HOLDS EACH TRACK'S RECORDING DETAIL.
        #
        # ``build_album_release_snapshot`` fetched the release with
        # ``recording-level-rels``/``work-rels``/``artist-rels``, so the raw
        # recording objects — the exact payload the relations step below would
        # request one track at a time — are handed in here. Attach by the
        # track's RESOLVED recording id so a row whose id the track stage
        # corrected never receives another recording's relations.
        if recording_details:
            for track in tracks:
                _rid = str(
                    track.get("recording_mbid")
                    or track.get("mbid")
                    or track.get("musicbrainz_trackid")
                    or ""
                ).strip()
                _detail = recording_details.get(_rid) if _rid else None
                if isinstance(_detail, dict):
                    track["_mb_recording_detail"] = _detail
        for track in tracks:
            _detail = track.get("_mb_recording_detail")
            if isinstance(_detail, dict):
                self.seed_work_metadata_from_recording_detail(_detail)

        seen_track_ids: set[str] = set()
        cover_results: list[dict[str, Any]] = []
        pending_updates: list[dict[str, Any]] = []
        _fresh_skipped: set[str] = set()
        #: Tracks whose stored verdict stands, so they are neither re-detected
        #: nor cleared. Kept separate from ``seen_track_ids`` because that set
        #: also holds DETECTED covers — and the two need opposite treatment when
        #: clearing unconfirmed flags at the end of this function.
        _confirmed_skipped: set[str] = set()
        #: Confirmed covers whose "(X Cover)" title suffix had been lost — see
        #: the repair below. Counted separately so the summary does not report
        #: a repair as a new detection.
        _repaired_titles: set[str] = set()
        #: Tracks whose stored cover verdict was RE-CONFIRMED by this pass with
        #: the SAME original artist. They are confirmed for the clear step, but
        #: they are not written again — a verdict that has not changed must not
        #: churn its DB row or audio-file tags on every scan.
        _verified_existing_ids: set[str] = set()

        # ── Overlay the CURRENT stored verdict ────────────────────────────
        # ``tracks`` is the caller's load-time snapshot. The track stage runs
        # before this pass and may have just written a cover verdict for this
        # album, so judging the snapshot made a flag set earlier in the SAME
        # scan invisible — and ``_clear_unconfirmed_verdicts`` then saw
        # "nothing stored" and left it set. One query also supplies the
        # freshness timestamps used below.
        _stored_state = self._load_cover_checked_map([t.get("id") for t in tracks])
        for track in tracks:
            _state = _stored_state.get(str(track.get("id") or "")) or {}
            if not _state:
                continue
            for _column in ("is_cover", "original_cover_artist", "cover_manual_override"):
                if _column in _state:
                    track[_column] = _state[_column]
            if _state.get("cover_last_checked") is not None:
                track["cover_last_checked"] = _state["cover_last_checked"]

        # ── Give a placeholder row the performer its file already knows ────
        # A VA compilation's DB row can still carry the album placeholder in
        # ``artist``: the track stage only replaces it when the metadata scan
        # RESOLVED the track, so an unresolved one keeps "Various Artists".
        # Every heuristic below is phrased relative to the performer, so such a
        # track was silently unassessable — the reported "It's a Sin" by Ghost
        # (MusicBrainz models it as a cover of the Pet Shop Boys' work) came
        # back "not a cover" with every step settling nothing. The file's own
        # ARTIST tag is the performer the operator sees, so it wins; the logged
        # recording's own artist credit is the network fallback.
        for track in tracks:
            if comparison_artist(track, artist):
                continue
            performer = self._file_tag_performer(track) or self._recording_performer(
                str(
                    track.get("recording_mbid")
                    or track.get("musicbrainz_trackid")
                    or track.get("mbid")
                    or ""
                )
            )
            if performer:
                track["artist"] = performer
                logger.debug(
                    "Placeholder track artist resolved for cover detection",
                    track=track.get("title"),
                    artist=performer,
                )

        if not force:
            for track in tracks:
                tid = track.get("id")
                if not tid:
                    continue
                # A user-locked verdict outranks every heuristic: never
                # re-detect it and never clear it. Say so — otherwise "clear
                # and lock", then re-scanning, looks like the fix silently did
                # nothing ("still Santana").
                if track.get("cover_manual_override"):
                    _confirmed_skipped.add(tid)
                    seen_track_ids.add(tid)
                    logger.info(
                        "Cover detection skipped — verdict is locked "
                        "(clear & lock); unlock on the track page to re-detect",
                        track=str(track.get("title") or ""),
                        original=str(track.get("original_cover_artist") or ""),
                    )
                    continue
                # ``_cover_recheck`` is set by the scan runner when this pass
                # stripped "(X Cover)" wording from the title: the stored
                # timestamp says "checked recently", but the evidence the
                # title-hint step needs only exists on THIS pass.
                #
                # On a non-forced scan only tracks WITHOUT a successfully
                # completed verdict are checked. The completion timestamp is
                # stamped only after a completed pass; a weak or contradictory
                # positive (no original, self-referential original, or a title
                # suffix naming someone else) is not a completed verdict and is
                # re-assessed. A forced scan bypasses this gate entirely.
                try:
                    from services.popularity.popularity_cache_policy import (
                        cover_verdict_is_complete,
                    )
                except Exception:
                    cover_verdict_is_complete = lambda _t: False
                if cover_verdict_is_complete(track):
                    _fresh_skipped.add(tid)
                    seen_track_ids.add(tid)
                    continue
                if self._stored_verdict_is_self_referential(track):
                    # A recording is never a cover OF ITS OWN PERFORMER, so a
                    # stored verdict saying exactly that is provably wrong. Do
                    # NOT let it suppress detection: fall through and assess the
                    # track properly, so the end of this function can clear it
                    # when nothing confirms it.
                    logger.debug(
                        "Stored cover verdict ignored — original artist is the "
                        "track's own performer",
                        track=track.get("title"),
                        original_artist=track.get("original_cover_artist"),
                    )

        # ⭐ The START line, emitted AFTER the skip scan above so the number of
        # tracks that actually need work is known. That number — not the album's
        # track count — is what makes the wait predictable: a re-scanned album
        # usually settles every verdict immediately and finishes in seconds,
        # while a first pass pays MusicBrainz round trips per track. Without this
        # split the two look identical from the outside.
        _to_check = [
            str(t.get("id")) for t in tracks
            if t.get("id") and str(t.get("id")) not in seen_track_ids
        ]
        _settled = len(seen_track_ids)
        if _to_check:
            log_unified(
                f"[COVER_DETECT] 🎨 Checking {len(_to_check)} track(s) for "
                f"'{artist} - {album}' ({_settled} already settled)"
            )
        else:
            log_unified(
                f"[COVER_DETECT] ✅ All {len(tracks)} track(s) already settled for "
                f"'{artist} - {album}' — nothing to check"
            )

        def _record(result: dict[str, Any], track: dict[str, Any]) -> None:
            _activity()
            # A track is never a cover OF ITS OWN performer. On a Various
            # Artists compilation the album artist is the placeholder
            # "Various Artists", which matches no real credit, so an
            # album-artist comparison concluded that e.g. P.O.D. was the
            # "original artist" of P.O.D.'s own recording and renamed nine of
            # "Little Nicky"'s twelve tracks to "<title> (P.O.D. Cover)".
            # Checked here, at the single funnel every detection path goes
            # through, so no path can reintroduce it.
            _orig = str(result.get("original_artist") or "").strip()
            # Compare against the TRACK artist, not the album artist. On a VA
            # compilation the album artist is "Various Artists"; the track row
            # (or the file/MB fallback resolved above) is the performer.
            _performer = comparison_artist(track, artist)
            _performer_usable = bool(_performer) and not is_track_artist_placeholder(_performer)
            _orig_usable = bool(_orig) and not is_track_artist_placeholder(_orig)
            if _orig_usable and _performer_usable and _same_artist(_orig, _performer):
                logger.debug(
                    "Cover result discarded: original equals the track's own artist",
                    track=track.get("title"),
                    artist=_performer,
                )
                return
            if _orig and not _orig_usable:
                logger.debug(
                    "Cover result discarded: original artist is a placeholder",
                    track=track.get("title"),
                    original_artist=_orig,
                )
                return
            if _orig and not _performer_usable:
                # A VA compilation row can still carry the "Various Artists"
                # placeholder when neither the file tag nor the recording
                # supplied a performer. The work evidence still names a concrete
                # original (OutKast for "Hey Ya!"), so save it rather than
                # discarding the only useful fact. The self-cover guard above
                # already ran for a usable performer.
                logger.debug(
                    "Cover original accepted despite unusable track artist",
                    track=track.get("title"),
                    track_artist=_performer or None,
                    original_artist=_orig,
                )
            _tid = str(result["track_id"])
            _stored_orig = str(track.get("original_cover_artist") or "").strip()
            if (
                self._is_cover_flagged(track)
                and _stored_orig
                and _orig
                and _same_artist(_stored_orig, _orig)
            ):
                # Same verdict the row already carries: it STANDS (so the
                # clear step must not touch it), but there is nothing to write.
                # Skipping the pending update keeps an unchanged cover from
                # rewriting its DB row and audio-file tags on every scan.
                _verified_existing_ids.add(_tid)
                seen_track_ids.add(_tid)
                # The verdict is genuine, so restore its "(X Cover)" suffix
                # if a previous pass stripped it. This repair runs only AFTER
                # detection has re-confirmed the verdict — doing it first (as
                # the old code did) stamped a bogus suffix onto a FALSE stored
                # verdict and then shielded it from re-assessment.
                _repair = self._suffix_repair_update(
                    track, artist, resolved_original=_orig,
                    allow_locked=bool(force),
                )
                if _repair is not None:
                    pending_updates.append(_repair)
                    _repaired_titles.add(_tid)
                log_scan_detail(
                    f"[COVER_DETECT] \u2713 '{track.get('title')}' still a cover "
                    f"(original={_orig})"
                )
                return
            if (
                self._is_cover_flagged(track)
                and _stored_orig
                and _orig
                and not _same_artist(_stored_orig, _orig)
            ):
                if track.get("cover_manual_override") and not force:
                    # A locked verdict is the user's decision; an ordinary scan
                    # must not overwrite it. (An EXPLICIT re-detect does — see
                    # the clear below.)
                    _confirmed_skipped.add(_tid)
                    seen_track_ids.add(_tid)
                    log_scan_detail(
                        f"[COVER_DETECT] '{track.get('title')}' verdict is "
                        f"locked at {_stored_orig} — not overwritten by {_orig}"
                    )
                    return
                # The stored verdict is a cover, but of the WRONG artist (the
                # reported stale "Santana"). Fall through and write the newly
                # resolved original over it — DB and FILE together — instead of
                # preserving the old attribution just because is_cover was set.
                log_unified(
                    f"[COVER_DETECT] correcting '{track.get('title')}': "
                    f"original {_stored_orig} -> {_orig}"
                )
            cover_results.append(result)
            seen_track_ids.add(_tid)
            _build = self._build_update(result, track)
            if force and track.get("cover_manual_override"):
                # ⭐ An EXPLICIT "run cover detection" supersedes a prior
                # "clear and lock". Without this the button silently did
                # nothing on a locked row and the wrong "(Santana Cover)" was
                # impossible to fix from the UI.
                _build["clear_manual_override"] = True
            pending_updates.append(_build)

            # ⭐ The ACTIONABLE event, so it goes to the scan log the operator
            # watches rather than only to ``info.log``. Covers are rare, so one
            # line per finding is cheap — and it is the line that explains why a
            # title is about to gain a "(X Cover)" suffix and a "Cover" genre.
            _conf = str(result.get("confidence") or "low")
            log_unified(
                f"[COVER_DETECT] cover: '{track.get('title')}' "
                f"-> originally by {_orig or 'unknown'} ({_conf})"
            )
            # Per-track detail at debug level, the same convention track_stage
            # records: one line per track per stage flooded the log before any
            # result was visible.
            log_scan_detail(
                f"[COVER_DETECT] \u2713 '{track.get('title')}' is a cover "
                f"(original={_orig or 'unknown'}, confidence={_conf})"
            )

        def _step_done(step: str, index: int) -> None:
            """Report movement after one detection technique has finished."""
            _activity()
            if not _to_check:
                # Every verdict was already settled, so the six techniques all
                # returned immediately and there is no wait to narrate.
                return
            _remaining = sum(
                1 for t in tracks
                if t.get("id") and str(t.get("id")) not in seen_track_ids
            )
            log_unified(
                f"[COVER_DETECT] step {index}/{_TOTAL_STEPS} ({step}) done — "
                f"{len(seen_track_ids)}/{len(tracks)} settled, {_remaining} queued"
            )

        #: Number of detection techniques below, so the progress line can say
        #: "step 3/6". Kept next to the calls it counts — see ``_step_done``.
        _TOTAL_STEPS = 6

        # Step 1: work-first detection — the metadata scan ALREADY resolved
        # each track's work (persisted as ``musicbrainz_workid`` / published
        # in-memory as ``work_mbid``). A cover and its original are BOTH
        # performances of the SAME work, so browsing the work's recordings —
        # ONE MusicBrainz request — is the complete candidate set: no title
        # search, no per-candidate recording fetches. Tracks the work answers
        # conclusively are SKIPPED from the expensive ISRC / recording-
        # relation / writer fan-out below (up to ~9 MB requests per writer),
        # which previously re-derived over the network what the metadata scan
        # had already logged.
        for track in tracks:
            _activity()
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break
            work_mbid = str(track.get("work_mbid") or "").strip()
            if not work_mbid:
                log_scan_detail(
                    f"[COVER_DETECT] '{track.get('title')}' has no stored work MBID"
                )
                continue
            # ⭐ ``comparison_artist`` — the TRACK artist, never a compilation's
            # album placeholder. Returns "" when neither names a performer.
            performer = comparison_artist(track, artist)
            if not performer:
                log_unified(
                    f"[COVER_DETECT] '{track.get('title')}': no usable track "
                    "performer — work lookup skipped"
                )
                continue
            if not self._work_title_matches_track(work_mbid, track.get("title", "")):
                # A stored work MBID must name THIS song. Trusting it made a
                # wrong work (e.g. Santana's "Smooth" on a "Smooth Criminal"
                # row) answer "Santana" forever, even on a forced pass.
                log_scan_detail(
                    f"[COVER_DETECT] stored work MBID does not name "
                    f"'{track.get('title')}' — ignoring it"
                )
                continue
            original = self._detect_via_work_id(
                work_mbid=work_mbid,
                performer=performer,
                exclude_mbid=str(
                    track.get("mbid") or track.get("recording_mbid") or ""
                ).strip(),
                track_year=_extract_track_year(track),
            )
            if original is None:
                # No usable work data — fall through to the deep pipeline.
                continue
            if not original:
                logger.debug(
                    "Work-first cover check: conclusive negative — performer "
                    "originated or wrote the work",
                    track=track.get("title"),
                    work_mbid=work_mbid,
                )
                seen_track_ids.add(tid)
                log_scan_detail(
                    f"[COVER_DETECT] \u2717 '{track.get('title')}' not a cover "
                    "(performer originated or wrote the work)"
                )
                continue
            logger.debug(
                "Cover detected via the logged work",
                track=track.get("title"),
                work_mbid=work_mbid,
                original_artist=original.get("artist"),
            )
            _record(self._result(tid, track.get("title", ""), original), track)

        _step_done("work lookup", 1)

        # Step 2: ISRC-based matching
        for track in tracks:
            _activity()
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break
            isrc = str(track.get("isrc") or "").strip()
            if not isrc:
                continue
            core = self._detect_via_isrc(
                isrc=isrc,
                title=track.get("title", ""),
                # ⭐ The track artist, resolved once. ``album_artist`` is passed
                # empty rather than the compilation placeholder it would
                # otherwise fall back to.
                album_artist="",
                track_artist=comparison_artist(track, artist),
                track_year=_extract_track_year(track),
            )
            if core:
                logger.debug("Cover detected via ISRC", track=track.get("title"), isrc=isrc)
                _record(self._result(tid, track.get("title", ""), core), track)

        _step_done("ISRC lookup", 2)

        # Step 3: MusicBrainz recording-relation detection
        # Per-track identity gate below — one VA album can mix resolved and
        # unresolved rows.
        _va_album = self._is_va_compilation(artist)
        # Rows with no identity but an album release known (stored or resolved
        # by name for this pass) can be resolved from the release tracklist.
        _needs_release_lookup = any(
            t.get("id")
            and str(t.get("id")) not in seen_track_ids
            and not self._track_has_logged_identity(t)
            for t in tracks
        )
        _album_release_mbid = (
            self._resolve_album_release_mbid(album, artist, tracks)
            if _needs_release_lookup
            and not self._pass_breaker_deferred
            and _mb_circuit_remaining() <= 0
            else ""
        )
        if _album_release_mbid:
            logger.debug(
                "Cover detection resolved the album release for unresolved rows",
                album=album, release_mbid=_album_release_mbid,
            )
        for track in tracks:
            _activity()
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break
            # An unresolved row is skipped only when the metadata pass already
            # confirmed a recording-search miss. Otherwise let the cover pass
            # resolve it by title + artist (or the album release tracklist) —
            # skipping every unlogged row hid covers whose metadata lookup was
            # interrupted or whose recording MusicBrainz only indexes under a
            # title variant.
            if not self._track_has_logged_identity(track):
                if self._metadata_search_miss_is_fresh(track):
                    continue
                if (
                    self._is_cover_flagged(track)
                    and not _va_album
                    and not _album_release_mbid
                ):
                    continue
                if not comparison_artist(track, artist):
                    # No real performer to search with or compare against.
                    continue
            mbid = self._resolve_recording_mbid(
                track, artist, album, default_release_mbid=_album_release_mbid,
                search_failed_stored=True,
            )
            if not mbid:
                continue
            track["mbid"] = mbid

            # ⭐⭐ THE TRACK'S OWN ARTIST, not the album's. A cover verdict is
            # about a PERFORMER, and on a compilation the album artist is the
            # placeholder "Various Artists" — comparing against it disabled the
            # writer check AND the "performer released it first" negative, which
            # is how Crowded House's own "Don't Dream It's Over" was attributed
            # to a later cover. See ``comparison_artist``.
            _performer = comparison_artist(track, artist)
            core = self._detect_via_recording_relation(
                recording_mbid=mbid,
                title=track.get("title", ""),
                performer=_performer,
                release_mbid=str(track.get("musicbrainz_album_mbid") or "").strip(),
                track_year=_extract_track_year(track),
                seed_recording=track.get("_mb_recording_detail"),
            )
            if core:
                logger.debug("Cover detected via recording relation", track=track.get("title"), mbid=mbid)
                _record(self._result(tid, track.get("title", ""), core), track)
            elif core is not None:
                # A conclusive NEGATIVE: the recording's work (or its absence)
                # says this is not a cover. Settle it so the writer/title
                # heuristics below cannot re-open the question.
                seen_track_ids.add(tid)

        _step_done("recording relations", 3)

        # Step 4: writer-based detection
        is_compilation = artist.lower() in _COMPILATION_ARTIST_NAMES
        writer_skip_all = False

        # ⭐ COLLECT WRITERS ONLY FOR TRACKS THE EARLIER STEPS DID NOT SETTLE.
        #
        # This used to run BEFORE step 1, so every track paid writer resolution
        # (a DB read, and for a row without a writer a recording search plus a
        # ``get_recording`` fetch) even when the work-first step went on to
        # settle the track without a writer ever being consulted. Building it
        # here — after the work, ISRC and relation steps — skips that work for
        # every track those steps answered.
        track_writers = (
            {}
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0
            else self._collect_track_writers(tracks, artist, seen_track_ids)
        )
        if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
            self._pass_breaker_deferred = True

        if not is_compilation and track_writers:
            coverage = writer_coverage_for_artist(self.db_conn, artist)
            if coverage < 0.10:
                logger.info(
                    "Writer coverage low — skipping writer-based detection",
                    artist=artist,
                    coverage_pct=coverage * 100,
                )
                writer_skip_all = True

        track_artist_coverage_cache: dict[str, float] = {}

        for tid, info in track_writers.items():
            _activity()
            if tid in seen_track_ids or writer_skip_all:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break

            source = tracks_by_id.get(tid, {})
            # ⭐ The TRACK's artist. Falling back to the album artist is the bug
            # this whole pass is being fixed for: on a compilation that fallback
            # is "Various Artists", and every writer comparison below then
            # answers "no" without looking at the performer at all.
            performer = str(info.get("track_artist") or "").strip()
            if not performer or is_track_artist_placeholder(performer):
                performer = comparison_artist(source, artist)
            if not performer:
                continue

            if is_compilation:
                ta = info.get("track_artist", "") or ""
                if ta not in track_artist_coverage_cache:
                    track_artist_coverage_cache[ta] = writer_coverage_for_artist(self.db_conn, ta)
                if track_artist_coverage_cache[ta] < 0.10:
                    continue

            # If ANY credited writer on the track is the performer (or a band
            # member of the performer), they wrote the song themselves — do not
            # search other writers to turn a co-written original into a cover.
            if any(self._is_writer_same_as_artist(w, performer) for w in info.get("writers", [])):
                continue

            for writer in info.get("writers", []):
                if self._is_writer_same_as_artist(writer, performer):
                    continue
                if track_has_original_by_artist(self.db_conn, performer, info["title"]):
                    break
                if is_common_writer_for_artist(
                    self.db_conn, writer, artist, track_artist=info.get("track_artist"),
                ):
                    break

                search_title = _COVER_SUFFIX_RE.sub("", info["title"]).strip() or info["title"]
                original = self._find_original_recording(
                    search_title,
                    writer,
                    album_artist=performer,
                    track_year=_extract_track_year(source),
                )
                if not original:
                    continue
                if _same_artist(original.get("artist", ""), performer):
                    break

                # Pass the source track, not the writer-info dict, so the
                # update carries a usable file_path.
                logger.debug("Cover detected via writer matching", track=info["title"], writer=writer)
                _record(
                    self._result(tid, info["title"], original, writer=writer),
                    source,
                )
                break

        _step_done("writer matching", 4)

        # Step 5: heuristic title-based detection
        for track in tracks:
            _activity()
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break
            # Do not trust a title "(X Cover)" suffix that was previously
            # injected by our own scanner when ``force=True`` is re-evaluating
            #whether the track is actually a cover!
            if force and self._is_cover_flagged(track) and not track.get("cover_manual_override"):
                continue
            title = track.get("title", "")
            # Album text is deliberately excluded: an album-level annotation
            # previously applied the same hint artist to every track.
            hint = self._detect_cover_hint_from_text(title)
            has_annotation = _has_cover_annotation(title)
            if not hint and not has_annotation:
                continue

            # ⭐ OUR OWN ANNOTATION IS NOT EVIDENCE OF ITSELF.
            #
            # When the title already names the verdict we STORED — ``is_cover``
            # plus the SAME ``original_cover_artist`` — reading the suffix back
            # re-confirms a possibly WRONG attribution on every non-forced pass.
            # The reported "Smooth Criminal (Santana Cover)": a forced pass
            # resolved/cleared it, then the popularity scan read the suffix,
            # resolved "Santana" from his own annotation and put it straight
            # back, so ``_clear_unconfirmed_verdicts`` could never remove it.
            #
            # Drop the hint. The work/ISRC/recording/writer steps above (and the
            # writer fallback below) are the real evidence; if none of them
            # confirms it, the pass leaves the track unconfirmed and the clear
            # step removes the stale verdict. A title annotation that is NOT our
            # stored verdict (nothing stored yet, or a DIFFERENT artist named)
            # is still honoured.
            _stored_original = str(track.get("original_cover_artist") or "").strip()
            if (
                hint
                and _stored_original
                and not track.get("cover_manual_override")
                and self._is_cover_flagged(track)
                and _same_artist(hint, _stored_original)
            ):
                hint = None

            # ⭐ THE TRACK'S OWN ARTIST. Every test below asks "is this the
            # performer's own song?", and on a compilation the album artist is
            # "Various Artists" — which made all three vacuous.
            _performer = comparison_artist(track, artist)

            base_title = _COVER_SUFFIX_RE.sub("", title).strip()
            if (
                base_title
                and base_title.lower() != title.lower()
                and _performer
                and track_has_original_by_artist(self.db_conn, _performer, base_title)
            ):
                continue

            resolved = (
                {"artist": hint, "year": None, "confidence": "low"}
                if hint else None
            )
            resolved_writer = ""
            writers_for_track = (track_writers.get(tid) or {}).get("writers", [])

            if writers_for_track and base_title:
                for wr in writers_for_track:
                    if _performer and self._is_writer_same_as_artist(wr, _performer):
                        continue
                    mb_orig = self._find_original_recording(
                        base_title,
                        wr,
                        album_artist=_performer,
                        track_year=_extract_track_year(track),
                    )
                    if mb_orig and not _same_artist(mb_orig.get("artist", ""), _performer):
                        resolved = mb_orig
                        resolved_writer = wr
                        break

            if resolved is None:
                # The suffix named a cover act, not an original. Writer
                # evidence above is the only reliable identity; do not invent
                # one when it found nothing.
                continue

            logger.debug("Cover detected via title hint", track=title, original_artist=resolved.get("artist"))
            _record(self._result(tid, title, resolved, writer=resolved_writer), track)

        _step_done("title hints", 5)

        # Step 6: work-based fallback
        for track in tracks:
            _activity()
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            if self._pass_breaker_deferred or _mb_circuit_remaining() > 0:
                self._pass_breaker_deferred = True
                break
            if not self._is_cover_flagged(track):
                continue
            if (track.get("original_cover_artist") or "").strip() and not force:
                continue

            work_mbid = str(track.get("work_mbid") or track.get("musicbrainz_workid") or "").strip()
            # ⭐ THE TRACK'S OWN ARTIST — see ``comparison_artist``. Both arms
            # below phrase their answer relative to the performer.
            _performer = comparison_artist(track, artist)
            if work_mbid and not self._work_title_matches_track(
                work_mbid, track.get("title", "")
            ):
                # Same rule as step 1: a stored work that does not name this
                # song must not answer for it. Fall through to resolving the
                # recording (itself title-validated) instead.
                log_scan_detail(
                    f"[COVER_DETECT] stored work MBID does not name "
                    f"'{track.get('title')}' — resolving from the recording"
                )
                work_mbid = ""
            if work_mbid:
                logger.debug("Using pre-fetched work_mbid for cover fallback", track=track.get("title"), work_mbid=work_mbid)
                original = self._earliest_work_recording(
                    work_ids={work_mbid},
                    search_title=canonical_track_title(track.get("title", "")) or track.get("title", ""),
                    exclude_mbid=str(track.get("mbid") or track.get("recording_mbid") or ""),
                    album_artist=_performer,
                    confidence="medium",
                    track_year=_extract_track_year(track),
                )
            else:
                # Same per-row identity gate as Step 3: an unresolved row may
                # search unless the metadata pass confirmed it has no match.
                # A flagged row without an album release needs a logged
                # identity; it is only re-checked through the stored-work path.
                if not self._track_has_logged_identity(track):
                    if self._metadata_search_miss_is_fresh(track):
                        continue
                    if not _va_album and not _album_release_mbid:
                        continue
                    if not _performer:
                        continue
                mbid = self._resolve_recording_mbid(
                    track, artist, album, default_release_mbid=_album_release_mbid,
                    search_failed_stored=True,
                )
                if not mbid:
                    continue
                track["mbid"] = mbid
                original = self._find_original_via_work_lookup(
                    mbid,
                    track.get("title", ""),
                    _performer,
                    track_year=_extract_track_year(track),
                )

            if not original:
                continue

            logger.debug("Cover detected via work fallback", track=track.get("title"))
            _record(self._result(tid, track.get("title", ""), original), track)

        _step_done("work fallback", 6)

        # Count only the lookups that are still UNRESOLVED due to the provider.
        # The raw circuit counter also increments for a transient 5xx that was
        # retried successfully — treating that as an outage wrongly suppressed
        # tag writes, cleared verdicts and durable retries for an album that
        # actually completed its cover pass.
        _mb_dropped = max(
            int(self._pass_deferred_lookups or 0),
            int(self._pass_failed_lookups or 0),
        )
        _breaker_open = _mb_circuit_remaining() > 0
        if (getattr(self, "_pass_breaker_deferred", False) or _breaker_open) and _mb_dropped == 0:
            _mb_dropped = 1
        _incomplete = bool(_mb_dropped) or _breaker_open
        _retry_queued = 0

        try:
            from services.enrichment import cover_retry_queue as _crq

            if not _incomplete and _crq.backlog_count() == 0:
                _crq.release_rescan_hold()
        except Exception:
            pass

        # ⭐ Announced BEFORE the database write and the per-file tag rewrite
        # below, because those are the remaining slow part (one mutagen write per
        # confirmed cover) and the operator would otherwise see the detection
        # finish and then wait again with no explanation.
        if pending_updates and not _incomplete:
            log_unified(
                f"[COVER_DETECT] writing tags for {len(pending_updates)} cover(s)…"
            )

        if pending_updates:
            from db.repositories.cover_detection_repository import build_cover_title

            successful = {
                str(t) for t in apply_cover_metadata_batch(self.db_conn, pending_updates)
            }
            if not _incomplete:
                for update in pending_updates:
                    tid = str(update.get("track_id") or "")
                    if tid not in successful:
                        continue
                    fp = str(update.get("file_path") or "").strip()
                    if not fp:
                        continue
                    _full_title = build_cover_title(
                        update.get("title", ""), update.get("original_artist", "")
                    )
                    if _full_title:
                        self._update_file_metadata(
                            fp,
                            _full_title,
                            [],
                            original_artist=str(
                                update.get("original_artist") or ""
                            ).strip(),
                        )

        if not _incomplete:
            # ── Clear verdicts that this pass could NOT confirm ────────────
            self._clear_unconfirmed_verdicts(
                tracks,
                confirmed_ids=(
                    {str(r.get("track_id")) for r in cover_results}
                    | _repaired_titles
                    | _verified_existing_ids
                ),
                fresh_skipped=_fresh_skipped,
                confirmed_skipped=_confirmed_skipped,
                force=force,
            )
        else:
            log_scan_detail(
                "[COVER_DETECT] incomplete pass — preserving stored verdicts "
                "and deferring clears, file tags and Navidrome rescans"
            )
            try:
                _retry_queued = self._defer_album_cover_retry(
                    artist,
                    album,
                    dropped=_mb_dropped,
                    reason="provider outage",
                )
                if _retry_queued:
                    log_unified(
                        "[COVER_DETECT] queued 1 album retry for durable cover retry"
                    )
            except Exception as exc:
                logger.debug("Cover retry queue enqueue failed", error=str(exc))

        # ⚠️ DO NOT STAMP A PASS THAT NEVER REACHED THE PROVIDER.
        #
        # ``_persist_checked`` writes ``cover_last_checked`` for every assessed
        # track, and a fresh stamp makes the next scan SKIP that track for the
        # whole re-check window. When the circuit breaker drops MusicBrainz
        # requests mid-pass, the lookups that would have produced a verdict
        # never happened — stamping anyway means the "INCOMPLETE - re-run when
        # it recovers" advice is false: the next pass skips exactly the tracks
        # that were not checked. Leave the timestamps alone when partial.
        if _incomplete:
            log_scan_detail(
                "[COVER_DETECT] not stamping cover_last_checked for "
                f"{len(tracks)} track(s): {_mb_dropped} MusicBrainz "
                "request(s) dropped during a provider outage"
            )
        else:
            log_scan_detail("[COVER_DETECT] persisting cover_last_checked timestamps…")
            self._persist_checked(tracks, _fresh_skipped)

        _checked = len(_to_check)
        # ⭐ Report the covers the ALBUM HAS, not only the ones this pass wrote.
        # A re-scanned album re-confirms every stored verdict through the same
        # six techniques and then skips the write, so counting writes alone made
        # an 11-cover album report "0 cover(s)" — the operator read that as a
        # failed detection even though the breakdown said already-confirmed=11.
        # ``new`` keeps the distinction visible; the leading number is the total.
        _already_confirmed = len(_verified_existing_ids) + sum(
            1 for tid in (_confirmed_skipped | _fresh_skipped)
            if self._is_cover_flagged(tracks_by_id.get(tid) or {})
        )
        _cover_total = len(cover_results) + _already_confirmed
        # Published for reporting callers: the returned list below carries only
        # the verdicts WRITTEN this pass, so a re-confirmed album would look
        # coverless to anyone counting it.
        self.last_pass_counts = {
            "cover_total": _cover_total,
            "new_count": len(cover_results),
            "repaired_count": len(_repaired_titles),
            "dropped_requests": _mb_dropped,
            "incomplete": bool(_mb_dropped),
        }
        if _retry_queued:
            self.last_pass_counts["retry_queued"] = _retry_queued
        if _mb_dropped:
            self.last_pass_counts["incomplete_reason"] = "musicbrainz_provider_outage"
        if getattr(self, "_pass_breaker_deferred", False):
            self.last_pass_counts["deferred"] = True
        log_unified(
            f"[COVER_DETECT] ✅ Cover check complete — {artist} - {album}: "
            f"{_cover_total} cover(s) "
            f"(new={len(cover_results)}) | "
            f"checked={_checked}, settled-verdict={len(_fresh_skipped)}, "
            f"already-confirmed={_already_confirmed}"
            + (f", titles-repaired={len(_repaired_titles)}" if _repaired_titles else "")
            + (
                f", INCOMPLETE — {_mb_dropped} MusicBrainz request(s) dropped "
                "during a provider outage; durable retry queued"
                if _mb_dropped
                else ""
            )
        )

        logger.debug(
            "Cover detection complete",
            album=album,
            found_count=_cover_total,
            new_count=len(cover_results),
            dropped_requests=_mb_dropped,
            incomplete=bool(_mb_dropped),
        )
        _repair_results = [
            {
                "track_id": u["track_id"],
                "title": u.get("title", ""),
                "is_cover": True,
                "original_artist": u.get("original_artist", ""),
                "original_year": None,
                "writer": "",
                "confidence": "stored",
                "repaired": True,
            }
            for u in pending_updates
            if str(u.get("track_id")) in _repaired_titles
        ]
        return cover_results + _repair_results

    def _suffix_repair_update(
        self,
        track: dict[str, Any],
        album_artist: str = "",
        *,
        resolved_original: str = "",
        allow_locked: bool = False,
    ) -> dict[str, Any] | None:
        """An update restoring a confirmed cover's "(X Cover)" title, or None.

        Only for a track whose verdict names an original artist, whose title
        lacks a matching suffix, that is not user-locked, and whose original is
        not its own performer (a self-referential verdict is wrong and must not
        be written into the title).

        ``resolved_original`` is the original THIS pass just re-confirmed. It
        wins over the stored value so a repair can never write back an older
        attribution; when it is absent the stored value is used.

        ``allow_locked`` is set for an EXPLICIT re-detect (the album/track page
        button, which runs forced). A user-locked verdict used to block the
        repair entirely, so a title stuck on the wrong "(Santana Cover)" could
        never be rewritten even after detection re-confirmed Michael Jackson.
        The repair then also clears the lock.
        """
        if track.get("cover_manual_override") and not allow_locked:
            logger.info(
                "Cover title repair skipped — verdict is locked",
                track=track.get("title"),
                original=str(track.get("original_cover_artist") or ""),
            )
            return None
        if not self._is_cover_flagged(track):
            return None
        original = (
            str(resolved_original or "").strip()
            or str(track.get("original_cover_artist") or "").strip()
        )
        title = str(track.get("title") or "").strip()
        if not original or not title:
            return None
        # An existing suffix is only acceptable when it names THIS original.
        # "(Kidz Bop Cover)" on a track whose stored original is OutKast is a
        # stale attribution and must be rebuilt, not treated as already repaired.
        _suffix_match = re.search(r"\(([^)]+?)\s+cover\)\s*$", title, re.IGNORECASE)
        if _suffix_match and _same_artist(_suffix_match.group(1), original):
            # The TITLE is right, but the FILE may still carry an older
            # ORIGINAL_COVER_ARTIST (e.g. "Santana"). The Navidrome import reads
            # that tag back, so leaving it stale re-introduces the wrong verdict
            # on the next scan. Write the whole verdict once; afterwards this is
            # a no-op and the file is not touched again.
            if self._file_cover_tags_are_current(
                str(track.get("file_path") or ""), original, expected_title=title
            ):
                # Deliberately visible: this is the "nothing to do" case. It
                # proves the DB title, the file title and the cover tags all
                # already name `original`, so a value still showing the OLD
                # attribution is coming from another surface (Navidrome's index,
                # a player cache) — not from this row.
                logger.info(
                    "Cover verdict already current on disk — nothing to rewrite",
                    track=str(track.get("title") or ""),
                    original=original,
                    manual_override=bool(track.get("cover_manual_override")),
                )
                return None
        if _has_cover_annotation(title) and not _suffix_match:
            return None
        if is_track_artist_placeholder(original):
            return None
        performer = comparison_artist(track, album_artist)
        if performer and _same_artist(original, performer):
            return None
        update = self._build_update(
            {
                "track_id": str(track.get("id")),
                "original_artist": original,
                "confidence": "stored",
            },
            track,
        )
        # Keep the reason the original detection recorded.
        update["is_cover_reason"] = (
            str(track.get("is_cover_reason") or "").strip() or update["is_cover_reason"]
        )
        if track.get("cover_manual_override") and allow_locked:
            # The explicit re-detect that permitted this repair also releases
            # the lock, so later scans can maintain the verdict again.
            update["clear_manual_override"] = True
        return update

    def _clear_unconfirmed_verdicts(
        self,
        tracks: list[dict[str, Any]],
        confirmed_ids: set[str],
        fresh_skipped: set[str],
        confirmed_skipped: set[str],
        force: bool,
    ) -> None:
        """Clear stored cover verdicts this pass did not confirm.

        Also strips any stale ``(X Cover)`` suffix from the track's title in
        both the database and the underlying audio file so previously poisoned
        titles (e.g. ``Totalimmortal (The Offspring Cover)``) are restored to
        their clean original title.
        """
        to_clear: list[dict[str, Any]] = []
        for track in tracks:
            tid = str(track.get("id") or "")
            if not tid:
                continue
            if track.get("cover_manual_override"):
                continue
            if tid in confirmed_ids or tid in confirmed_skipped or tid in fresh_skipped:
                continue
            if not self._is_cover_flagged(track) and not self._cover_has_original_artist(track):
                continue  # nothing stored — nothing to clear
            to_clear.append(track)

        if not to_clear:
            return

        from sqlalchemy import text as _text
        from db.engine import db_session as _db_session
        from helpers.logging_config import log_scan_detail, log_unified

        # ⭐ This phase used to be completely silent until it finished, so a
        # slow music volume (each cleared verdict rewrites a whole audio file)
        # was indistinguishable from a hung scan. Announce it.
        log_unified(
            f"[COVER_DETECT] clearing {len(to_clear)} unconfirmed cover "
            f"verdict(s)…"
        )

        cleared = 0
        #: ``(file_path, title)`` for rows this pass actually cleared.
        cleared_files: list[tuple[str, str | None]] = []
        for track in to_clear:
            tid = str(track.get("id") or "")
            raw_title = str(track.get("title") or "").strip()
            clean_title = _COVER_SUFFIX_RE.sub("", raw_title).strip() or raw_title
            title_changed = bool(clean_title and clean_title != raw_title)

            try:
                with _db_session() as session:
                    if title_changed:
                        result = session.execute(
                            _text(
                                "UPDATE tracks SET is_cover = 0, "
                                "original_cover_artist = NULL, "
                                "title = :title, "
                                "is_cover_reason = :reason "
                                "WHERE CAST(id AS TEXT) = :id "
                                "AND cover_manual_override IS NOT TRUE"
                            ),
                            {
                                "title": clean_title,
                                "reason": (
                                    "Deep cover detection found no evidence: "
                                    "MusicBrainz work relations, ISRC, recording "
                                    "relations and writer coverage all negative"
                                ),
                                "id": tid,
                            },
                        )
                    else:
                        result = session.execute(
                            _text(
                                "UPDATE tracks SET is_cover = 0, "
                                "original_cover_artist = NULL, "
                                "is_cover_reason = :reason "
                                "WHERE CAST(id AS TEXT) = :id "
                                "AND cover_manual_override IS NOT TRUE"
                            ),
                            {
                                "reason": (
                                    "Deep cover detection found no evidence: "
                                    "MusicBrainz work relations, ISRC, recording "
                                    "relations and writer coverage all negative"
                                ),
                                "id": tid,
                            },
                        )
                    rowcount = int(result.rowcount or 0)
                # ⚠️ THE FILE WORK RUNS AFTER THE TRANSACTION COMMITS.
                #
                # ``_clear_cover_file_tags`` copies and rewrites the WHOLE audio
                # file, and it used to run INSIDE the ``with _db_session()``
                # block: the UPDATE's row lock and a pooled connection stayed
                # held for the entire file copy. On a slow/network music volume
                # that kept the ``tracks`` row locked for seconds per track,
                # stalling the scan's own writes and cancelling autovacuum's
                # truncate — the "stuck after step 6" report and the noisy
                # ``canceling autovacuum task`` lines.
                if rowcount > 0:
                    cleared += 1
                    fp = str(track.get("file_path") or "").strip()
                    if fp:
                        cleared_files.append(
                            (fp, clean_title if title_changed else None)
                        )
            except Exception as exc:
                logger.debug("Cover verdict clear failed", track_id=tid, error=str(exc))

        for index, (fp, cleared_title) in enumerate(cleared_files, 1):
            log_scan_detail(
                f"[COVER_DETECT] clearing file tags {index}/{len(cleared_files)}: {fp}"
            )
            # The FILE TAG MUST GO TOO. Clearing only the DB row leaves
            # ``IS_COVER`` on disk; the next Navidrome import reads it back
            # (OpenSubsonic's ``tags``) and re-flags the track, so the false
            # verdict survives every scan and keeps showing up in the Great
            # Covers playlist.
            self._clear_cover_file_tags(fp, cleared_title)

        if cleared_files:
            log_unified(
                f"[COVER_DETECT] cleared file tags for {len(cleared_files)} track(s)"
            )
        if cleared:
            logger.info(
                "Cleared unconfirmed cover verdicts",
                count=cleared,
                album_tracks=len(tracks),
            )

    def _persist_checked(self, tracks: list[dict[str, Any]], skipped: set[str]) -> None:
        try:
            assessed = [
                str(t.get("id"))
                for t in tracks
                if t.get("id") and str(t.get("id")) not in skipped
            ]
            if not assessed:
                return
            from sqlalchemy import text as _text
            from db.engine import db_session as _db_session

            placeholders = ", ".join(f":tid{i}" for i in range(len(assessed)))
            with _db_session() as session:
                session.execute(
                    _text(
                        f"UPDATE tracks SET cover_last_checked = :checked "
                        f"WHERE CAST(id AS TEXT) IN ({placeholders})"
                    ),
                    {
                        "checked": datetime.now(timezone.utc).isoformat(),
                        **{f"tid{i}": t for i, t in enumerate(assessed)},
                    },
                )
        except Exception as exc:
            logger.debug("cover_last_checked persist failed", error=str(exc))

    # -- quick check ------------------------------------------------------

    def is_cover(
        self,
        title: str,
        artist: str,
        composer: str | None = None,
        writer: str | None = None,
    ) -> bool:
        if not title:
            return False
        if _COVER_SUFFIX_RE.search(title):
            return True
        # Word-boundary match; a bare "cover" substring matched "Cover Me",
        # "Undercover" and "Discover".
        if _COVER_WORD_RE.search(title):
            return True
        if composer or writer:
            for candidate in (composer, writer):
                if candidate and not names_match(candidate, artist):
                    return False
        return False

    # -- ISRC -------------------------------------------------------------

    def _detect_via_isrc(
        self,
        isrc: str,
        title: str,
        album_artist: str,
        track_artist: str = "",
        track_year: int | None = None,
    ) -> dict[str, Any] | None:
        """Resolve an original via recordings sharing the track's ISRC.

        An ISRC identifies one specific recording, so a differently-credited
        recording sharing it is weak evidence, not proof. Confidence is capped
        at medium and a known year is required.
        """
        performer = str(track_artist or "").strip() or str(album_artist or "").strip()
        if not performer or is_track_artist_placeholder(performer):
            logger.debug(
                "ISRC cover check skipped: no usable track performer",
                track=title,
                performer=performer or None,
            )
            return None
        try:
            recordings = self._mb_call(
                lambda: self.mb.lookup_by_isrc(
                    isrc, inc="artist-credits+releases+work-rels+recording-rels"
                ),
                label="lookup_by_isrc",
            ) or []
            if not recordings:
                return None
            recordings = [_ngs_relations(r) for r in recordings if isinstance(r, dict)]

            earliest: dict[str, Any] | None = None
            earliest_year = 9999
            performer_earliest_year = (
                int(track_year)
                if isinstance(track_year, int) and 1900 <= track_year <= 2100
                else 9999
            )

            for rec in recordings:
                if not rec.get("id"):
                    continue
                rec_artist = artist_from_credit(rec.get("artist-credit", []))
                if not rec_artist:
                    continue
                year = year_from_recording(rec)
                if _same_artist(rec_artist, performer):
                    if year is not None and year < performer_earliest_year:
                        performer_earliest_year = year
                    continue
                # Skip candidates that are themselves annotated or modelled as covers.
                if _has_cover_annotation(str(rec.get("title") or "")):
                    continue
                if _all_cover_work_ids(rec):
                    continue
                if year is not None and year < earliest_year:
                    earliest_year = year
                    earliest = {"artist": rec_artist, "year": year, "confidence": "medium"}

            if earliest and performer_earliest_year <= earliest_year:
                return None

            if earliest:
                logger.info(
                    "ISRC-based cover detected",
                    track=title,
                    original_artist=earliest["artist"],
                )
            return earliest
        except Exception as exc:
            logger.debug("ISRC lookup failed", isrc=isrc, error=str(exc))
            return None

    # -- recording relations ----------------------------------------------

    def _cover_relation_target(
        self,
        recording: dict[str, Any],
        recording_mbid: str,
        performer: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Return the recording this one is a cover *of*, if modelled."""
        for rel in recording.get("recording-relation-list", []) or []:
            if not isinstance(rel, dict):
                continue
            rt = str(rel.get("type", "")).strip().lower()
            direction = str(rel.get("direction", "forward")).strip().lower()
            # Forward only: a backward "cover" relation means the target is a
            # cover of this recording, not its original.
            if rt != "cover" or direction != "forward":
                continue
            orig_rec = rel.get("recording") or {}
            orig_id = str(orig_rec.get("id") or "")
            if not orig_id or orig_id == recording_mbid:
                continue

            orig_artist = artist_from_credit(orig_rec.get("artist-credit", []))
            orig_year = year_from_recording(orig_rec)
            if not orig_artist or orig_year is None:
                details = self._get_recording(orig_id, "artist-credits+releases")
                if details:
                    orig_artist = orig_artist or artist_from_credit(
                        details.get("artist-credit", [])
                    )
                    if orig_year is None:
                        orig_year = year_from_recording(details)
            if not orig_artist:
                continue
            # A relation pointing back at the performer is not a cover — it is
            # the performer's own recording, mis-modelled upstream.
            if performer and _same_artist(orig_artist, performer):
                continue
            return (
                {"artist": orig_artist, "year": orig_year, "confidence": "high"},
                orig_id,
            )
        return None, None

    def _resolve_cover_chain(
        self,
        recording_mbid: str,
        performer: str,
        seed_recording: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Follow cover relations to the root of the chain (memoized per pass)."""
        cache_key = (
            str(recording_mbid or ""),
            str(performer or "").strip().casefold(),
        )
        if cache_key in self._cover_chain_cache:
            cached = self._cover_chain_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        visited: set[str] = {recording_mbid}
        current_id = recording_mbid
        best: dict[str, Any] | None = None
        _first = True

        for _ in range(_MAX_COVER_CHAIN_DEPTH):
            if _first and seed_recording:
                recording = seed_recording
            else:
                recording = self._get_recording(
                    current_id, "recording-rels+artist-credits+releases"
                )
            _first = False
            if not recording:
                break
            core, next_id = self._cover_relation_target(
                recording, current_id, performer
            )
            if not core or not next_id or next_id in visited:
                break
            visited.add(next_id)
            best = core
            current_id = next_id

        if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
            self._cover_chain_cache[cache_key] = copy.deepcopy(best)
        if best:
            logger.debug(
                "Cover chain resolved",
                seed=recording_mbid,
                hops=len(visited) - 1,
                original_artist=best.get("artist"),
            )
        return copy.deepcopy(best)

    def _original_from_cover_work(
        self,
        work_ids: set[str],
        *,
        performer: str,
        exclude_mbid: str = "",
        track_year: int | None = None,
    ) -> dict[str, Any] | None:
        """Original artist of a cover, from the covered WORK's own recordings.

        Called when MusicBrainz explicitly states the recording is a cover of
        ``work_ids`` (so ``allow_writer_check=False`` is passed to avoid
        short-circuiting if a writer covers their own earlier band's work).
        """
        for work_id in sorted(work_ids or ()):
            try:
                original = self._detect_via_work_id(
                    work_mbid=work_id,
                    performer=performer,
                    exclude_mbid=exclude_mbid,
                    track_year=track_year,
                    allow_writer_check=False,
                )
            except Exception as exc:
                logger.debug("Cover-work original lookup failed", work_mbid=work_id, error=str(exc))
                continue
            if original:
                return {**original, "confidence": "high"}
        return None

    def _artist_bands(self, artist_id: str) -> list[dict[str, str]]:
        """Performing identities linked to a writer: ``[{"id", "name", "kind"}]``."""
        if not artist_id:
            return []
        with self._mem_lock:
            cached = self._artist_band_cache.get(artist_id)
        if cached is not None:
            return cached
        process_cached = _artist_cache_get(_PROCESS_ARTIST_RELS_CACHE, artist_id)
        if process_cached is not _MISS:
            with self._mem_lock:
                self._artist_band_cache[artist_id] = process_cached
            return copy.deepcopy(process_cached)
        if artist_id in getattr(self, "_pass_failed_artist_ids", set()):
            return []
        bands: list[dict[str, str]] = []
        drops_before = self._drops_seen()
        raw = self._mb_call(
            lambda: self.mb.get_artist(artist_id, inc="artist-rels") or {},
            label="get_artist",
        )
        if raw is not None:
            details = _ngs_relations(raw)
            for rel in details.get("artist-relation-list", []) or []:
                rtype = str(rel.get("type", "")).strip().lower()
                if rtype == "is person":
                    kind = "alias"
                elif rtype in {"member of band", "member"}:
                    kind = "band"
                else:
                    continue
                band = rel.get("artist") or {}
                bid = str(band.get("id") or "").strip()
                if bid and bid != artist_id and all(b["id"] != bid for b in bands):
                    bands.append({
                        "id": bid,
                        "name": str(band.get("name") or "").strip(),
                        "kind": kind,
                    })
        clean_answer = (
            raw is not None
            and self._drops_seen() == drops_before
            and _mb_circuit_remaining() <= 0
        )
        if bands or clean_answer:
            with self._mem_lock:
                self._artist_band_cache[artist_id] = bands
            if clean_answer:
                _artist_cache_set(_PROCESS_ARTIST_RELS_CACHE, artist_id, bands)
        else:
            self._pass_failed_artist_ids.add(artist_id)
        return bands

    def _work_base_ids(self, work_id: str) -> list[dict[str, str]]:
        """Base works linked by MusicBrainz ``based on`` / ``version of``.

        Only same-titled bases are accepted: a derivative work with a different
        title is not necessarily a cover of the base (it can be a sample,
        interpolation or adaptation), and treating it as one would rename
        unrelated tracks.
        """
        if work_id in self._work_base_cache:
            return self._work_base_cache[work_id]
        bases: list[dict[str, str]] = []
        drops_before = self._drops_seen()
        raw = self._mb_call(
            lambda: self.mb.get_work(work_id, inc="work-rels") or {},
            label="get_work(work-rels)",
        )
        if raw is not None:
            work = _ngs_relations(raw)
            title_key = canonical_track_title(str(work.get("title") or ""))
            for rel in work.get("work-relation-list", []) or []:
                if not isinstance(rel, dict):
                    continue
                if str(rel.get("type") or "").strip().lower() not in {
                    "based on", "version of",
                }:
                    continue
                target = rel.get("work") or {}
                target_id = str(target.get("id") or "").strip()
                target_title = str(target.get("title") or "").strip()
                if not target_id:
                    continue
                if (
                    title_key
                    and target_title
                    and canonical_track_title(target_title) != title_key
                ):
                    continue
                if all(existing["id"] != target_id for existing in bases):
                    bases.append({"id": target_id, "title": target_title})
        clean_answer = (
            raw is not None
            and self._drops_seen() == drops_before
            and _mb_circuit_remaining() <= 0
        )
        if clean_answer:
            self._work_base_cache[work_id] = bases
        return bases

    def _work_writers(self, work_id: str) -> tuple[str, list[dict[str, str]]]:
        """``(work title, [{"id", "name"} writers])`` for a work."""
        with self._mem_lock:
            cached = self._work_writer_cache.get(work_id)
        if cached is not None:
            return cached[0], [dict(w) for w in cached[1]]
        drops_before = self._drops_seen()
        raw = self._mb_call(
            lambda: self.mb.get_work(work_id, inc="artist-rels") or {},
            label="get_work(artist-rels)",
        )
        if raw is None:
            return "", []
        work = _ngs_relations(raw)
        writers: list[dict[str, str]] = []
        for rel in work.get("artist-relation-list", []) or []:
            if str(rel.get("type", "")).lower() not in _WRITER_RELATION_TYPES:
                continue
            artist = rel.get("artist") or {}
            wid = str(artist.get("id") or "").strip()
            if wid and all(w["id"] != wid for w in writers):
                writers.append({"id": wid, "name": str(artist.get("name") or "").strip()})
        title = str(work.get("title") or "").strip()
        # Cache a clean empty answer too, so a work with no writer credits is
        # not re-fetched once per track on a compilation album. A dropped or
        # breaker-tripped lookup is NEVER cached as a negative miss.
        clean_answer = (
            self._drops_seen() == drops_before
            and _mb_circuit_remaining() <= 0
        )
        if writers or clean_answer:
            with self._mem_lock:
                self._work_writer_cache[work_id] = (title, [dict(w) for w in writers])
                while len(self._work_writer_cache) > _WORK_RECORDING_CACHE_MAX:
                    self._work_writer_cache.popitem(last=False)
        return title, writers

    def seed_work_metadata_from_recording_detail(self, recording: Any) -> None:
        """Reuse work writers/base-work relations already present on a recording.

        The album release lookup asks for ``work-rels+work-level-rels``, so each
        recording object it returns can carry the work's writer relations and
        derivative-work links. Seeding the per-work caches from that object
        avoids two ``get_work`` requests per work in the work-first cover pass.
        """
        if not isinstance(recording, dict):
            return
        rec = _ngs_relations(recording)
        for rel in rec.get("work-relation-list") or []:
            if not isinstance(rel, dict):
                continue
            if str(rel.get("type") or "").strip().casefold() not in {
                "performance",
                "recording of",
            }:
                continue
            work = rel.get("work") or {}
            if not isinstance(work, dict):
                continue
            work = _ngs_relations(work)
            work_id = str(work.get("id") or "").strip()
            if not work_id:
                continue
            work_title = str(work.get("title") or "").strip()
            has_artist_rels = isinstance(work.get("artist-relation-list"), list)
            has_work_rels = isinstance(work.get("work-relation-list"), list)
            has_relations = isinstance(work.get("relations"), list)
            if not (has_artist_rels or has_work_rels or has_relations):
                continue

            writers: list[dict[str, str]] = []
            for wrel in work.get("artist-relation-list") or []:
                if not isinstance(wrel, dict):
                    continue
                if str(wrel.get("type") or "").lower() not in _WRITER_RELATION_TYPES:
                    continue
                artist = wrel.get("artist") or {}
                if not isinstance(artist, dict):
                    continue
                wid = str(artist.get("id") or "").strip()
                if wid and all(w["id"] != wid for w in writers):
                    writers.append(
                        {
                            "id": wid,
                            "name": str(
                                artist.get("name")
                                or wrel.get("target-credit")
                                or ""
                            ).strip(),
                        }
                    )

            bases: list[dict[str, str]] = []
            title_key = canonical_track_title(work_title)
            for wrel in work.get("work-relation-list") or []:
                if not isinstance(wrel, dict):
                    continue
                if str(wrel.get("type") or "").strip().lower() not in {
                    "based on",
                    "version of",
                }:
                    continue
                target = wrel.get("work") or {}
                if not isinstance(target, dict):
                    continue
                target_id = str(target.get("id") or "").strip()
                target_title = str(target.get("title") or "").strip()
                if not target_id:
                    continue
                if (
                    title_key
                    and target_title
                    and canonical_track_title(target_title) != title_key
                ):
                    continue
                if all(existing["id"] != target_id for existing in bases):
                    bases.append({"id": target_id, "title": target_title})

            with self._mem_lock:
                if work_id not in self._work_writer_cache:
                    self._work_writer_cache[work_id] = (
                        work_title,
                        [dict(w) for w in writers],
                    )
                    while len(self._work_writer_cache) > _WORK_RECORDING_CACHE_MAX:
                        self._work_writer_cache.popitem(last=False)
                if work_id not in self._work_base_cache:
                    self._work_base_cache[work_id] = [dict(b) for b in bases]

    def _ranked_writer_candidates(
        self, writers: list[dict[str, str]]
    ) -> list[tuple[str, str]]:
        """Writer-linked performers, MOST LIKELY ORIGINAL FIRST."""
        aliases: list[tuple[str, str]] = []
        band_lists: list[list[tuple[str, str]]] = []
        band_count: dict[str, int] = {}
        band_name: dict[str, str] = {}
        writer_limit = int(getattr(self, "_WORK_WRITER_ARTIST_LOOKUPS", 2))
        for writer in writers[:writer_limit]:
            own: list[tuple[str, str]] = []
            linked_names = self._artist_bands(writer["id"])
            for linked in linked_names:
                if linked.get("kind") == "alias":
                    aliases.append((linked["id"], linked["name"]))
                else:
                    own.append((linked["id"], linked["name"]))
                    band_count[linked["id"]] = band_count.get(linked["id"], 0) + 1
                    band_name[linked["id"]] = linked["name"]

            # A writer's stage alias often owns the band membership: André
            # Benjamin's direct relations do not list OutKast, but his
            # "André 3000" alias is a member of OutKast. Without this second
            # hop the original "Hey Ya!" could not be found and the cover
            # stayed "originally unknown".
            for linked in linked_names:
                if linked.get("kind") != "alias":
                    continue
                for alias_link in self._artist_bands(linked["id"]):
                    if alias_link.get("kind") != "band":
                        continue
                    own.append((alias_link["id"], alias_link["name"]))
                    band_count[alias_link["id"]] = (
                        band_count.get(alias_link["id"], 0) + 1
                    )
                    band_name[alias_link["id"]] = alias_link["name"]
            band_lists.append(own)

        ordered: list[tuple[str, str]] = []
        seen: set[str] = set()

        def _add(aid: str, name: str) -> None:
            if aid and aid not in seen:
                seen.add(aid)
                ordered.append((aid, name))

        for aid, name in aliases:
            _add(aid, name)
        for aid in sorted(
            (b for b, c in band_count.items() if c >= 2),
            key=lambda b: (-band_count[b], band_name[b]),
        ):
            _add(aid, band_name[aid])
        for writer in writers[:writer_limit]:
            _add(writer["id"], writer["name"])
        depth = max((len(lst) for lst in band_lists), default=0)
        for i in range(depth):
            for lst in band_lists:
                if i < len(lst):
                    _add(*lst[i])
        return ordered

    def _original_by_writer(
        self,
        work_ids: set[str],
        *,
        performer: str,
        exclude_mbid: str = "",
        title_hint: str = "",
        max_candidates: int = 8,
    ) -> dict[str, Any] | None:
        """The EARLIEST recording of the work by a writer-linked performer.

        Returns ``{}`` (conclusive negative) if the performer is themselves a
        writer-linked candidate and no other writer-linked candidate recorded
        it earlier.
        """
        drops_before = self._drops_seen()
        for work_id in sorted(work_ids or ()):
            work_title, writers = self._work_writers(work_id)
            if not writers:
                log_unified_safe(
                    f"[COVER_DETECT] original lookup: work {work_id} has no writer credits"
                )
                continue
            ranked = self._ranked_writer_candidates(writers)
            candidates: dict[str, str] = dict(ranked)

            performer_is_writer_candidate = any(
                performer and _same_artist(name, performer)
                for _aid, name in ranked
                if name
            )

            best: dict[str, Any] | None = None
            best_key = "9999-99-99"
            performer_best_key = "9999-99-99"

            def _consider(rec: dict[str, Any]) -> None:
                nonlocal best, best_key, performer_best_key
                if not isinstance(rec, dict):
                    return
                if exclude_mbid and str(rec.get("id") or "") == exclude_mbid:
                    return
                if _has_cover_annotation(str(rec.get("title") or "")):
                    return
                if _all_cover_work_ids(rec) & {work_id}:
                    return
                # ⚠️ ONLY the FIRST credit is the performing artist. Scanning
                # every credit let a GUEST turn into the "original artist":
                # MusicBrainz credits some Metallica live performances of
                # "So What" as "Metallica feat. Animal" / "Metallica & vocals
                # by Animal". "Animal" is Nick Culmer's performing alias and a
                # writer of the work, so it WAS in the writer-candidate set and
                # the verdict came back as "<title> (Animal Cover)" instead of
                # Anti-Nowhere League. ``_detect_via_work_id`` and
                # ``_earliest_across_pages`` already read the first credit only.
                credits = rec.get("artist-credit") or []
                if not credits or not isinstance(credits[0], dict):
                    return
                credit = credits[0]
                artist = credit.get("artist") or {}
                aid = str(artist.get("id") or "")
                if aid not in candidates:
                    return
                name = str(artist.get("name") or credit.get("name") or candidates[aid]).strip()
                if not name:
                    return
                key = _release_date_key(rec)
                if performer and _same_artist(name, performer):
                    if key < performer_best_key:
                        performer_best_key = key
                    return
                if best is None or key < best_key:
                    best_key = key
                    best = {
                        "artist": name,
                        "year": year_from_recording(rec),
                        "confidence": "medium",
                    }
                return

            page = self._work_recordings(work_id)
            for rec in page:
                _consider(rec)

            # If the performer IS one of the writer-linked bands/artists and
            # recorded it first (or is the only writer-linked artist on the
            # work), then the performer originated the song!
            if performer_is_writer_candidate:
                if best is None:
                    return {}
                if not _undated(performer_best_key) and performer_best_key <= best_key:
                    return {}

            titles = [t for t in dict.fromkeys([
                work_title,
                _COVER_SUFFIX_RE.sub("", str(title_hint or "")).strip(),
            ]) if t]
            searches = 0
            if titles:
                targets = {canonical_track_title(t) for t in titles}

                def _search(query: str) -> int:
                    nonlocal searches
                    searches += 1
                    try:
                        found = self._mb_call(
                            lambda: self.mb.search_recordings(query, limit=10),
                            label="search_recordings",
                        ) or []
                    except Exception as exc:
                        logger.debug("Writer-performer search failed", query=query, error=str(exc))
                        return 0
                    hits = 0
                    for rec in found:
                        if canonical_track_title(str(rec.get("title") or "")) in targets:
                            _consider(rec)
                            hits += 1
                    return hits

                total_hits = 0
                if best is None or not page:
                    for aid, _name in ranked[:max_candidates]:
                        for ttl in titles:
                            hits = _search(
                                f'arid:{aid} AND recording:"{escape_lucene_special_chars(ttl)}"'
                            )
                            total_hits += hits
                            if hits:
                                break
                    if total_hits == 0:
                        for _aid, aname in ranked[:max_candidates]:
                            if not aname:
                                continue
                            _search(
                                f'artist:"{escape_lucene_special_chars(aname)}" AND '
                                f'recording:"{escape_lucene_special_chars(titles[0])}"'
                            )
                            if best is not None:
                                break

            if self._drops_seen() != drops_before:
                return None

            if performer_is_writer_candidate:
                if best is None:
                    return {}
                if not _undated(performer_best_key) and performer_best_key <= best_key:
                    return {}

            log_unified_safe(
                "[COVER_DETECT] original lookup: writers="
                + ", ".join(w["name"] for w in writers[:4])
                + " | candidates=" + (", ".join(n for _a, n in ranked[:max_candidates]) or "none")
                + f" | page={len(page)} | searches={searches}"
                + " | result=" + (
                    f"{best['artist']} ({best_key[:10]})" if best else "none"
                )
            )
            if best:
                return best
        return None

    def _work_earliest_date_key(self, work_id: str) -> str:
        """Earliest dated recording of a work, as a sortable date key.

        Used only to reject a reversed/reciprocal ``based on`` relation: an
        original work cannot be derived from a work whose first recording is
        later. Returns ``""`` when the work has no dated recording on its first
        page, in which case the relation is left alone.
        """
        work_id = str(work_id or "").strip()
        if not work_id:
            return ""
        best = "9999-99-99"
        for rec in self._work_recordings(work_id):
            if not isinstance(rec, dict):
                continue
            key = _release_date_key(rec)
            if not _undated(key) and key < best:
                best = key
        return "" if best == "9999-99-99" else best

    def _earliest_writer_recording(
        self,
        work_id: str,
        writers: list[dict[str, str]],
        *,
        performer: str,
        exclude_mbid: str = "",
        max_pages: int = 2,
    ) -> dict[str, Any] | None:
        """Earliest recording of *work_id* performed by one of its writers.

        This is the derivative-work case's strongest signal: the base work's
        writer performing it is the original, even if a later cover carries a
        writer relation and a title search ranks it first. The scan is bounded
        to a couple of work pages; a work whose original is not on those pages
        falls through to ``_earliest_across_pages``.
        """
        writer_names = [
            str(w.get("name") or "").strip()
            for w in (writers or [])
            if str(w.get("name") or "").strip()
        ]
        if not writer_names:
            return None

        best: dict[str, Any] | None = None
        best_key = "9999-99-99"
        pages_read = 0
        for page in range(max_pages):
            try:
                if page == 0:
                    recordings = self._work_recordings(work_id)
                else:
                    recordings = self._mb_call(
                        lambda: self.mb.browse_work_recordings(
                            work_id,
                            inc="artist-credits+work-rels",
                            limit=100,
                            offset=page * 100,
                        ),
                        label="browse_work_recordings",
                    ) or []
            except TypeError:
                break
            except Exception as exc:
                logger.debug(
                    "Writer-recording work page browse failed",
                    work_mbid=work_id,
                    page=page,
                    error=str(exc),
                )
                break
            pages_read += 1
            for rec in recordings:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                if exclude_mbid and str(rec.get("id")) == exclude_mbid:
                    continue
                if _has_cover_annotation(str(rec.get("title") or "")):
                    continue
                if _all_cover_work_ids(rec) & {work_id}:
                    continue
                name = str(
                    artist_from_credit(rec.get("artist-credit", []) or []) or ""
                ).strip()
                if not name or is_track_artist_placeholder(name):
                    continue
                if performer and _same_artist(name, performer):
                    continue
                if not any(_same_artist(name, writer) for writer in writer_names):
                    continue
                key = _release_date_key(rec)
                if _undated(key):
                    continue
                if best is None or key < best_key:
                    best_key = key
                    best = {
                        "artist": name,
                        "year": year_from_recording(rec),
                        "confidence": "medium",
                    }
            if len(recordings) < 100:
                break

        logger.debug(
            "Writer-recording original lookup",
            work_mbid=work_id,
            writers=writer_names,
            pages=pages_read,
            result=(best or {}).get("artist"),
        )
        return best

    def _earliest_across_pages(
        self,
        work_ids: set[str],
        *,
        performer: str,
        exclude_mbid: str = "",
        max_pages: int = 4,
    ) -> dict[str, Any] | None:
        """Earliest non-performer recording of the work across several pages."""
        cache_key = (
            tuple(sorted(str(w) for w in (work_ids or ()))),
            str(performer or "").strip().casefold(),
            str(exclude_mbid or "").strip(),
            int(max_pages),
        )
        if cache_key in self._earliest_across_pages_cache:
            cached = self._earliest_across_pages_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        for work_id in sorted(work_ids or ()):
            best: dict[str, Any] | None = None
            best_key = "9999-99-99"
            per_artist: dict[str, int] = {}
            seen = performer_n = covers = undated = 0
            pages_read = 0
            for page in range(max_pages):
                try:
                    if page == 0:
                        recordings = self._work_recordings(work_id)
                    else:
                        recordings = self._mb_call(
                            lambda: self.mb.browse_work_recordings(
                                work_id,
                                inc="artist-credits+work-rels",
                                limit=100,
                                offset=page * 100,
                            ),
                            label="browse_work_recordings",
                        ) or []
                except TypeError:
                    break  # HTTP client predates ``offset``
                except Exception as exc:
                    logger.debug("Work page browse failed", work_mbid=work_id, page=page, error=str(exc))
                    break
                pages_read += 1
                for rec in recordings:
                    if not isinstance(rec, dict) or not rec.get("id"):
                        continue
                    seen += 1
                    if exclude_mbid and str(rec.get("id")) == exclude_mbid:
                        continue
                    if _has_cover_annotation(str(rec.get("title") or "")):
                        covers += 1
                        continue
                    if _all_cover_work_ids(rec) & {work_id}:
                        covers += 1
                        continue
                    name = str(artist_from_credit(rec.get("artist-credit", []) or []) or "").strip()
                    if not name or is_track_artist_placeholder(name):
                        continue
                    if performer and _same_artist(name, performer):
                        performer_n += 1
                        continue
                    per_artist[name] = per_artist.get(name, 0) + 1
                    key = _release_date_key(rec)
                    if _undated(key):
                        undated += 1
                        continue
                    if best is None or key < best_key:
                        best_key = key
                        best = {
                            "artist": name,
                            "year": year_from_recording(rec),
                            "confidence": "medium",
                        }
                if len(recordings) < 100:
                    break

            how = "earliest"
            if best is None and per_artist:
                top_name, top_n = sorted(per_artist.items(), key=lambda kv: (-kv[1], kv[0]))[0]
                if top_n >= 2:
                    best = {"artist": top_name, "year": None, "confidence": "low"}
                    how = f"most recordings ({top_n})"

            log_unified_safe(
                f"[COVER_DETECT] earliest-recording lookup: work {work_id} | "
                f"pages={pages_read} seen={seen} performer={performer_n} "
                f"covers={covers} undated={undated} | result="
                + (f"{best['artist']} via {how}" if best else "none")
            )
            if best:
                if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
                    self._earliest_across_pages_cache[cache_key] = copy.deepcopy(best)
                return best
        if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
            self._earliest_across_pages_cache[cache_key] = None
        return None

    def _earliest_performed_recording(
        self,
        work_mbid: str,
        performer: str,
        writer_names: list[str],
        *,
        max_pages: int = 1,
    ) -> dict[str, Any] | None:
        """The earliest recording of a work by a PERFORMER, not a writer.

        Used by the last-resort writer path: a work's composer is not its
        original artist. Recordings credited to a writer are kept out of this
        selection — ``_writer_from_cover_work`` still uses them only when the
        work has no performed recording at all.

        ``max_pages`` lets the huge-work path look past the first 100
        recordings. "My Heart Will Go On" has a writer's score recording on the
        first page and Céline Dion may not be the earliest *writer-linked*
        recording, so the writer-only fallback must not win.
        """
        cache_key = (
            str(work_mbid or ""),
            str(performer or "").strip().casefold(),
            tuple(sorted(str(n) for n in (writer_names or ()))),
            int(max_pages),
        )
        if cache_key in self._earliest_performed_cache:
            cached = self._earliest_performed_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        best: dict[str, Any] | None = None
        best_key = "9999-99-99"
        #: Prefer a SINGLE release, then the artist's own release, then the
        #: earliest date — over an earlier karaoke/tribute compilation cover.
        best_rank: tuple[int, int, str] = (1, 1, "9999-99-99")
        for page in range(max(1, max_pages)):
            try:
                if page == 0:
                    recordings = self._work_recordings(work_mbid)
                else:
                    recordings = self._mb_call(
                        lambda: self.mb.browse_work_recordings(
                            work_mbid,
                            inc="artist-credits+work-rels",
                            limit=100,
                            offset=page * 100,
                        ),
                        label="browse_work_recordings",
                    ) or []
            except TypeError:
                break
            except Exception as exc:
                logger.debug(
                    "Performed-recording work page browse failed",
                    work_mbid=work_mbid,
                    page=page,
                    error=str(exc),
                )
                break
            for rec in recordings:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                if _has_cover_annotation(str(rec.get("title") or "")):
                    continue
                if _all_cover_work_ids(rec) & {work_mbid}:
                    continue
                rec_artist = str(
                    artist_from_credit(rec.get("artist-credit", []) or []) or ""
                ).strip()
                if not rec_artist or (performer and _same_artist(rec_artist, performer)):
                    continue
                if any(_same_artist(rec_artist, name) for name in writer_names if name):
                    continue
                key = _release_date_key(rec)
                if _undated(key):
                    continue
                _single_release = _recording_has_single_release(rec, rec_artist)
                _own_release = _recording_has_own_release(rec, rec_artist)
                _rank = (
                    0 if _single_release else 1,
                    0 if _own_release else 1,
                    key,
                )
                if _rank < best_rank:
                    best_rank = _rank
                    best_key = key
                    best = {
                        "artist": rec_artist,
                        "year": year_from_recording(rec),
                        "own_release": _own_release,
                        "single_release": _single_release,
                    }
            if len(recordings) < 100:
                break
        if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
            self._earliest_performed_cache[cache_key] = copy.deepcopy(best)
        return best

    def _writer_from_cover_work(
        self,
        work_ids: set[str],
        *,
        performer: str,
    ) -> dict[str, Any] | None:
        """Last resort for a STATED cover whose original recording is unknown.

        ⚠️ A WORK's writer is NOT its PERFORMING ARTIST. "So What?" credits
        Nick Culmer, whose performing alias is "Animal" — reporting the writer
        produced a "(Animal Cover)" verdict instead of the band that released
        it. Commercial covers on Various Artists compilations showed the same
        regression: "Torn (Scott Cutler Cover)" instead of Ednaswap because
        Scott Cutler is a writer, not the original performer.

        Only a performing identity linked to a writer (their band, then an
        alias) is ever returned. A bare composer/lyricist name is never
        attributed as the original artist — if no performing identity is known
        (or the MusicBrainz lookups were dropped mid-request) the verdict is
        inconclusive (``None``) so a later pass can resolve it.
        """
        cache_key = (
            tuple(sorted(str(w) for w in (work_ids or ()))),
            str(performer or "").strip().casefold(),
        )
        if cache_key in self._writer_fallback_cache:
            cached = self._writer_fallback_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        for work_id in sorted(work_ids or ()):
            raw_work = self._mb_call(
                lambda: self.mb.get_work(work_id, inc="artist-rels") or {},
                label="get_work(cover-work)",
            )
            if raw_work is None:
                continue
            work = _ngs_relations(raw_work)

            writers: list[dict[str, str]] = []
            for rel in work.get("artist-relation-list", []) or []:
                if str(rel.get("type", "")).lower() not in _WRITER_RELATION_TYPES:
                    continue
                artist = rel.get("artist") or {}
                name = str(artist.get("name") or rel.get("target-credit") or "").strip()
                wid = str(artist.get("id") or "").strip()
                if name and all(w["id"] != wid for w in writers):
                    writers.append({"id": wid, "name": name})

            written = [w["name"] for w in writers if w.get("name")]
            # ⭐ The work's own PERFORMANCES before its writers. A composer is
            # not an artist: "My Heart Will Go On" is written by James Horner
            # (and Will Jennings), but the original ARTIST is Céline Dion.
            performed = self._earliest_performed_recording(
                work_id, performer, written,
            )
            if performed:
                if self._drops_seen() != drops_before:
                    return None
                result = {**performed, "confidence": "medium"}
                self._writer_fallback_cache[cache_key] = copy.deepcopy(result)
                return result

            aliases: list[str] = []
            for writer in writers:
                for linked in self._artist_bands(writer["id"]):
                    kind = linked.get("kind")
                    if kind not in {"band", "alias"}:
                        continue
                    linked_name = str(linked.get("name") or "").strip()
                    if not linked_name or (
                        performer and _same_artist(linked_name, performer)
                    ):
                        continue
                    if kind == "band":
                        if self._drops_seen() != drops_before:
                            return None
                        result = {
                            "artist": linked_name,
                            "year": None,
                            "confidence": "medium",
                        }
                        self._writer_fallback_cache[cache_key] = copy.deepcopy(result)
                        return result
                    aliases.append(linked_name)
            if aliases:
                if self._drops_seen() != drops_before:
                    return None
                result = {
                    "artist": aliases[0],
                    "year": None,
                    "confidence": "medium",
                }
                self._writer_fallback_cache[cache_key] = copy.deepcopy(result)
                return result
        if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
            self._writer_fallback_cache[cache_key] = None
        return None

    def _detect_via_recording_relation(
        self,
        recording_mbid: str,
        title: str,
        performer: str,
        release_mbid: str = "",
        track_year: int | None = None,
        seed_recording: dict[str, Any] | None = None,
        _depth: int = 0,
    ) -> dict[str, Any] | None:
        """Cover verdict for one recording, from its MusicBrainz relations.

        ⚠️ ``performer`` is the TRACK's artist, NOT the album's. Every decision
        below is phrased relative to it ("is the candidate the performer?",
        "did the performer write the work?"), so handing it a compilation's
        album artist ("Various Artists") makes all of them vacuously false —
        which is exactly the reported "cover detection is not based on the track
        artist". Callers must resolve it through :func:`comparison_artist`.
        """
        try:
            # ⭐ USE THE ALBUM RELEASE'S OWN RECORDING OBJECT WHEN IT HAS
            # RELATIONS. It is the same detail this step would fetch, already
            # returned by the release lookup. The id and the relations list are
            # both checked: a seed for a different recording (an id the track
            # stage corrected) or one that simply carries no relations must
            # fall through to a real fetch, never answer "no cover" for free.
            seed = None
            if (
                isinstance(seed_recording, dict)
                and str(seed_recording.get("id") or "").strip() == recording_mbid
                and seed_recording.get("relations")
            ):
                seed = _ngs_relations(seed_recording)
            if not seed:
                seed = self._get_recording(
                    recording_mbid,
                    "work-rels+recording-rels+artist-credits+releases",
                )
            if not seed:
                return None

            # Modelled cover relations are the most reliable signal. Follow the
            # chain so a cover of a cover resolves to the true original.
            chain_result = self._resolve_cover_chain(
                recording_mbid, performer, seed_recording=seed
            )

            cover_work_ids = _all_cover_work_ids(seed)
            if chain_result and not cover_work_ids:
                return chain_result

            if release_mbid and _depth == 0:
                result = self._check_release_for_cover(
                    release_mbid,
                    title,
                    recording_mbid,
                    performer,
                    track_year=track_year,
                    _depth=_depth + 1,
                )
                if result:
                    return result

            if not cover_work_ids:
                # ⭐ Work-based detection. MusicBrainz may not mark the cover
                # performance explicitly, but the recording's WORK relationship
                # still names the composition; the work's recordings are then
                # the complete candidate set. A same-titled song by a different
                # artist is NOT a cover just because the title matches (the
                # reported "Swerve" -> Dub Sex false positive).
                work_ids = extract_work_ids(seed)
                if work_ids:
                    for work_id in sorted(work_ids):
                        verdict = self._detect_via_work_id(
                            work_mbid=work_id,
                            performer=performer,
                            exclude_mbid=recording_mbid,
                            track_year=track_year,
                            allow_writer_check=True,
                        )
                        if verdict is not None:
                            return verdict
                    return None
                # No work relationship at all: MusicBrainz is missing the
                # composition link, not proving the recording is an original.
                # Leave the verdict inconclusive so the writer/title steps can
                # still find evidence. The title-only path is guarded by writer
                # verification and explicit annotations, so returning None here
                # does not resurrect the same-title false positive.
                logger.debug(
                    "Recording has no work relationship — leaving cover verdict "
                    "inconclusive",
                    mbid=recording_mbid,
                    track=title,
                )
                return None

            # ⭐ Route the COVER WORK through the RANKED work path first.
            #
            # The cover-work heuristics below (earliest performed / earliest
            # across pages) never consult the Single-release/popularity
            # ranking, so a VA compilation's cover resolved to an intermediate
            # cover ("WorldStar Music", confidence high) instead of the original
            # song's own Single (Céline Dion). `_detect_via_work_id` now prefers
            # that Single, so try it before the older cover-work heuristics.
            for _cover_work_id in sorted(cover_work_ids):
                _ranked = self._detect_via_work_id(
                    work_mbid=_cover_work_id,
                    performer=performer,
                    exclude_mbid=recording_mbid,
                    track_year=track_year,
                    allow_writer_check=True,
                )
                if _ranked is not None:
                    return _ranked

            from_work = self._original_from_cover_work(
                cover_work_ids,
                performer=performer,
                exclude_mbid=recording_mbid,
                track_year=track_year,
            )
            if from_work:
                return from_work
            by_writer = self._original_by_writer(
                cover_work_ids,
                performer=performer,
                exclude_mbid=recording_mbid,
                title_hint=title,
            )
            if by_writer and by_writer != {}:
                return by_writer
            search_title = (
                seed.get("title") or _COVER_SUFFIX_RE.sub("", title).strip() or title
            )
            candidate = self._earliest_work_recording(
                work_ids=cover_work_ids,
                search_title=search_title,
                exclude_mbid=recording_mbid,
                album_artist=performer,
                confidence="medium",
                track_year=track_year,
            )
            if candidate:
                return candidate
            if chain_result:
                return chain_result
            deep = self._earliest_across_pages(
                cover_work_ids,
                performer=performer,
                exclude_mbid=recording_mbid,
            )
            if deep:
                return deep
            fallback = self._writer_from_cover_work(cover_work_ids, performer=performer)

            if fallback:
                fallback = {**fallback, "confidence": "low"}
            return fallback
        except Exception as exc:
            logger.debug(
                "Recording-relation detection failed",
                mbid=recording_mbid,
                error=str(exc),
            )
            return None

    def _earliest_work_recording(
        self,
        work_ids: set[str],
        search_title: str,
        exclude_mbid: str,
        album_artist: str | None,
        confidence: str,
        track_year: int | None = None,
    ) -> dict[str, Any] | None:
        """Find the earliest non-cover recording of the given work(s)."""
        cache_key = (
            tuple(sorted(str(w) for w in (work_ids or ()))),
            str(search_title or "").strip().casefold(),
            str(exclude_mbid or "").strip(),
            str(album_artist or "").strip().casefold(),
            str(confidence or ""),
            track_year,
        )
        if cache_key in self._earliest_work_recording_cache:
            cached = self._earliest_work_recording_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        recordings = self._search_recordings_by_title(search_title, limit=15)
        if not recordings:
            if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
                self._earliest_work_recording_cache[cache_key] = None
            return None

        earliest: dict[str, Any] | None = None
        earliest_key = "9999-99-99"
        performer_earliest_key = (
            f"{int(track_year):04d}-99-99"
            if isinstance(track_year, int) and 1900 <= track_year <= 2100
            else "9999-99-99"
        )
        inspected = 0

        for rec in recordings:
            if inspected >= _MAX_CANDIDATE_INSPECTIONS:
                break
            rid = rec.get("id")
            if not rid or rid == exclude_mbid:
                continue
            inspected += 1

            details = self._get_recording(rid, "artist-credits+releases+work-rels")
            if not details:
                continue

            if not (_all_work_ids(details) & work_ids):
                continue

            rec_artist = artist_from_credit(
                details.get("artist-credit", []) or rec.get("artist-credit", [])
            )
            if not rec_artist:
                continue

            key = _release_date_key(details)
            if album_artist and _same_artist(rec_artist, album_artist):
                if key < performer_earliest_key:
                    performer_earliest_key = key
                logger.debug("Skipping candidate: Artist matches current", mbid=rid)
                continue

            # Exclude candidates that are themselves covers of this work or any work.
            if _all_cover_work_ids(details):
                logger.debug("Skipping candidate: Already marked as cover of a work", mbid=rid)
                continue
            if _has_cover_annotation(str(details.get("title") or rec.get("title") or "")):
                logger.debug("Skipping candidate: Already annotated as cover", mbid=rid)
                continue

            if _undated(key) or key >= earliest_key:
                logger.debug("Skipping candidate: Missing date or not earlier", mbid=rid, date=key, earliest=earliest_key)
                continue
            earliest_key = key
            earliest = {
                "artist": rec_artist,
                "year": year_from_recording(details),
                "confidence": confidence,
            }

        if earliest and not _undated(performer_earliest_key):
            if performer_earliest_key <= earliest_key or performer_earliest_key[:4] <= earliest_key[:4]:
                earliest = None
        if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
            self._earliest_work_recording_cache[cache_key] = copy.deepcopy(earliest)
        return earliest

    def _check_release_for_cover(
        self,
        release_mbid: str,
        track_title: str,
        recording_mbid: str | None,
        performer: str | None,
        track_year: int | None = None,
        _depth: int = 0,
    ) -> dict[str, Any] | None:
        release = _cached_release(release_mbid)
        if release is None:
            try:
                release = self._mb_call(
                    lambda: self.mb.get_release(
                        release_mbid, inc="recordings+artist-credits"
                    ),
                    label="get_release",
                ) or {}
            except Exception:
                return None
            if release:
                _cache_release(release_mbid, release)

        canonical_target = canonical_track_title(track_title)
        for medium in release.get("media", []) or []:
            for mb_track in medium.get("tracks", []) or []:
                rec = mb_track.get("recording") or {}
                candidate = rec.get("title") or mb_track.get("title") or ""
                if canonical_track_title(candidate) != canonical_target:
                    continue
                release_rec_id = str(rec.get("id") or "").strip()
                if not release_rec_id or release_rec_id == (recording_mbid or "").strip():
                    continue
                return self._detect_via_recording_relation(
                    recording_mbid=release_rec_id,
                    title=track_title,
                    performer=performer or "",
                    track_year=track_year,
                    _depth=_depth,
                )
        return None

    # -- heuristics -------------------------------------------------------

    def _detect_cover_hint_from_text(self, track_title: str) -> str | None:
        """Extract an original-artist hint from the track title only."""
        text = str(track_title or "").strip()
        if not text:
            return None
        patterns = [
            r"\(([^)]+?)\s+cover\)",
            r"originally\s+by\s+([\w\s'&\-.]+)",
            r"cover\s+of\s+([\w\s'&\-.]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                artist_name = match.group(1).strip(" -.,")
                if artist_name:
                    if _COVER_ACT_HINT_RE.search(artist_name):
                        logger.debug(
                            "Ignoring cover-act title hint — it names the "
                            "performer, not the original",
                            track_title=track_title,
                            extracted_artist=artist_name,
                        )
                        return None
                    logger.debug("Cover hint extracted from title", track_title=track_title, extracted_artist=artist_name)
                    return artist_name
        return None

    def _find_original_recording(
        self,
        title: str,
        writer: str,
        album_artist: str | None = None,
        track_year: int | None = None,
        exclude_artists: list[str] | None = None,
        work_mbid: str = "",
    ) -> dict[str, Any] | None:
        """Find the earliest recording of a title credited to the given writer.

        Writer-verified and unverified candidates are tracked separately,
        recordings marked as covers on MusicBrainz are skipped, and the
        performer's own earliest recording year is tracked so later covers of
        the performer's own song (e.g. The Offspring covering AFI's
        "Totalimmortal") never beat the performer's original.
        """
        cache_key = (
            canonical_track_title(str(title or "")) or str(title or ""),
            str(writer or "").strip().casefold(),
            str(album_artist or "").strip().casefold(),
            track_year,
            tuple(sorted(str(a or "").strip().casefold() for a in (exclude_artists or ()))),
            str(work_mbid or "").strip(),
        )
        if cache_key in self._find_original_cache:
            cached = self._find_original_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None
        drops_before = self._drops_seen()
        try:
            search_title = canonical_track_title(title) or title
            recordings = self._search_recordings_by_title(search_title, limit=10)
            if not recordings:
                if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
                    self._find_original_cache[cache_key] = None
                return None

            verified: dict[str, Any] | None = None
            verified_year = 9999
            unverified: dict[str, Any] | None = None
            unverified_year = 9999
            #: Earliest candidate on the ARTIST'S OWN release (a single/studio
            #: album), excluding the work's writers. This is the "first
            #: commercial release" the user asked for: karaoke/tribute/huge-work
            #: covers only ever appear on Various Artists compilations.
            best_own: dict[str, Any] | None = None
            best_own_year = 9999
            #: The candidate released on the MOST releases. The canonical/hit
            #: recording of a huge work appears on hundreds of releases
            #: (compilations, soundtracks, singles); karaoke/tribute covers
            #: ("Deja Vu", "WorldStar Music", "Jeff Leyton") on a handful. Dates
            #: and "owns a release" alone kept picking those covers.
            best_canonical: dict[str, Any] | None = None
            best_canonical_count = 0
            #: The most-listened ARTIST among the candidates. For a hit single
            #: the original is the popular performer (Céline Dion), not the
            #: obscure/soundtrack performers that MusicBrainz happens to date
            #: earlier (Davy Spillane, Jeff Leyton, WorldStar Music, Deja Vu).
            #: Popularity is the only signal that separates a canonical hit from
            #: a deep-cut cover on a 320-recording work.
            best_popular: dict[str, Any] | None = None
            best_popular_count = -1
            #: Earliest candidate with a SINGLE release (the original song's
            #: single). This is the strongest signal — see the helper.
            best_single: dict[str, Any] | None = None
            best_single_year = 9999
            _popularity_cache: dict[str, int] = {}
            _excluded_artists = [str(a or "").strip() for a in (exclude_artists or []) if str(a or "").strip()]
            performer_earliest_year = (
                int(track_year)
                if isinstance(track_year, int) and 1900 <= track_year <= 2100
                else 9999
            )
            inspected = 0

            for rec in recordings:
                if inspected >= 8:
                    break
                rid = rec.get("id")
                if not rid:
                    continue
                inspected += 1

                details = self._get_recording_light(
                    rid, "artist-credits+releases+work-rels+artist-rels"
                )
                if not details:
                    continue

                rec_artist = artist_from_credit(
                    details.get("artist-credit", []) or rec.get("artist-credit", [])
                )
                if not rec_artist:
                    continue
                # A known cover act can never be the ORIGINAL artist of a
                # title it covers, even when MusicBrainz carries an earlier or
                # wrong release date for its recording.
                if _COVER_ACT_HINT_RE.search(rec_artist):
                    continue

                year = year_from_recording(details)

                # Track the performer's own earliest recording year instead of
                # discarding it blindly.
                if album_artist and _same_artist(rec_artist, album_artist):
                    if year is not None and year < performer_earliest_year:
                        performer_earliest_year = year
                    continue

                # Skip candidates that MusicBrainz explicitly marks as covers
                # or that carry a "(X Cover)" title suffix.
                if _all_cover_work_ids(details):
                    logger.debug("Skipping candidate: Marked as cover work relation", mbid=rid)
                    continue
                if _has_cover_annotation(str(details.get("title") or rec.get("title") or "")):
                    continue

                if year is None:
                    logger.debug("Skipping candidate: Missing year", mbid=rid)
                    continue

                writer_names = self._writers_from_recording(details)
                writer_match = any(names_match(writer, c) for c in writer_names)
                # The title search is not work-scoped ("Torn", "Hello", "Hurt"
                # match many different songs). The popularity/single heuristics
                # are only sound for recordings of THIS work — never let an
                # unrelated same-titled song win.
                _same_work = (not work_mbid) or (work_mbid in _all_work_ids(details))
                # ⚠️ The comment above was only enforced INSIDE the buckets
                # below, so when no same-work candidate had a single/popular/
                # own/canonical release the fallback still returned a
                # ``verified``/``unverified`` hit from a DIFFERENT song with the
                # same title. Reported on "Imagine": the title search answered
                # "Moondog" — a different "Imagine" — for John Lennon's work.
                # When the work is known, a candidate that is not a performance
                # of it is never the original.
                if work_mbid and not _same_work:
                    logger.debug("Skipping candidate: different work", mbid=rid)
                    continue

                if _excluded_artists and _same_work:
                    _is_writer = any(
                        _same_artist(rec_artist, name) for name in _excluded_artists
                    )
                    _own_release = _recording_has_own_release(details, rec_artist)
                    if not _is_writer and year < best_own_year and _own_release:
                        best_own_year = year
                        best_own = {
                            "artist": rec_artist,
                            "year": year,
                            "confidence": "medium",
                            "own_release": True,
                        }
                    # The canonical recording is the one on the most releases.
                    _release_count = len(details.get("releases") or [])
                    if not _is_writer and _release_count > best_canonical_count:
                        best_canonical_count = _release_count
                        best_canonical = {
                            "artist": rec_artist,
                            "year": year,
                            "confidence": "medium",
                            "own_release": _own_release,
                            "canonical": True,
                        }
                    # A SINGLE release is the original's own single ("My Heart
                    # Will Go On", 1997). Davy Spillane/Jeff Leyton/Deja Vu have
                    # albums/compilations only.
                    if (
                        not _is_writer
                        and year < best_single_year
                        and _recording_has_single_release(details, rec_artist)
                    ):
                        best_single_year = year
                        best_single = {
                            "artist": rec_artist,
                            "year": year,
                            "confidence": "medium",
                            "own_release": _own_release,
                            "single_release": True,
                        }
                    # The most-LISTENED artist is the hit's original performer.
                    if not _is_writer:
                        _pop_key = rec_artist.casefold()
                        if _pop_key not in _popularity_cache:
                            try:
                                from services.popularity.popularity_sources import (
                                    get_lastfm_artist_max_listeners,
                                )

                                _popularity_cache[_pop_key] = int(
                                    get_lastfm_artist_max_listeners(rec_artist) or 0
                                )
                            except Exception:
                                _popularity_cache[_pop_key] = 0
                        _popularity = _popularity_cache[_pop_key]
                        if _popularity > best_popular_count:
                            best_popular_count = _popularity
                            best_popular = {
                                "artist": rec_artist,
                                "year": year,
                                "confidence": "medium",
                                "own_release": _own_release,
                            }

                if writer_match:
                    if year < verified_year:
                        verified_year = year
                        verified = {
                            "artist": rec_artist,
                            "year": year,
                            "confidence": "medium",
                        }
                elif year < unverified_year:
                    unverified_year = year
                    unverified = {
                        "artist": rec_artist,
                        "year": year,
                        "confidence": "low",
                    }

            # A writer-verified match normally beats an unverified one, but a
            # WRITER'S OWN SCORE RECORDING must not beat an EARLIER performed
            # original. "My Heart Will Go On" is the reported case: Céline
            # Dion's 1997 recording often has no writer relation on the
            # recording, while James Horner's 2004 score recording does, so
            # "verified wins" returned the composer as the original artist.
            if _excluded_artists and best_single is not None:
                # The original song's own SINGLE release — the signal that a
                # deep-cut cover cannot fake.
                best = best_single
            elif _excluded_artists and best_popular is not None and best_popular_count > 0:
                # The most-listened candidate is the original performer of a
                # hit. This is what finally separates Céline Dion (millions of
                # listeners) from Davy Spillane / Jeff Leyton / Deja Vu, whose
                # MusicBrainz dates and release lists looked just as good.
                best = best_popular
            elif _excluded_artists and best_canonical is not None and best_canonical_count >= 2:
                # The recording MusicBrainz lists on the most releases is the
                # canonical/hit one — Céline Dion, not an obscure cover with one
                # album even when that cover is dated earlier.
                best = best_canonical
            elif _excluded_artists and best_own is not None:
                # Prefer the artist-owned release over any compilation cover,
                # even an earlier one ("WorldStar Music"/"Deja Vu").
                best = best_own
            elif verified and unverified:
                best = unverified if unverified_year < verified_year else verified
            else:
                best = verified or unverified
            if _excluded_artists:
                log_unified_safe(
                    "[COVER_DETECT] original lookup: title search results="
                    f"{len(recordings)} inspected={inspected} "
                    f"single={(best_single or {}).get('artist') or '-'} "
                    f"popular={(best_popular or {}).get('artist') or '-'} "
                    f"own={(best_own or {}).get('artist') or '-'} "
                    f"canonical={(best_canonical or {}).get('artist') or '-'} "
                    f"| result={(best or {}).get('artist') or '-'}"
                )
            if best and best.get("year") and performer_earliest_year <= best["year"]:
                if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
                    self._find_original_cache[cache_key] = None
                return None
            if self._drops_seen() == drops_before and _mb_circuit_remaining() <= 0:
                self._find_original_cache[cache_key] = copy.deepcopy(best)
            return best
        except Exception as exc:
            logger.debug(
                "Original recording lookup failed",
                track=title,
                writer=writer,
                error=str(exc),
            )
            return None

    @staticmethod
    def _writers_from_recording(details: dict[str, Any]) -> list[str]:
        writer_names: list[str] = []
        for rel in details.get("artist-relation-list", []) or []:
            if str(rel.get("type", "")).lower() in _WRITER_RELATION_TYPES:
                name = (rel.get("artist") or {}).get("name")
                if name:
                    writer_names.append(name)
        for rel in details.get("work-relation-list", []) or []:
            work = rel.get("work") or {}
            for work_rel in work.get("artist-relation-list", []) or []:
                if str(work_rel.get("type", "")).lower() in _WRITER_RELATION_TYPES:
                    name = (work_rel.get("artist") or {}).get("name")
                    if name:
                        writer_names.append(name)
        return normalize_writer_credits(writer_names)

    def _find_original_via_work_lookup(
        self,
        recording_mbid: str,
        title: str,
        album_artist: str | None = None,
        track_year: int | None = None,
    ) -> dict[str, Any] | None:
        try:
            seed = self._get_recording(recording_mbid, "work-rels+artist-credits")
            if not seed:
                return None

            work_ids: set[str] = set()
            for rel in seed.get("work-relation-list", []) or []:
                if not isinstance(rel, dict):
                    continue
                if str(rel.get("type", "")).strip().lower() != "performance":
                    continue
                wid = (rel.get("work") or {}).get("id")
                if wid:
                    work_ids.add(wid)

            if not work_ids:
                return None

            return self._earliest_work_recording(
                work_ids=work_ids,
                search_title=canonical_track_title(title) or title,
                exclude_mbid=recording_mbid,
                album_artist=album_artist,
                confidence="medium",
                track_year=track_year,
            )
        except Exception as exc:
            logger.debug("Work-based fallback failed", mbid=recording_mbid, error=str(exc))
            return None

    # -- writers ----------------------------------------------------------

    def _load_cover_checked_map(self, track_ids: list[Any]) -> dict[str, dict[str, Any]]:
        """Return the CURRENT stored cover state for *track_ids*.

        ⭐ The rows this pass is handed were read at the START of the scan; the
        track stage runs before this pass and may have just written a new
        ``is_cover`` / ``original_cover_artist`` verdict for the album. Judging
        the stale snapshot meant a flag set earlier in the SAME scan was
        invisible here: the deep pass could not confirm it, yet
        ``_clear_unconfirmed_verdicts`` saw "nothing stored" and left it set.

        Keyed by string id, each value carries ``cover_last_checked``, so this
        one query serves both the freshness window and the verdict overlay.
        Returns ``{}`` on any failure — the caller then falls back to the rows
        it was given.
        """
        ids = [str(t) for t in track_ids if t]
        if not ids:
            return {}
        try:
            from sqlalchemy import text as _text
            from db.engine import db_session as _db_session

            placeholders = ", ".join(f":tid{i}" for i in range(len(ids)))
            with _db_session() as session:
                rows = session.execute(
                    _text(
                        f"SELECT CAST(id AS TEXT), cover_last_checked, is_cover, "
                        f"original_cover_artist, cover_manual_override FROM tracks "
                        f"WHERE CAST(id AS TEXT) IN ({placeholders})"
                    ),
                    {f"tid{i}": t for i, t in enumerate(ids)},
                ).fetchall() or []
            return {
                str(r[0]): {
                    "cover_last_checked": r[1],
                    "is_cover": r[2],
                    "original_cover_artist": r[3],
                    "cover_manual_override": r[4],
                }
                for r in rows
            }
        except Exception as exc:
            logger.debug("cover_last_checked load failed", error=str(exc))
            return {}

    def _collect_track_writers(
        self,
        tracks: list[dict[str, Any]],
        album_artist: str,
        seen_track_ids: set[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        seen_track_ids = seen_track_ids or set()
        result: dict[str, dict[str, Any]] = {}
        for track in tracks:
            tid = track.get("id")
            if not tid or tid in seen_track_ids:
                continue
            writers = self._get_track_writers(track)
            if writers:
                result[tid] = {
                    "title": track.get("title", "Unknown"),
                    "writers": writers,
                    "mbid": track.get("mbid"),
                    "track_artist": track.get("artist")
                    or track.get("album_artist")
                    or album_artist,
                }
        return result

    def _get_track_writers(self, track: dict[str, Any]) -> list[str]:
        writers: list[str] = []

        # Accept both the writer and composer columns; the artist-scan path
        # previously supplied composer data under the writer key.
        for key in ("writer", "composer"):
            raw = track.get(key)
            if not raw:
                continue
            if isinstance(raw, list):
                writers.extend(str(w) for w in raw if w)
            elif isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        writers.extend(str(w) for w in parsed if w)
                    elif parsed:
                        writers.append(str(parsed))
                except (json.JSONDecodeError, TypeError, ValueError):
                    writers.extend(
                        part.strip() for part in re.split(r"[;,/]", raw) if part.strip()
                    )

        if not writers:
            writers = get_track_writers_from_db(None, track.get("id", "")) or []

        if not writers:
            mbid = track.get("mbid") or self._resolve_recording_mbid(
                track,
                album_artist=track.get("album_artist") or track.get("artist"),
                album_title=track.get("album"),
            )
            if mbid:
                track["mbid"] = mbid
                writers = self._fetch_writers_from_musicbrainz(mbid)

        return normalize_writer_credits(writers)

    def _fetch_writers_from_musicbrainz(self, mbid: str) -> list[str]:
        try:
            recording = self._get_recording(mbid, "artist-rels+work-rels")
            if not recording:
                return []

            writers: list[str] = []
            for rel in recording.get("artist-relation-list", []) or []:
                if str(rel.get("type", "")).lower() in _WRITER_RELATION_TYPES:
                    name = (rel.get("artist") or {}).get("name")
                    if name and name not in writers:
                        writers.append(name)

            for rel in recording.get("work-relation-list", []) or []:
                work = rel.get("work") or {}
                wid = work.get("id")
                work_rels = work.get("artist-relation-list", [])
                if wid and not work_rels:
                    try:
                        work_details = _ngs_relations(
                            self._mb_call(
                                lambda: self.mb.get_work(wid, inc="artist-rels") or {},
                                label="get_work",
                            ) or {}
                        )
                        work_rels = work_details.get("artist-relation-list", [])
                    except Exception as exc:
                        logger.debug("Work lookup failed", work_id=wid, error=str(exc))
                        work_rels = []
                for work_rel in work_rels or []:
                    if str(work_rel.get("type", "")).lower() in _WRITER_RELATION_TYPES:
                        name = (work_rel.get("artist") or {}).get("name")
                        if name and name not in writers:
                            writers.append(name)
            return writers
        except Exception as exc:
            logger.debug("Failed to fetch writers from MB", mbid=mbid, error=str(exc))
            return []

    # -- mbid resolution --------------------------------------------------

    def _resolve_album_release_mbid(
        self, album: str, artist: str, tracks: list[dict[str, Any]]
    ) -> str:
        """The release this album belongs to, resolved ONCE per pass.

        Rows the metadata pass could not resolve carry no release MBID, so
        ``_resolve_recording_mbid`` has no tracklist to match against and falls
        back to a bare title search — and a NON-Various-Artists album was then
        skipped entirely by step 3's identity gate. Resolving the release from
        the album artist + title gives every row a tracklist, which is more
        reliable than a bare title search and is the only route for those
        albums.
        """
        for track in tracks or []:
            if not isinstance(track, dict):
                continue
            rid = str(
                track.get("musicbrainz_album_mbid")
                or track.get("musicbrainz_albumid")
                or ""
            ).strip()
            if rid:
                return rid

        album = str(album or "").strip()
        artist = str(artist or "").strip()
        if not album or not artist or is_track_artist_placeholder(artist):
            # A VA compilation's "release" is the folder; only the per-track
            # ARTIST + TITLE route can identify its recordings.
            return ""

        key = (artist.casefold(), album.casefold())
        with self._mem_lock:
            cached = self._album_release_cache.get(key, _MISS)
        if cached is not _MISS:
            return cached

        resolved = ""
        try:
            query = (
                f'artist:"{escape_lucene_special_chars(artist)}" '
                f'AND release:"{escape_lucene_special_chars(album)}"'
            )
            releases = self._mb_call(
                lambda: self.mb.search_releases(query, limit=5),
                label="search_releases",
            ) or []
            for release in releases:
                rid = str(release.get("id") or "").strip()
                if rid and _titles_match(album, release.get("title", "")):
                    resolved = rid
                    break
        except Exception as exc:
            logger.debug("Album release lookup failed", album=album, error=str(exc))

        with self._mem_lock:
            self._album_release_cache[key] = resolved
        return resolved

    def _recording_matches_track(
        self, recording_mbid: str, title: str, performer: str
    ) -> bool:
        """Whether a STORED recording MBID actually names this track.

        A fetch failure is NOT evidence the id is wrong; only a successful fetch
        whose title or first artist credit disagrees is.
        """
        seed = self._get_recording(recording_mbid, "artist-credits")
        if not seed:
            return True
        seed_title = str(seed.get("title") or "").strip()
        if seed_title and not _titles_match_exact(title, seed_title):
            return False
        if performer:
            first_credit = artist_from_credit(seed.get("artist-credit") or [])
            if first_credit and not _same_artist(first_credit, performer):
                return False
        return True

    def _work_title_matches_track(self, work_mbid: str, title: str) -> bool:
        """Is a STORED work MBID actually the song this track names?

        The same rule the stored recording id already obeys: a MusicBrainz id is
        not authoritative merely because it is stored. A wrong work MBID (for
        example Santana's "Smooth" work on a "Smooth Criminal" row) made the
        work-first/fallback steps answer "Santana" even on a forced track-page
        detection, because those steps trusted the id without checking WHICH
        song it is. A prefix ("Smooth" for "Smooth Criminal") is never enough.

        A failed fetch (empty title) is NOT evidence the id is wrong, so it
        passes and the id is used as before.
        """
        work_mbid = str(work_mbid or "").strip()
        if not work_mbid:
            return False
        try:
            work_title, _writers = self._work_writers(work_mbid)
        except Exception:
            return True
        work_title = str(work_title or "").strip()
        if not work_title:
            return True
        base_title = _COVER_SUFFIX_RE.sub("", str(title or "")).strip()
        return _titles_match_exact(base_title, work_title)

    def _resolve_recording_mbid(
        self,
        track: dict[str, Any],
        album_artist: str | None = None,
        album_title: str | None = None,
        default_release_mbid: str = "",
        *,
        search_failed_stored: bool = False,
    ) -> str | None:
        del album_title  # retained for signature compatibility

        existing = str(
            track.get("mbid")
            or track.get("recording_mbid")
            or track.get("musicbrainz_trackid")
            or ""
        ).strip()

        title = str(track.get("title") or "").strip()
        if not title:
            return existing or None

        # â­ The PERFORMER, never the album placeholder. A search constrained
        # to ``artist:"Various Artists"`` returns nothing (every compilation
        # track searched that way came back empty); with no usable performer the
        # title alone still finds candidates, which the title/artist check below
        # filters.
        search_artist = comparison_artist(track, album_artist or "")

        if existing:
            seed = self._get_recording(existing, "artist-credits")
            if seed:
                seed_title = str(seed.get("title") or "").strip()
                title_matches = (
                    not seed_title or _titles_match_exact(title, seed_title)
                )
                first_credit = artist_from_credit(seed.get("artist-credit") or [])
                artist_matches = (
                    not search_artist
                    or not first_credit
                    or _same_artist(first_credit, search_artist)
                )
                if title_matches and artist_matches:
                    return existing
                logger.debug(
                    "Stored recording MBID does not match the track — "
                    "resolving again",
                    track=title,
                    stored_mbid=existing,
                )
            else:
                if not search_failed_stored:
                    return existing
                # A stored id MusicBrainz will not return (merged/removed or a
                # bad import tag) used to be accepted as-is and then failed every
                # detail lookup, leaving the cover undecided. The album pass
                # opts into a title+artist resolution; if it finds nothing, the
                # stored id stays as the fallback below instead of being
                # discarded on a transient outage.
                logger.debug(
                    "Stored recording MBID could not be fetched — resolving by "
                    "title/artist",
                    track=title,
                    stored_mbid=existing,
                )

        release_mbid = str(
            track.get("musicbrainz_album_mbid")
            or track.get("musicbrainz_albumid")
            or default_release_mbid
            or ""
        ).strip()

        def _artist_matches(artist_credit: list[dict[str, Any]]) -> bool:
            if not search_artist:
                return True
            return _same_artist(artist_from_credit(artist_credit), search_artist)

        if release_mbid:
            release = _cached_release(release_mbid)
            if release is None:
                try:
                    release = self._mb_call(
                        lambda: self.mb.get_release(
                            release_mbid, inc="recordings+artist-credits"
                        ),
                        label="get_release",
                    ) or {}
                except Exception as exc:
                    logger.debug(
                        "Release lookup failed", release_mbid=release_mbid, error=str(exc)
                    )
                    release = {}
                if release:
                    _cache_release(release_mbid, release)

            for medium in release.get("media", []) or []:
                for mb_track in medium.get("tracks", []) or []:
                    rec = mb_track.get("recording") or {}
                    ct = rec.get("title") or mb_track.get("title") or ""
                    if not _titles_match_exact(title, ct):
                        continue
                    if _artist_matches(
                        rec.get("artist-credit", []) or mb_track.get("artist-credit", [])
                    ):
                        resolved = str(rec.get("id") or "").strip()
                        if resolved:
                            return resolved

        for rec in self._search_recordings_by_title(
            title, limit=10, artist=search_artist or None
        ):
            if not _titles_match_exact(title, rec.get("title", "")):
                continue
            if not _artist_matches(rec.get("artist-credit", []) or []):
                continue
            resolved = str(rec.get("id") or "").strip()
            if resolved:
                return resolved
        return existing or None

    # -- band members -----------------------------------------------------

    def _get_band_members(self, artist: str) -> list[str]:
        if not artist:
            return []
        process_key = str(artist).strip().casefold()
        with self._mem_lock:
            cached = self._band_members_cache.get(artist)
        if cached is not None:
            return cached
        process_cached = _artist_cache_get(_PROCESS_BAND_MEMBERS_CACHE, process_key)
        if process_cached is not _MISS:
            with self._mem_lock:
                self._band_members_cache[artist] = list(process_cached)
            return list(process_cached)
        if artist in getattr(self, "_pass_band_member_attempted", set()):
            return []

        drops_before = self._drops_seen()
        lookup_clean = True
        members: list[str] = []
        try:
            raw_results = self._mb_call(
                lambda: self.mb.search_artists(
                    f'artist:"{escape_lucene_special_chars(artist)}"', limit=3
                ),
                label="search_artists",
            )
            if raw_results is None:
                lookup_clean = False
                results = []
            else:
                results = raw_results
            for result in results:
                if not _same_artist(result.get("name", ""), artist):
                    continue
                artist_mbid = result.get("id")
                if not artist_mbid:
                    continue
                raw_details = self._mb_call(
                    lambda: self.mb.get_artist(artist_mbid, inc="artist-rels") or {},
                    label="get_artist",
                )
                if raw_details is None:
                    lookup_clean = False
                    details = {}
                else:
                    details = _ngs_relations(raw_details)
                for rel in details.get("artist-relation-list", []) or []:
                    if str(rel.get("type", "")).lower() in {"member of band", "member", "is person"}:
                        rel_artist = rel.get("artist") or {}
                        for candidate in (
                            rel_artist.get("name"),
                            rel.get("target-credit"),
                            rel.get("source-credit"),
                        ):
                            if candidate and candidate not in members:
                                members.append(str(candidate).strip())
                break
        except Exception as exc:
            lookup_clean = False
            logger.debug("Failed to fetch band members", artist=artist, error=str(exc))

        clean_answer = (
            lookup_clean
            and self._drops_seen() == drops_before
            and _mb_circuit_remaining() <= 0
        )
        # Only cache non-empty lists in the instance so a rate-limited request
        # doesn't poison writer-vs-band checks for the rest of the scan. A
        # clean empty answer is safe to remember process-wide for the TTL.
        if members:
            with self._mem_lock:
                self._band_members_cache[artist] = members
        if clean_answer:
            _artist_cache_set(_PROCESS_BAND_MEMBERS_CACHE, process_key, members)
        else:
            self._pass_band_member_attempted.add(artist)
        return members

    def _is_writer_same_as_artist(self, writer: str, artist: str) -> bool:
        if _same_artist(writer, artist):
            return True
        return any(_same_artist(writer, member) for member in self._get_band_members(artist))

    # -- state helpers ----------------------------------------------------

    def _is_already_confirmed_cover(self, track: dict[str, Any]) -> bool:
        """True when the track is flagged as a cover and tagged accordingly."""
        if not self._is_cover_flagged(track):
            return False

        def _has_cover_genre(raw: Any) -> bool:
            if not raw:
                return False
            if isinstance(raw, list):
                return any(str(g).strip().lower() == "cover" for g in raw)
            raw = str(raw)
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return any(str(g).strip().lower() == "cover" for g in parsed)
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
            return any(
                part.strip().lower() == "cover" for part in re.split(r"[;,]", raw)
            )

        if _has_cover_genre(track.get("genres")) or _has_cover_genre(
            track.get("musicbrainz_genres")
        ):
            return True
        if _has_cover_annotation(track.get("title", "")):
            return True
        if self.db_conn:
            db_genres = get_track_genres(self.db_conn, track.get("id", "")) or {}
            if _has_cover_genre(db_genres.get("genres")) or _has_cover_genre(
                db_genres.get("musicbrainz_genres")
            ):
                return True
        return False

    @staticmethod
    def _is_cover_flagged(track: dict[str, Any]) -> bool:
        val = track.get("is_cover")
        if val in (None, 0, False):
            return False
        if isinstance(val, str) and val.strip().lower() in ("0", "false", "no", ""):
            return False
        return bool(val)

    @staticmethod
    def _cover_has_original_artist(track: dict[str, Any]) -> bool:
        if not track:
            return False
        if track.get("cover_manual_override"):
            return True
        if not CoverDetector._is_cover_flagged(track):
            return False
        return bool(str(track.get("original_cover_artist") or "").strip())

    @staticmethod
    def _stored_verdict_is_self_referential(track: dict[str, Any]) -> bool:
        """True when a stored cover verdict names the track's own performer."""
        if not CoverDetector._is_cover_flagged(track):
            return False
        if track.get("cover_manual_override"):
            return False

        original = str(track.get("original_cover_artist") or "").strip()
        if not original:
            return False

        performer = str(track.get("artist") or "").strip()
        if not performer or is_track_artist_placeholder(performer):
            return False
        if is_track_artist_placeholder(original):
            return False

        return _same_artist(original, performer)

    # -- persistence ------------------------------------------------------

    @staticmethod
    def _build_update(result: dict[str, Any], track: dict[str, Any]) -> dict[str, Any]:
        original_artist = result.get("original_artist", "")
        source = str(result.get("cover_detection_source") or "").strip()
        work = str(result.get("work") or "").strip()

        # Actively strip out the " (X Cover)" suffix if it was previously added by the scanner
        raw_title = track.get("title", "")
        clean_title = _COVER_SUFFIX_RE.sub("", raw_title).strip()

        reason = (
            f"Cover detection: {result.get('confidence', 'low')} confidence, "
            f"originally by {original_artist or 'unknown'}"
        )
        if source:
            reason += f" (source: {source}"
            if work:
                reason += f", work: {work}"
            reason += ")"

        return {
            "track_id": result["track_id"],
            "title": clean_title,
            "original_artist": original_artist,
            "original_year": result.get("original_year"),
            "writer": result.get("writer", ""),
            "confidence": result.get("confidence", "low"),
            "is_cover": True,
            "file_path": (track or {}).get("file_path"),
            "cover_detection_source": source,
            "work": work,
            "is_cover_reason": reason,
        }

    @staticmethod
    def _file_cover_tags_are_current(
        file_path: str, original: str, expected_title: str = ""
    ) -> bool:
        """Does the AUDIO FILE already carry this cover verdict?

        A re-confirmed cover with the right title suffix used to produce no
        update at all — so a stale ``ORIGINAL_COVER_ARTIST`` left on disk (the
        reported "Santana") survived forever and was re-imported by Navidrome
        on the next scan. Checking the file lets the repair write the full
        verdict once, then go quiet.

        ⭐ The file's TITLE is part of the verdict too. Only ``IS_COVER`` and
        ``ORIGINAL_COVER_ARTIST`` were compared, so a file whose tags said
        "Michael Jackson" but whose TITLE still said "Smooth Criminal
        (Santana Cover)" was declared current and the stale suffix could never
        be repaired — the reported Santana that survived every track-page run
        and was echoed back by Navidrome.

        Returns True (do NOT write) when the path cannot be resolved or the
        file cannot be read: an unreadable file must not churn on every pass.
        """
        path = str(file_path or "").strip()
        if not path:
            return True
        try:
            import os

            from helpers.metadata_reader import (
                read_mp3_metadata,
                read_release_tag_values,
            )
            from services.metadata.tag_file_service import resolve_music_file_path

            resolved = resolve_music_file_path(path) or path
            if not os.path.isfile(resolved):
                return True
            values = read_release_tag_values(resolved) or {}
        except Exception:
            return True

        is_cover = str(values.get("is_cover") or "").strip().lower()
        stored_original = str(values.get("original_cover_artist") or "").strip()
        cover_ok = is_cover in {"1", "true", "yes", "y"}
        if not (
            cover_ok
            and bool(stored_original)
            and _same_artist(stored_original, original)
        ):
            return False

        expected_title = str(expected_title or "").strip()
        if not expected_title:
            return True
        try:
            file_title = str(
                (read_mp3_metadata(resolved) or {}).get("title") or ""
            ).strip()
        except Exception:
            return True
        if not file_title:
            # Unreadable / metadata reading disabled: never churn on a pass that
            # cannot see the title.
            return True
        expected_suffix = _cover_suffix_artist(expected_title)
        file_suffix = _cover_suffix_artist(file_title)
        if expected_suffix and (
            not file_suffix or not _same_artist(file_suffix, expected_suffix)
        ):
            return False
        return canonical_track_title(file_title) == canonical_track_title(
            expected_title
        )

    @staticmethod
    def _update_file_metadata(
        file_path: str,
        title: str,
        additional_genres: list[str],
        *,
        original_artist: str = "",
    ) -> bool:
        """Write a cover verdict to the AUDIO FILE, not only the DB.

        ⭐ THE STALE-ATTRIBUTION LOOP. This used to write ``title`` alone. The
        DB then said ``original_cover_artist = Michael Jackson`` while the file
        still carried ``ORIGINAL_COVER_ARTIST = Santana`` from an older,
        wrong verdict. The next Navidrome import reads the file's tags back
        (``metadata_reader.read_release_tag_values`` — Subsonic never echoes
        these fields), so Santana returned to the DB and the repair rewrote a
        "(Santana Cover)" title on every scan: a file mtime change → Navidrome
        rescan → Popularr scan → repair → again.

        The whole verdict is authoritative, so it is written together: the
        title suffix and ``ORIGINAL_COVER_ARTIST`` can never disagree, on disk
        or in the DB. ``is_cover`` is written as ``"1"`` for the same reason
        (a cleared/absent flag would let the import un-flag the track).
        """
        try:
            from services.metadata.tag_file_service import write_tags_to_file
            from services.metadata.file_write_policy import filter_library_file_tags

            tags: dict[str, Any] = {
                "title": title,
                "is_cover": "1",
                "original_cover_artist": str(original_artist or "").strip(),
            }
            if additional_genres:
                tags["genre"] = "; ".join(additional_genres)
            tags = filter_library_file_tags(tags)
            if not tags:
                return False
            # ``force=True``: this verdict is authoritative. With
            # ``tagging.fill_missing_only`` a populated TITLE /
            # ORIGINAL_COVER_ARTIST frame was never overwritten, so a stale
            # "(Santana Cover)" could not be corrected on disk at all.
            return write_tags_to_file(file_path, tags, force=True)
        except Exception as exc:
            logger.error(
                "Failed to update file metadata", file_path=file_path, error=str(exc)
            )
            return False

    @staticmethod
    def _clear_cover_file_tags(file_path: str, title: str | None = None) -> bool:
        """Remove the cover verdict from the AUDIO FILE's tags.

        ``write_tags_to_file``'s contract is that ``""`` clears a frame and an
        absent key leaves it alone, so empty strings — not omission — are what
        delete ``IS_COVER`` / ``ORIGINAL_COVER_ARTIST``. Without this the next
        Navidrome import reads the stale tag back (OpenSubsonic exposes the
        file's tags) and restores the DB flag that was just cleared.
        """
        tags: dict[str, Any] = {
            "is_cover": "",
            "original_cover_artist": "",
        }
        if title:
            tags["title"] = title
        try:
            from services.metadata.tag_file_service import write_tags_to_file
            from services.metadata.file_write_policy import filter_library_file_tags

            tags = filter_library_file_tags(tags)
            if not tags:
                return False
            # ``force=True`` so a populated TITLE frame is replaced: the point
            # of the clear is to strip the "(X Cover)" suffix from disk, which
            # fill_missing_only would otherwise drop.
            return write_tags_to_file(file_path, tags, force=True)
        except Exception as exc:
            logger.debug(
                "Failed to clear cover file tags", file_path=file_path, error=str(exc)
            )
            return False

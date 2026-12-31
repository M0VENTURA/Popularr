"""Discogs enrichment service.

Rebuilt with the following corrections:

- ``EP`` is no longer treated as a single release format. EP membership is
  reported separately, and an EP *lead* track is promoted to a single at
  medium confidence, since lead tracks are commonly issued as singles while
  deep cuts are not.
- Confidence no longer requires a perfect title match. Verified non-exact
  matches now produce usable medium-confidence evidence, while only exact,
  artist-verified, non-promo, non-EP matches reach the 0.85 "full
  confidence" band used by the single-detection early exit.
- ``artist_verified``, ``is_promo`` and ``is_ep_lead`` are propagated in the
  returned confidence metadata so callers can gate the early exit correctly.
- Cached release rows preserve release type and track count; an unknown
  release type is no longer silently coerced to "album".
- Failed artist-release, release-tracklist and official-video lookups are no
  longer cached as definitive negatives.
- HTTP and database work no longer happens while holding the service lock.
- Special-edition album context no longer disables detection outright.
- Global search artist matching is token-aware rather than substring-based.
- Service resolution uses a per-token registry, so an empty token can never
  evict a working, cache-warm instance.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from difflib import SequenceMatcher
from typing import Any, TypedDict

import structlog

try:  # Optional C-speed fuzzy matching
    from rapidfuzz import fuzz as _rapidfuzz_fuzz
except ImportError:
    _rapidfuzz_fuzz = None

from api_clients.discogs_http import DiscogsHttpClient
from helpers.ttl_cache import TTLCache
from helpers.normalization_service import (
    normalize_title_for_lookup,
    strip_parentheses,
    strip_featured_artist,
    strip_featured_guest_suffix,
    clean_discogs_biography,
    edition_annotations_compatible,
)

logger = structlog.get_logger(__name__)
# Force this specific module to emit DEBUG logs regardless of global config
logging.getLogger(__name__).setLevel(logging.DEBUG)

# --- CONSTANTS ---------------------------------------------------------------

MIN_DISCOGS_SIMILARITY = 0.75

# Confidence at or above which a Discogs match is treated as a definitive
# high-confidence source (and may short-circuit the remaining detection arms).
DISCOGS_FULL_CONFIDENCE = 0.85

# Minimum confidence for an artist-verified match to count as evidence at all.
DISCOGS_MIN_MATCH_CONFIDENCE = 0.75

# Minimum confidence for an unverified (global search) match to count.
DISCOGS_MIN_UNVERIFIED_CONFIDENCE = 0.50

# Weight applied to unverified global-search matches. Deliberately below
# DISCOGS_FULL_CONFIDENCE so these can never trigger the early exit.
DISCOGS_UNVERIFIED_WEIGHT = 0.60

# Promo-only matches are capped below the full-confidence band.
DISCOGS_PROMO_CONFIDENCE_CAP = 0.74

# EP lead tracks are frequently issued as singles, so they count as evidence,
# but capped below the full-confidence band: an EP lead track is supporting
# evidence requiring corroboration, never a definitive single on its own.
DISCOGS_EP_LEAD_CONFIDENCE_CAP = 0.74

# Maximum tracks on a release still considered EP-sized for lead-track logic.
MAX_EP_TRACKS = 6

ALBUM_FORMAT_TOKENS = frozenset({"album", "lp", "compilation", "mixtape"})

# NOTE: "ep" is intentionally excluded here. A track appearing on an EP is not
# by itself evidence that the track was released as a single; only an EP lead
# track is promoted, and then only at medium confidence.
SINGLE_FORMAT_TOKENS = frozenset({"single", "maxi", "maxi-single"})
SUPPORTING_RELEASE_FORMAT_TOKENS = frozenset({"ep"})

MAX_SINGLE_TRACKS = 6

# Cap master-format resolutions per artist fetch (see resolve_master_formats).
_MAX_MASTER_FORMAT_RESOLUTIONS = 15

INVERTED_RETRY_MIN_SIMILARITY = 0.50


def _sanitize_release_name(album_name: str) -> str:
    """Strips '(Topshelf Edition)', '[Deluxe Version]', etc. for exact API matches."""
    if not album_name:
        return ""
    cleaned = re.sub(
        r"\s*[\(\[].*?(edition|deluxe|remaster|version|bonus|expanded|explicit|clean).*?[\)\]]",
        "",
        album_name,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned if cleaned else album_name


def _normalise_discogs_artist(value: str) -> str:
    """Normalise a Discogs artist string, stripping numeric disambiguators."""
    value = strip_featured_artist(value or "")
    value = re.sub(r"\s+\(\d+\)\s*$", "", value)
    value = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", value)
    value = normalize_title_for_lookup(value)
    return re.sub(r"\s+", " ", value).strip()


def _artist_cache_key(artist: str) -> str:
    return _normalise_discogs_artist(artist) or str(artist or "").strip().lower()


# --- CONFIDENCE --------------------------------------------------------------

def calculate_discogs_confidence(
    title: str,
    similarity_ratio: float,
    artist_verified: bool,
    is_promo: bool = False,
    is_ep_lead: bool = False,
) -> dict[str, Any]:
    """Calculate Discogs match confidence.

    Match eligibility and full confidence are separate concepts:

    - ``matched`` indicates the result is usable evidence.
    - ``confidence >= DISCOGS_FULL_CONFIDENCE`` indicates an exact,
      artist-verified, non-promo, non-EP match that may be treated as
      definitive.

    ``is_ep_lead`` marks a lead/opening track on an EP-sized release. These
    are commonly issued as singles and count as evidence, but are capped in
    the medium band so they always require corroboration.
    """
    sim = max(0.0, min(1.0, float(similarity_ratio or 0.0)))

    metadata: dict[str, Any] = {
        "similarity_ratio": round(sim, 2),
        "artist_verified": bool(artist_verified),
        "is_promo": bool(is_promo),
        "is_ep_lead": bool(is_ep_lead),
    }

    if sim < MIN_DISCOGS_SIMILARITY:
        return {"matched": False, "confidence": 0.0, "metadata": metadata}

    if artist_verified:
        confidence = DISCOGS_FULL_CONFIDENCE * sim
    else:
        confidence = DISCOGS_UNVERIFIED_WEIGHT * sim

    # Very short titles are prone to collision unless the match is near exact.
    if len(str(title or "").split()) <= 2 and sim < 0.95:
        confidence *= 0.75

    if is_promo:
        confidence = min(confidence, DISCOGS_PROMO_CONFIDENCE_CAP)

    if is_ep_lead:
        confidence = min(confidence, DISCOGS_EP_LEAD_CONFIDENCE_CAP)

    final = round(max(0.0, min(1.0, confidence)), 2)

    minimum_required = (
        DISCOGS_MIN_MATCH_CONFIDENCE
        if artist_verified
        else DISCOGS_MIN_UNVERIFIED_CONFIDENCE
    )

    logger.debug(
        "Discogs confidence calculated", 
        title=title, 
        similarity=round(sim, 3), 
        artist_verified=artist_verified, 
        is_promo=is_promo, 
        is_ep_lead=is_ep_lead, 
        final_confidence=final
    )

    return {
        "matched": final >= minimum_required,
        "confidence": final,
        "metadata": metadata,
    }


# --- TITLE MATCHING ----------------------------------------------------------

DISCOGS_NOISE_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:the\s+)?"
    r"(?:single|ep|promo|radio\s+edit|edit|explicit|clean|remaster(?:ed)?|mono|stereo|album\s+version)"
    r"\s*$",
    re.IGNORECASE,
)


def _clean_title_for_comparison(title: str) -> str:
    if not title:
        return ""
    value = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title)
    value = DISCOGS_NOISE_SUFFIX_RE.sub("", value)
    return normalize_title_for_lookup(value)


def release_format_key(formats: Any) -> str:
    """Normalize a Discogs ``format`` value (str or list) to a token string."""
    if not formats:
        return ""
    if isinstance(formats, str):
        parts = re.split(r"[,/]", formats)
    elif isinstance(formats, (list, tuple)):
        parts = [p for f in formats for p in re.split(r"[,/]", str(f))]
    else:
        parts = [str(formats)]
    return " ".join(p.strip().lower() for p in parts if p and p.strip())


_release_format_key = release_format_key


def release_format_tokens(formats: Any) -> set[str]:
    """Return a normalised token set for a Discogs ``format`` value."""
    key = release_format_key(formats)
    if not key:
        return set()
    return set(re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)?", key))


_PART_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
_PART_ROMAN_NUMBERS = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5,
    "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
}
#: "Part 3", "Pt. 2", "Part Two", "Volume II" — a sequel marker. Two titles
#: with DIFFERENT markers are different songs, however high the raw string
#: similarity; the same marker (or none in both) is required.
_PART_NUMBER_RE = re.compile(
    r"\b(?:part|pt\.?|volume|vol\.?)\s*"
    r"([0-9]+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"i{1,3}|iv|v|vi{0,3}|ix|x)\b",
    re.IGNORECASE,
)


def _part_number(title: str) -> int | None:
    """The sequel number in a title ("Part 3", "Pt. II"), or None."""
    match = _PART_NUMBER_RE.search(title or "")
    if not match:
        return None
    raw = match.group(1).strip().lower().rstrip(".")
    if raw.isdigit():
        return int(raw)
    if raw in _PART_WORD_NUMBERS:
        return _PART_WORD_NUMBERS[raw]
    return _PART_ROMAN_NUMBERS.get(raw)


def _discogs_title_similarity(local_title: str, candidate_title: str) -> float:
    local_key = _clean_title_for_comparison(local_title)
    candidate_key = _clean_title_for_comparison(candidate_title)
    if not local_key or not candidate_key:
        return 0.0

    # ⭐ A SEQUEL IS NOT A TITLE VARIANT. "Anthem Part Two" scored ~0.95
    # against "Anthem Part 3", so every deep cut on blink-182's ONE MORE TIME…
    # (2023) "matched" an older single and was flagged high-confidence. The
    # release-year check then read the old single's 2019 year as a pre-album
    # release and corroborated it. Require the part markers to agree; a bare
    # title is not the sequel either.
    if _part_number(local_title) != _part_number(candidate_title):
        return 0.0

    if local_key == candidate_key:
        return 1.0

    shorter, longer = (
        (local_key, candidate_key)
        if len(local_key) <= len(candidate_key)
        else (candidate_key, local_key)
    )
    if shorter in longer and len(shorter) / len(longer) >= 0.70:
        return 0.95

    if "/" in (local_title or "") or "/" in (candidate_title or ""):
        for raw in (local_title, candidate_title):
            if "/" not in (raw or ""):
                continue
            primary = re.split(r"\s*/\s*", raw.strip(), maxsplit=1)[0] if raw else ""
            primary_key = _clean_title_for_comparison(primary)
            if not primary_key:
                continue
            if primary_key == local_key or primary_key == candidate_key:
                return 0.95
            for other_key in (local_key, candidate_key):
                if primary_key in other_key and len(primary_key) / len(other_key) >= 0.70:
                    return 0.95

    def _sorted(value: str) -> str:
        return " ".join(sorted(value.split()))

    sim = (
        max(
            _rapidfuzz_fuzz.token_set_ratio(local_key, candidate_key),
            _rapidfuzz_fuzz.partial_ratio(local_key, candidate_key),
        )
        / 100.0
        if _rapidfuzz_fuzz is not None
        else max(
            SequenceMatcher(None, local_key, candidate_key).ratio(),
            SequenceMatcher(None, _sorted(local_key), _sorted(candidate_key)).ratio(),
        )
    )

    local_words = re.findall(r"[a-z0-9]+", local_key)
    cand_words = re.findall(r"[a-z0-9]+", candidate_key)
    if cand_words and len(local_words) > 2 * len(cand_words):
        local_set = set(local_words)
        if all(w in local_set for w in cand_words):
            return 0.60

    return sim


def _release_artist_matches(result_artist: str, query_artist: str) -> bool:
    """Token-aware artist comparison for global Discogs search results."""
    query_key = _normalise_discogs_artist(query_artist)
    result_key = _normalise_discogs_artist(result_artist)

    if not query_key or not result_key:
        return False

    if query_key == result_key:
        return True

    query_tokens = set(query_key.split())
    result_tokens = set(result_key.split())

    # Single-token artist names are too collision-prone for partial matching.
    if len(query_tokens) < 2 or len(result_tokens) < 2:
        return False

    overlap = len(query_tokens & result_tokens)
    denominator = max(len(query_tokens), len(result_tokens))

    return denominator > 0 and (overlap / denominator) >= 0.80


def _search_result_matches_artist(result: dict[str, Any], artist: str) -> bool:
    """True when a Discogs global-search result is credited to ``artist``.

    Discogs ``/database/search`` results carry the artist credit in ONE of two
    places depending on the release: a dedicated ``artist`` field, OR embedded
    in the ``title`` as ``"AFI - The Leaving Song Pt. II"``. The old filter read
    only the ``artist`` field, so every title-embedded result was dropped and the
    global-search fallback could never fire — a second, independent reason the
    reported single was missed even after the artist-releases scan failed.

    Returns False when neither the field nor the title's leading credit segment
    matches, so a genuinely different artist's release is still excluded.
    """
    if _release_artist_matches(str(result.get("artist") or ""), artist):
        return True

    # No usable artist field — fall back to the leading credit segment of the
    # title. Discogs separates "Artist - Title" with an ASCII hyphen or an
    # en/em dash, so split on any of them and compare just the credit.
    title = str(result.get("title") or "")
    if not title:
        return False
    parts = re.split(r"\s+[-–—]\s+", title, maxsplit=1)
    if len(parts) == 2 and parts[0].strip():
        return _release_artist_matches(parts[0].strip(), artist)
    return False


# --- TYPES -------------------------------------------------------------------

class DiscogsTrack(TypedDict):
    number: str
    title: str
    artist: str
    duration: int | None
    isrc: str


class DiscogsArtistProfile(TypedDict):
    profile: str
    real_name: str | None
    urls: list[str]
    images: list[dict[str, Any]]


def _parse_discogs_duration(duration_str: str) -> int | None:
    if not duration_str:
        return None
    try:
        parts = duration_str.split(":")
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        pass
    return None


def resolve_master_formats(releases: list[dict[str, Any]], http: DiscogsHttpClient) -> None:
    resolved = 0
    for rel in releases:
        if not isinstance(rel, dict):
            continue
        if (
            rel.get("type") == "master"
            and not rel.get("format")
            and str(rel.get("role") or "Main").lower() == "main"
            and rel.get("main_release")
        ):
            if resolved >= _MAX_MASTER_FORMAT_RESOLUTIONS:
                continue
            resolved += 1
            try:
                main = http.get_release(rel["main_release"])
                rel["format"] = [
                    " ".join(
                        part
                        for part in (
                            str(f.get("name") or ""),
                            " ".join(str(d) for d in (f.get("descriptions") or [])),
                        )
                        if part
                    )
                    for f in (main.get("formats") or [])
                ]
                rel["track_count"] = len(main.get("tracklist") or []) or None
            except Exception as exc:
                logger.debug(
                    "Master format lookup failed",
                    title=rel.get("title"),
                    error=str(exc),
                )


# --- SERVICE -----------------------------------------------------------------

class DiscogsService:
    #: ``(max_entries, ttl_seconds)`` for each process cache. Lazily created by
    #: ``__getattr__`` so callers that construct the service via ``__new__``
    #: (test doubles / smoke probes) still get bounded TTL caches rather than an
    #: AttributeError.
    _CACHE_SPECS: dict[str, tuple[int, float]] = {
        "_single_cache": (5000, 6 * 60 * 60),
        "_video_cache": (5000, 12 * 60 * 60),
        "_artist_releases_cache": (1000, 6 * 60 * 60),
        "_release_tracks_cache": (2000, 24 * 60 * 60),
        "_release_detail_cache": (2000, 24 * 60 * 60),
    }
    #: Cross-process cache namespaces (``musicbrainz_cache_store``): the scan,
    #: the queue worker and every WebUI worker otherwise each paid the same
    #: Discogs requests. Mirrored by ``TTLCache(shared_namespace=…)``.
    _CACHE_NAMESPACES: dict[str, str] = {
        "_single_cache": "discogs_single",
        "_video_cache": "discogs_video",
        "_artist_releases_cache": "discogs_artist_releases",
        "_release_tracks_cache": "discogs_release_tracks",
        "_release_detail_cache": "discogs_release_detail",
    }

    def __getattr__(self, name: str) -> Any:
        spec = self._CACHE_SPECS.get(name)
        if spec is not None:
            cache = TTLCache(
                max_entries=spec[0],
                ttl_seconds=spec[1],
                shared_namespace=self._CACHE_NAMESPACES.get(name),
            )
            object.__setattr__(self, name, cache)
            return cache
        raise AttributeError(name)

    def __init__(
        self,
        token: str,
        http_client: DiscogsHttpClient | None = None,
        enabled: bool = True,
    ):
        self.token = token or ""
        self.enabled = enabled
        self.http = http_client or DiscogsHttpClient(token=token)
        self._single_cache = TTLCache(
            max_entries=5000,
            ttl_seconds=6 * 60 * 60,
            shared_namespace=self._CACHE_NAMESPACES["_single_cache"],
        )
        self._video_cache = TTLCache(
            max_entries=5000,
            ttl_seconds=12 * 60 * 60,
            shared_namespace=self._CACHE_NAMESPACES["_video_cache"],
        )
        self._artist_releases_cache = TTLCache(
            max_entries=1000,
            ttl_seconds=6 * 60 * 60,
            shared_namespace=self._CACHE_NAMESPACES["_artist_releases_cache"],
        )
        self._release_tracks_cache = TTLCache(
            max_entries=2000,
            ttl_seconds=24 * 60 * 60,
            shared_namespace=self._CACHE_NAMESPACES["_release_tracks_cache"],
        )
        self._release_detail_cache = TTLCache(
            max_entries=2000,
            ttl_seconds=24 * 60 * 60,
            shared_namespace=self._CACHE_NAMESPACES["_release_detail_cache"],
        )
        self._lock = threading.Lock()

    # -- helpers ----------------------------------------------------------

    def _normalize_title(self, title: str) -> str:
        base = strip_parentheses(strip_featured_guest_suffix(title) or title)
        return normalize_title_for_lookup(base or title)

    def _usable(self) -> bool:
        return bool(
            self.enabled
            and self.token
            and self.token.strip().lower()
            not in ("your_discogs_token", "your_token", "placeholder")
        )

    # -- artist releases --------------------------------------------------

    def _get_artist_releases(self, artist: str) -> list[dict[str, Any]]:
        """Return cached artist releases, fetching outside the service lock.

        Only a completed lookup is cached. A failed or unresolved lookup
        returns an empty list without poisoning the cache for the rest of
        the process.
        """
        key = _artist_cache_key(artist)

        cached = self._artist_releases_cache.get(key)
        if cached is not None:
            logger.debug("Discogs artist releases cache hit", artist=artist)
            return cached

        releases: list[dict[str, Any]] = []
        lookup_succeeded = False

        rows = None
        try:
            from services.popularity.release_cache_service import (
                get_cached_artist_release_rows,
            )

            rows = get_cached_artist_release_rows(artist, source="discogs")
        except Exception as exc:
            logger.debug("Release-cache read failed", artist=artist, error=str(exc))

        if rows is not None:
            lookup_succeeded = True
            releases = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                release_type = str(row.get("release_type") or "").strip().lower()
                formats = [release_type] if release_type else []
                if row.get("is_promo"):
                    formats.append("promo")
                releases.append(
                    {
                        "title": str(row.get("title") or ""),
                        "role": "Main",
                        "id": str(row.get("release_id") or ""),
                        "year": row.get("year"),
                        "format": formats,
                        "track_count": row.get("track_count"),
                    }
                )
        else:
            artist_id = self.get_artist_id(artist)
            if artist_id:
                try:
                    releases = (
                        self.http.get_artist_releases_all(artist_id, max_pages=10) or []
                    )
                    lookup_succeeded = True
                    resolve_master_formats(releases, self.http)
                    try:
                        from services.popularity.release_cache_service import (
                            upsert_artist_release_rows,
                        )

                        upsert_artist_release_rows(artist, releases)
                    except Exception as exc:
                        logger.debug(
                            "Release-cache write-back failed",
                            artist=artist,
                            error=str(exc),
                        )
                except Exception as exc:
                    logger.debug(
                        "Artist release lookup failed",
                        artist=artist,
                        artist_id=artist_id,
                        error=str(exc),
                    )

        if lookup_succeeded:
            existing = self._artist_releases_cache.get(key)
            if existing is not None:
                return existing
            self._artist_releases_cache.set(key, releases)

        return releases

    @staticmethod
    def _release_is_promo(rel: dict[str, Any]) -> bool:
        return "promo" in release_format_tokens(rel.get("format"))

    # -- release scanning -------------------------------------------------

    def _scan_releases(
        self,
        title: str,
        releases: list[dict[str, Any]],
        artist_verified: bool = True,
    ) -> dict[str, Any] | None:
        best_commercial: dict[str, Any] | None = None
        best_promo: dict[str, Any] | None = None
        best_ep: dict[str, Any] | None = None
        best_commercial_score = 0.0
        best_promo_score = 0.0
        best_ep_score = 0.0

        title = strip_featured_guest_suffix(title) or title

        def _status(
            rel: dict[str, Any],
            formats: str,
            is_promo: bool,
            is_single_format: bool,
            is_ep_format: bool,
            sim: float,
        ) -> dict[str, Any]:
            return {
                "is_single": bool(is_single_format),
                "appears_on_ep": bool(is_ep_format),
                "is_ep_lead": False,
                "is_promo": is_promo,
                "release_title": str(rel.get("title") or ""),
                "release_year": rel.get("year") if isinstance(rel.get("year"), int) else None,
                "release_id": str(rel.get("id") or "") or None,
                "format": formats,
                "similarity": round(sim, 2),
                "artist_verified": artist_verified,
            }

        # The title gate runs FIRST and is purely local. It used to run last,
        # after a `format` requirement that the artist-releases endpoint cannot
        # satisfy: that endpoint reports the PHYSICAL medium ("CD", "Vinyl") or
        # nothing at all, while the SINGLE/EP type token lives in the release
        # detail's `formats[].descriptions` — so a genuine single arrived
        # format-less and was skipped before its (perfect) title match was ever
        # computed. Gating on the title first means a matching release is never
        # discarded for want of a field we can fetch, and the expensive format
        # resolution below only runs for releases that already match.
        for rel in releases:
            if not isinstance(rel, dict):
                continue
            if str(rel.get("role") or "Main").strip().lower() != "main":
                continue

            rel_title = str(rel.get("title") or "")
            if not edition_annotations_compatible(title, rel_title):
                continue
            if not self._normalize_title(rel_title):
                continue

            sim = _discogs_title_similarity(title, rel_title)
            if sim < MIN_DISCOGS_SIMILARITY:
                continue

            tokens = release_format_tokens(rel.get("format"))
            if not (SINGLE_FORMAT_TOKENS & tokens or SUPPORTING_RELEASE_FORMAT_TOKENS & tokens):
                # No single/EP type on the row (common on the artist-releases
                # endpoint) — resolve it from the release detail now that the
                # title has matched. The result is cached on the release dict,
                # so this is paid once per artist, not once per track.
                if not self._resolve_release_format(rel):
                    continue
                tokens = release_format_tokens(rel.get("format"))

            if ALBUM_FORMAT_TOKENS & tokens:
                continue

            is_single_format = bool(SINGLE_FORMAT_TOKENS & tokens)
            is_ep_format = bool(SUPPORTING_RELEASE_FORMAT_TOKENS & tokens)
            if not is_single_format and not is_ep_format:
                continue

            track_count = rel.get("track_count")
            try:
                if track_count and int(track_count) > MAX_SINGLE_TRACKS:
                    continue
            except (TypeError, ValueError):
                pass

            # ⭐ A MATCHING RELEASE *TITLE* IS ONLY A CANDIDATE. Unless the
            # normalized title is EXACT, require the release tracklist to
            # contain the track. The artist page mixes every era, so a fuzzy
            # title match ("Anthem Part Two" vs the 2023 deep cut "Anthem
            # Part 3", or "Dance With Me" vs "Dance With Me Tonight") must not
            # be treated as proof — that false single, plus its old release
            # year, pushed every track on ONE MORE TIME… to high confidence.
            # ⚠️ Do not use ``sim`` for exactness: token_set_ratio returns 1.0
            # for a title that is merely a SUBSET of the release title.
            _exact_title = _clean_title_for_comparison(
                title
            ) == _clean_title_for_comparison(rel_title)
            if not _exact_title:
                contains = self._release_tracklist_contains(rel, title)
                if contains is not True:
                    logger.debug(
                        "Discogs title matched but the release tracklist did "
                        "not contain the track — rejecting",
                        title=title,
                        rel_title=rel_title,
                        release_id=rel.get("id"),
                        contains=contains,
                    )
                    continue

            formats = release_format_key(rel.get("format"))
            is_promo = "promo" in tokens
            status = _status(rel, formats, is_promo, is_single_format, is_ep_format, sim)

            if is_single_format and not is_promo:
                if sim > best_commercial_score:
                    best_commercial_score = sim
                    best_commercial = status
                    logger.debug("New best commercial single candidate found", title=title, rel_title=rel_title, sim=round(sim, 3))
            elif is_single_format and is_promo:
                if sim > best_promo_score:
                    best_promo_score = sim
                    best_promo = status
                    logger.debug("New best promo single candidate found", title=title, rel_title=rel_title, sim=round(sim, 3))
            elif is_ep_format:
                if sim > best_ep_score:
                    best_ep_score = sim
                    best_ep = status
                    logger.debug("New best EP candidate found", title=title, rel_title=rel_title, sim=round(sim, 3))

        return best_commercial or best_promo or best_ep

    def _release_detail(self, rel: dict[str, Any]) -> dict[str, Any] | None:
        """The release detail (formats + tracklist), fetched once per release.

        Cached on the artist-release row so every track on the album reuses one
        call. A failed fetch is NOT cached — the next track may retry once the
        API recovers.
        """
        release_id = rel.get("main_release") or rel.get("id")
        if not release_id:
            return None
        cached = self._release_detail_cache.get(str(release_id))
        if isinstance(cached, dict):
            return cached or None
        try:
            detail = self.http.get_release(release_id)
        except Exception as exc:
            logger.debug(
                "Release detail lookup failed",
                release_id=release_id,
                error=str(exc),
            )
            return None
        if not detail:
            return None
        # Stored in its own bounded cache rather than on the cached artist
        # release row: nested detail payloads no longer keep every artist's
        # discography resident for the whole process lifetime.
        self._release_detail_cache.set(str(release_id), detail)
        return detail

    def _release_tracklist_contains(
        self, rel: dict[str, Any], title: str
    ) -> bool | None:
        """True when the release's tracklist really contains ``title``.

        ⭐ A RELEASE *TITLE* IS NOT A TRACKLIST. The artist-releases endpoint
        carries no tracklist, so the scanner used to treat a release whose
        title merely RESEMBLED the track as a single of that track. That is how
        "Anthem Part Two"'s old single was credited to the 2023 deep cut
        "Anthem Part 3" — and, with the old release-year check, pushed every
        track on ONE MORE TIME… to high-confidence single.

        ``None`` means the tracklist could not be read; the caller rejects a
        fuzzy title match unless this is True. An exact title match is strong
        enough without the extra call.
        """
        detail = self._release_detail(rel)
        tracklist = (detail or {}).get("tracklist") or []
        if not tracklist:
            return None
        for entry in tracklist:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type_") or "").strip().lower() == "heading":
                continue
            entry_title = str(entry.get("title") or "").strip()
            if not entry_title:
                continue
            if _discogs_title_similarity(title, entry_title) >= 0.90:
                return True
        return False

    def _resolve_release_format(self, rel: dict[str, Any]) -> bool:
        """Fetch ``format``/``track_count`` for one release and cache them on it.

        The Discogs ``/artists/{id}/releases`` endpoint does NOT carry the
        single/EP TYPE token — it reports the physical medium ("CD", "Vinyl")
        or nothing — while ``resolve_master_formats`` only covers the first
        ``_MAX_MASTER_FORMAT_RESOLUTIONS`` masters. A single past that cap
        (or a non-master release row, which it skips entirely) therefore
        arrives with no single/EP signal and was invisible to
        ``_scan_releases``.

        Called only after a release's title has already matched the track, so
        the cost is bounded to real candidates rather than the whole
        discography. The resolved values are written back onto ``rel`` — the
        dicts live in ``_artist_releases_cache`` — so the lookup is paid once
        per artist, not once per track. Returns True when a single/EP type
        token was recovered.
        """
        release_id = rel.get("main_release") or rel.get("id")
        if not release_id:
            return False
        detail = self._release_detail(rel)
        if not detail:
            return False

        formats = [
            " ".join(
                part
                for part in (
                    str(f.get("name") or ""),
                    " ".join(str(d) for d in (f.get("descriptions") or [])),
                )
                if part
            )
            for f in (detail.get("formats") or [])
        ]
        if not formats:
            return False
        rel["format"] = formats
        if detail.get("tracklist") and not rel.get("track_count"):
            rel["track_count"] = len(detail.get("tracklist") or []) or None
        return bool(release_format_tokens(formats) & (SINGLE_FORMAT_TOKENS | SUPPORTING_RELEASE_FORMAT_TOKENS))

    # -- EP lead track ----------------------------------------------------

    @staticmethod
    def _is_lead_position(position: Any) -> bool:
        """True when a Discogs tracklist position denotes the opening track.

        Handles plain numbering ("1", "01"), vinyl sides ("A1", "A"), and
        disc-qualified numbering ("1-1", "1.1").
        """
        value = str(position or "").strip().upper()
        if not value:
            return False

        # Disc-qualified numbering: only disc one's first track leads.
        match = re.fullmatch(r"(\d+)\s*[-.]\s*(\d+)", value)
        if match:
            return int(match.group(1)) == 1 and int(match.group(2)) == 1

        if value.isdigit():
            return int(value) == 1

        # Vinyl: side A position 1, or a side-A-only marker.
        match = re.fullmatch(r"A(\d*)", value)
        if match:
            return match.group(1) in ("", "1")

        return False

    def _get_release_tracks_cached(self, release_id: str) -> list[DiscogsTrack]:
        if not release_id:
            return []

        cached = self._release_tracks_cache.get(release_id)
        if cached is not None:
            logger.debug("Discogs release tracks cache hit", release_id=release_id)
            return cached

        tracks = self.get_release_tracks(release_id)

        # Only cache a non-empty result so a transient failure is retried.
        if tracks:
            self._release_tracks_cache.set(release_id, tracks)

        return tracks

    def _is_ep_title_track(self, title: str, ep_title: str) -> bool:
        """True when the track is the EP's own title track.

        The title track of an EP is a lead/single candidate just like the
        opening track — often it is not positioned first on the tracklist.
        """
        if not title or not ep_title:
            return False
        if not edition_annotations_compatible(title, ep_title):
            return False
        left = _clean_title_for_comparison(title)
        right = _clean_title_for_comparison(ep_title)
        if left and right and left == right:
            return True
        return _discogs_title_similarity(title, ep_title) >= 0.95

    def _is_ep_lead_track(self, release_id: str, title: str) -> bool:
        """True when ``title`` is the opening track of an EP-sized release.

        EP lead tracks are frequently issued as singles, so they are treated
        as medium-confidence evidence. Deep cuts on the same EP are not.
        """
        tracks = self._get_release_tracks_cached(release_id)
        if not tracks or len(tracks) > MAX_EP_TRACKS:
            logger.debug("Rejected EP lead track: track count missing or exceeds max", track=title, release_id=release_id, track_count=len(tracks))
            return False

        lead: DiscogsTrack | None = None
        for track in tracks:
            if self._is_lead_position(track.get("number")):
                lead = track
                break
        if lead is None:
            lead = tracks[0]

        lead_title = str(lead.get("title") or "")
        if not lead_title:
            return False

        sim = _discogs_title_similarity(title, lead_title)
        is_lead = sim >= MIN_DISCOGS_SIMILARITY
        
        logger.debug(
            "EP lead track evaluation", 
            query_title=title, 
            lead_title=lead_title, 
            similarity=round(sim, 3), 
            accepted=is_lead
        )
        
        return is_lead

    # -- single status ----------------------------------------------------

    def get_single_status(
        self,
        title: str,
        artist: str,
        album_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        empty = {
            "is_single": False,
            "appears_on_ep": False,
            "is_ep_lead": False,
            "is_promo": False,
            "release_title": "",
            "release_year": None,
            "release_id": None,
            "format": "",
            "similarity": 0.0,
            "artist_verified": False,
        }

        if not self._usable() or not title or not artist:
            result = dict(empty)
            if title and artist and not self._usable():
                result["error"] = True
            return result

        # NOTE: A special-edition local album does not mean the track was never
        # released as a single. Detection continues; the caller may still use
        # edition context for stricter compatibility checks.
        del album_context

        title_key = self._normalize_title(title)
        cache_key = (_artist_cache_key(artist), title_key)

        cached = self._single_cache.get(cache_key)
        if cached is not None:
            logger.debug("Discogs single status cache hit", artist=artist, track=title)
            return cached

        artist_releases = self._get_artist_releases(artist) or []
        _lookup_failed = False
        # Which artist's cache the match came from — the inverted retry below
        # scans the INVERTED artist's release list, whose cache rows must be
        # the ones corrected by the write-back at the end.
        _cache_artist = artist
        status = self._scan_releases(title, artist_releases, artist_verified=True)

        if status is None:
            logger.debug(
                "No single match on artist releases, trying global search",
                artist=artist,
                track=title,
                release_count=len(artist_releases),
            )

            try:
                results = (
                    self.http.search_database(
                        {
                            "q": f"{strip_featured_artist(artist)} {title_key}",
                            "type": "release",
                            "per_page": 25,
                        }
                    )
                    or []
                )
            except Exception as exc:
                _lookup_failed = True
                logger.debug(
                    "Discogs global release search failed",
                    artist=artist,
                    track=title,
                    error=str(exc),
                )
                results = []

            results = [
                r
                for r in results
                if isinstance(r, dict)
                and _search_result_matches_artist(r, artist)
            ]
            status = self._scan_releases(title, results, artist_verified=False)
            
            if status:
                logger.debug("Global search found match", track=title, artist=artist, release_id=status.get("release_id"), similarity=status.get("similarity"))

        _inv_used = False
        if status is None or float(status.get("similarity") or 0.0) < INVERTED_RETRY_MIN_SIMILARITY:
            try:
                from services.popularity.popularity_sources import invert_featured_artist

                inverted = invert_featured_artist(artist)
            except Exception:
                inverted = artist

            if inverted and inverted != artist:
                logger.debug("Trying inverted artist search", original=artist, inverted=inverted)
                _std_sim = float(status.get("similarity") or 0.0) if status else 0.0
                inv_status = self._scan_releases(
                    title,
                    self._get_artist_releases(inverted) or [],
                    artist_verified=True,
                )
                if inv_status is None:
                    try:
                        inv_results = (
                            self.http.search_database(
                                {
                                    "q": f"{inverted} {title_key}",
                                    "type": "release",
                                    "per_page": 25,
                                }
                            )
                            or []
                        )
                    except Exception as exc:
                        _lookup_failed = True
                        logger.debug(
                            "Discogs inverted search failed",
                            artist=inverted,
                            track=title,
                            error=str(exc),
                        )
                        inv_results = []
                    inv_status = self._scan_releases(
                        title, inv_results, artist_verified=False
                    )
                if inv_status and float(inv_status.get("similarity") or 0.0) > _std_sim:
                    inv_status["inverted_match_used"] = True
                    status = inv_status
                    _inv_used = True
                    _cache_artist = inverted
                    logger.info(
                        "Inverted artist match retry succeeded",
                        standard_sim=_std_sim,
                        inverted=inverted,
                        sim=inv_status.get("similarity", 0.0),
                    )

        if status is None:
            status = dict(empty)
            if _lookup_failed:
                status["error"] = True
        elif _lookup_failed:
            status["error"] = True

        # An EP-only match is promoted to a single when the track opens the
        # EP OR is the EP's title track, since both are commonly issued as
        # singles. Confidence is capped in the medium band by
        # calculate_discogs_confidence().
        if (
            status.get("appears_on_ep")
            and not status.get("is_single")
            and status.get("release_id")
        ):
            ep_title = str(status.get("release_title") or "")
            if self._is_ep_title_track(title, ep_title) or self._is_ep_lead_track(
                str(status["release_id"]), title
            ):
                status["is_single"] = True
                status["is_ep_lead"] = True
                logger.debug(
                    "EP lead/title track accepted as single",
                    artist=artist,
                    track=title,
                    release_id=status.get("release_id"),
                    similarity=status.get("similarity"),
                )

        if _inv_used:
            status["inverted_match_used"] = True

        # Persist a confirmed single back to the artist release cache. A
        # release past the 15-master cap (or a non-master row) carries NO
        # format on the artist-releases endpoint, so its cache row holds an
        # UNKNOWN classification and the single just confirmed here came from
        # the on-demand detail lookup in ``_scan_releases``. Without this
        # write-back the answer died with the process and every scan re-paid
        # the Discogs detail call; the next scan's fast path
        # (``get_artist_single_titles``) reads the row instead.
        # UPDATE-only by contract (``persist_resolved_discogs_single``): a
        # global-search match for an uncached release invents no rows.
        # EP-lead promotions are deliberately NOT persisted — an EP is capped
        # at medium confidence and must not enter the fast path as an exact
        # 0.85 cached hit.
        if (
            status.get("is_single")
            and not status.get("is_ep_lead")
            and status.get("release_id")
        ):
            try:
                from services.popularity.release_cache_service import (
                    persist_resolved_discogs_single,
                )

                persist_resolved_discogs_single(
                    artist=_cache_artist,
                    release_id=str(status["release_id"]),
                    is_promo=bool(status.get("is_promo")),
                )
            except Exception as exc:
                logger.debug(
                    "Discogs single write-back failed",
                    artist=_cache_artist,
                    release_id=status.get("release_id"),
                    error=str(exc),
                )

        if not status.get("error"):
            # TTL-bounded process cache; answers age out on a rescan.
            self._single_cache.set(cache_key, status)

        return status

    def is_single(
        self,
        title: str,
        artist: str,
        album_context: dict[str, Any] | None = None,
    ) -> bool:
        return bool(
            self.get_single_status(title, artist, album_context=album_context).get(
                "is_single"
            )
        )

    # -- official video ---------------------------------------------------

    @staticmethod
    def _is_official_video_for_track(video: dict[str, Any], track_title_lower: str) -> bool:
        video_title = (video.get("title") or "").lower()
        video_desc = (video.get("description") or "").lower()

        official_pattern = re.compile(r"\b(official|promo)\b")
        is_official_or_promo = bool(
            official_pattern.search(video_title) or official_pattern.search(video_desc)
        )

        def _canonical(value: str) -> str:
            return normalize_title_for_lookup(value.replace("'", "").replace("’", ""))

        video_title_cleaned = re.sub(
            r"\s*[\(\[]?(official|music|promo)?\s*(video|music video|mv|hd|4k|lyric video)[\)\]]?\s*$",
            "",
            video_title,
            flags=re.IGNORECASE,
        ).strip()
        if " - " in video_title_cleaned:
            parts = video_title_cleaned.split(" - ", 1)
            if len(parts) == 2:
                video_title_cleaned = parts[1].strip()

        matches_title = _canonical(track_title_lower) == _canonical(video_title_cleaned)

        if not matches_title and video_desc:
            desc_cleaned = re.sub(
                r"\s*[\(\[]?(official|music|promo)?\s*(video|music video|mv|hd|4k|lyric video)[\)\]]?\s*",
                "",
                video_desc,
                flags=re.IGNORECASE,
            ).strip()
            if " - " in desc_cleaned:
                parts = desc_cleaned.split(" - ", 1)
                if len(parts) == 2:
                    desc_cleaned = parts[1].strip()
            matches_title = _canonical(track_title_lower) == _canonical(desc_cleaned)

        return is_official_or_promo and matches_title

    def has_official_video(self, title: str, artist: str) -> bool:
        if not self._usable() or not title or not artist:
            return False

        cache_key = (_artist_cache_key(artist), self._normalize_title(title))

        cached = self._video_cache.get(cache_key)
        if cached is not None:
            logger.debug("Discogs video cache hit", artist=artist, track=title)
            return cached

        matched = False
        lookup_succeeded = False
        try:
            results = (
                self.http.search_database(
                    {"q": f"{artist} {title}", "type": "master", "per_page": 10}
                )
                or []
            )
            for rel in results[:5]:
                if not isinstance(rel, dict):
                    continue
                # Skip master records whose title has nothing to do with the
                # track before paying a detail request for their video list.
                rel_title = str(rel.get("title") or "").strip()
                if rel_title and _discogs_title_similarity(title, rel_title) < MIN_DISCOGS_SIMILARITY:
                    continue
                master_id = rel.get("id")
                if not master_id:
                    continue
                master = self.http.get_master(master_id)
                if not master:
                    continue
                for video in master.get("videos") or []:
                    if isinstance(video, dict) and self._is_official_video_for_track(
                        video, title.lower()
                    ):
                        matched = True
                        break
                if matched:
                    break
            lookup_succeeded = True
        except Exception as exc:
            logger.debug(
                "Official video check failed",
                artist=artist,
                track=title,
                error=str(exc),
            )

        # A failed lookup must not become a permanent negative result.
        if lookup_succeeded:
            self._video_cache.set(cache_key, matched)

        return matched

    # -- misc lookups -----------------------------------------------------

    def get_artist_id(self, artist: str, albums: list[str] | None = None) -> str | None:
        """Resolve an artist to a Discogs id.

        ``albums`` (the library's album titles for this artist) is what lets
        the shared client tell same-named Discogs artists apart: the one whose
        release list contains the albums the library holds wins. Omit it and
        the resolution still prefers an exact name match over the first hit.
        """
        if not self._usable() or not artist:
            return None
        try:
            return self.http.get_artist_id(artist, albums=albums)  # type: ignore[return-value]
        except Exception as exc:
            logger.debug("Artist ID lookup failed", artist=artist, error=str(exc))
        return None

    def get_genres(self, title: str = "", artist: str = "") -> list[str]:
        """Return Discogs genres and styles.

        Either or both of ``title`` and ``artist`` may be supplied. Passing
        only ``artist`` performs an artist-level genre lookup.
        """
        if not self._usable():
            return []

        query = " ".join(part for part in (str(artist or ""), str(title or "")) if part).strip()
        if not query:
            return []

        try:
            results = (
                self.http.search_database(
                    {"q": query, "type": "release", "per_page": 5}
                )
                or []
            )
        except Exception as exc:
            logger.debug(
                "Discogs genre lookup failed",
                artist=artist,
                title=title,
                error=str(exc),
            )
            return []

        genres: list[str] = []
        for r in results:
            if not isinstance(r, dict):
                continue
            for value in list(r.get("genre") or []) + list(r.get("style") or []):
                value = str(value or "").strip()
                if value and value not in genres:
                    genres.append(value)
        return genres

    def get_artist_biography(self, artist: str) -> DiscogsArtistProfile:
        empty: DiscogsArtistProfile = {
            "profile": "",
            "real_name": None,
            "urls": [],
            "images": [],
        }
        if not self._usable() or not artist:
            return empty

        try:
            results = self.http.search_database(
                {"q": artist, "type": "artist", "per_page": 1}
            )
            if not results:
                return empty
            artist_id = results[0].get("id") if isinstance(results[0], dict) else None
            data = self.http.get_artist(artist_id) if artist_id else {}
        except Exception as exc:
            logger.debug("Discogs biography lookup failed", artist=artist, error=str(exc))
            return empty

        if not isinstance(data, dict):
            return empty

        return {
            "profile": clean_discogs_biography(data.get("profile", "")),
            "real_name": data.get("realname"),
            "urls": data.get("urls", []) or [],
            "images": data.get("images", []) or [],
        }

    def get_release_tracks(self, release_id: str) -> list[DiscogsTrack]:
        if not self._usable() or not release_id:
            return []
        try:
            release = self.http.get_release(release_id)
        except Exception as exc:
            logger.debug(
                "Discogs release tracklist lookup failed",
                release_id=release_id,
                error=str(exc),
            )
            return []

        if not isinstance(release, dict):
            return []

        tracks: list[DiscogsTrack] = []
        for track in release.get("tracklist", []) or []:
            if not isinstance(track, dict):
                continue
            track_artist = str(track.get("artist") or "")
            if not track_artist:
                artists = track.get("artists") or []
                if isinstance(artists, list) and artists and isinstance(artists[0], dict):
                    track_artist = str(artists[0].get("name") or "")
            tracks.append(
                {
                    "number": track.get("position", ""),
                    "title": track.get("title", ""),
                    "artist": track_artist,
                    "duration": _parse_discogs_duration(track.get("duration", "")),
                    "isrc": "",
                }
            )
        return tracks


# --- BRIDGE FUNCTIONS --------------------------------------------------------

_SERVICE_REGISTRY: OrderedDict[str, DiscogsService] = OrderedDict()
_LAST_GOOD_TOKEN: str | None = None
_MAX_SERVICE_REGISTRY = 8
_INIT_LOCK = threading.RLock()


def _get_service(token: str) -> DiscogsService:
    """Return a per-token Discogs service.

    A per-token registry prevents an empty or placeholder token from evicting
    a working, cache-warm instance.
    """
    global _LAST_GOOD_TOKEN

    token = str(token or "")
    placeholder = token.strip().lower() in (
        "",
        "your_discogs_token",
        "your_token",
        "placeholder",
    )

    if placeholder:
        with _INIT_LOCK:
            if _LAST_GOOD_TOKEN and _LAST_GOOD_TOKEN in _SERVICE_REGISTRY:
                return _SERVICE_REGISTRY[_LAST_GOOD_TOKEN]

    with _INIT_LOCK:
        service = _SERVICE_REGISTRY.get(token)
        if service is None:
            service = DiscogsService(token=token)
            _SERVICE_REGISTRY[token] = service
            while len(_SERVICE_REGISTRY) > _MAX_SERVICE_REGISTRY:
                oldest = next(iter(_SERVICE_REGISTRY))
                if oldest == _LAST_GOOD_TOKEN:
                    # Never evict the working token; drop the next-oldest.
                    keys = list(_SERVICE_REGISTRY)
                    if len(keys) < 2:
                        break
                    oldest = keys[1]
                _SERVICE_REGISTRY.pop(oldest, None)
        _SERVICE_REGISTRY.move_to_end(token)
        if not placeholder:
            _LAST_GOOD_TOKEN = token
        return service


def _config_token() -> str:
    try:
        from helpers.config_helpers import get_config

        cfg = get_config() or {}
        return str(
            (cfg.get("api_integrations", {}).get("discogs", {}) or {}).get("token", "")
            or ""
        )
    except Exception:
        return ""


def is_discogs_single(
    title: str,
    artist: str,
    token: str = "",
    album_context: dict[str, Any] | None = None,
) -> bool:
    return _get_service(token or _config_token()).is_single(
        title, artist, album_context=album_context
    )


def get_discogs_genres(title: str = "", artist: str = "", token: str = "") -> list[str]:
    """Fetch Discogs genres/styles.

    Callers performing an artist-level lookup should pass ``artist=`` by
    keyword rather than relying on positional order.
    """
    return _get_service(token or _config_token()).get_genres(title=title, artist=artist)


def get_discogs_artist_genres(artist: str, token: str = "") -> list[str]:
    """Convenience wrapper for artist-level genre lookups."""
    return _get_service(token or _config_token()).get_genres(title="", artist=artist)


def get_discogs_artist_biography(artist: str, token: str = "") -> DiscogsArtistProfile:
    return _get_service(token or _config_token()).get_artist_biography(artist)


def has_discogs_video(title: str, artist: str, token: str = "") -> bool:
    return _get_service(token or _config_token()).has_official_video(title, artist)


def lookup_discogs_album(artist: str, album: str) -> dict[str, Any]:
    token = _config_token()
    if not token or token.strip().lower() in (
        "your_discogs_token",
        "your_token",
        "placeholder",
    ):
        return {"success": False, "error": "Discogs token not configured"}
    try:
        clean_album = _sanitize_release_name(album)
        service = _get_service(token)
        results = service.http.search_database(
            {"q": f"{artist} {clean_album}", "type": "release", "per_page": 5}
        )
        return {"success": True, "results": results or []}
    except Exception as exc:
        return {"success": False, "error": str(exc)}

"""Album and track classification helpers for scan/stat eligibility."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

import structlog

from helpers.normalization_service import normalize_title_for_lookup

logger = structlog.get_logger(__name__)

#: Patterns this process has already complained about. A bad
#: ``filters.exclude_title_regex`` is compiled once per title, so an unguarded
#: warning would be one line per track — hundreds of thousands of them. The
#: MESSAGE is what matters, not the count.
_WARNED_BAD_REGEX: set[str] = set()


def warn_once_per_bad_regex(exc: Exception, pattern: str) -> None:
    """Report an unusable title regex ONCE, then stay quiet about it.

    A malformed ``filters.exclude_title_regex`` used to be indistinguishable from
    a working one: the ``re.search`` call was wrapped in a bare
    ``except Exception: pass``, so intro/interlude exclusion silently never
    fired. The only visible symptom was the wrong stats.

    ⚠️ THE FILTER IS NOT DISABLED — IT FALLS BACK TO THE BUILT-IN PATTERN.

    An earlier version of this warning said "exclusion is DISABLED until it is
    fixed", which was true then and is misleading now: the caller degrades to
    ``_INTRO_INTERLUDE_TITLE_RE`` so exclusion keeps working. What the operator
    needs to know is that their VALUE is being ignored, not that the feature is
    off — those are different repair jobs.
    """
    key = str(pattern or "")
    if key in _WARNED_BAD_REGEX:
        return
    _WARNED_BAD_REGEX.add(key)
    logger.warning(
        "filters.exclude_title_regex is not a valid regex — the configured value "
        "is IGNORED and the built-in intro/interlude pattern is used instead",
        pattern=key,
        error=str(exc),
    )
    try:
        from helpers.logging_config import log_unified

        log_unified(
            f"[CLASSIFY] filters.exclude_title_regex is invalid ({exc}) — using "
            f"the built-in intro/interlude pattern instead. Pattern: {key}"
        )
    except Exception:
        pass

COMPILATION_TYPES = {"compilation", "soundtrack", "various artists"}

ALBUM_TYPE_KEYS: tuple[str, ...] = (
    "musicbrainz_album_type",
    "musicbrainz_albumtype",
    "spotify_album_type",
    "album_type",
    "detected_album_type",
    "releasetype",
)


def joined_album_type(row: Any) -> str:
    if not isinstance(row, Mapping):
        return ""
    return " ".join(
        str(row.get(key) or "").strip() for key in ALBUM_TYPE_KEYS
    ).strip()


def joined_album_type_from_rows(rows: Any) -> str:
    seen: dict[str, None] = {}
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        for key in ALBUM_TYPE_KEYS:
            value = str(row.get(key) or "").strip()
            if value:
                seen.setdefault(value, None)
    return " ".join(seen)


LIVE_ALBUM_PATTERNS = [
    r"\(live\)\s*$",
    r"\[live\]\s*$",
    r"-\s*live\s*$",
    r",\s*live\s*$",
    r"\+\s*live\s*$",
    r"\s+live\s*$",
    r"\s+live\s*[\)\]]\s*$",
    r"live\s+at\b",
    r"live\s+in\b",
    r"live\s+from\b",
    r"live\s+session\b",
    r"live\s+recording\b",
    r"live\s+tour\b",
    r"\bconcert\b",
    r"\bin\s+concert\b",
    r"\bunplugged\b",
    r"\bacoustic\b",
    r"\borchestral\b",
]

ALT_TRACK_PATTERNS = [
    r"\blive\b",
    r"\bunplugged\b",
    r"\bacoustic\b",
    r"\borchestral\b",
    r"\bremix\b",
    r"\bdemo\b",
    r"\binstrumental\b",
    r"\bkaraoke\b",
    r"\bjam[- ]along\b",
    r"\balternate\b",
    r"\balt\.\b",
    r"\b(?:single|radio|album)\s+edit\b",
    r"\bfor dogs\b",
    r"\bfür hunde\b",
]


def is_compilation_type(album_type: str) -> bool:
    return any(token in (album_type or "").lower() for token in COMPILATION_TYPES)


def normalize_primary_release_type(album_type: str) -> str:
    value = (album_type or "").lower()

    if "single" in value:
        return "single"
    if "ep" in value:
        return "ep"
    if "album" in value:
        return "album"
    if "compilation" in value:
        return "compilation"

    return value.strip()


def guess_album_type_from_track_count(track_count: int | None) -> str:
    """Provisional ``releasetype`` from a local track count — only a guess.

    A local track count demoted a MusicBrainz EP once (fa34e0b7), so this value
    is only a fallback for ``releasetype``. It must never overwrite the
    authoritative ``musicbrainz_albumtype`` resolved from MusicBrainz.
    """
    try:
        count = int(track_count or 0)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        return ""
    if count <= 2:
        return "single"
    if count <= 6:
        return "ep"
    return "album"


def classify_album_type(album_row: dict[str, Any]) -> str:
    from services.catalog.release_categories import category_for_album_row
    return category_for_album_row(album_row)


def is_live_or_alternate_album(album: str) -> bool:
    album_lower = (album or "").lower()
    if "how to live" in album_lower:
        return False
    return any(re.search(pattern, album or "", re.IGNORECASE) for pattern in LIVE_ALBUM_PATTERNS)


def detect_live_album_type(album: str, album_type_from_field: str = "") -> str:
    field_text = (album_type_from_field or "").lower()
    if field_text:
        if "acoustic" in field_text or "unplugged" in field_text:
            return "acoustic"
        if "live" in field_text:
            return "live"
        if "album" in field_text and "live" not in field_text:
            return ""

    title = album or ""
    title_text = title.lower()
    if "how to live" in title_text:
        return ""

    if "acoustic" in title_text or "unplugged" in title_text:
        return "acoustic"
        
    if is_live_album_enhanced(title):
        return "live"

    return ""


def is_live_or_unplugged_track_title(title: str) -> bool:
    return any(re.search(p, title or "", re.IGNORECASE) for p in [r"\blive\b", r"\bunplugged\b"])


_LIVE_ALTERNATE_TRACK_MARKERS = [
    r"\((?:live|unplugged|acoustic|orchestral|demo|jam[- ]along|alternate)[^)]*\)",
    r"[-–—]\s*(?:live|unplugged|acoustic|orchestral|demo|jam[- ]along|alternate)\s*$",
]


def is_live_or_alternate_track_title(title: str) -> bool:
    return any(
        re.search(pattern, title or "", re.IGNORECASE)
        for pattern in _LIVE_ALTERNATE_TRACK_MARKERS
    )


_INSTRUMENTAL_TITLE_RE = re.compile(r"\binstrumental\b", re.IGNORECASE)


def is_instrumental_track_title(title: str) -> bool:
    return bool(_INSTRUMENTAL_TITLE_RE.search(title or ""))


def is_bonus_track_title(title: str) -> bool:
    return any(re.search(pattern, title or "", re.IGNORECASE) for pattern in ALT_TRACK_PATTERNS)


def should_exclude_track_from_stats(
    title: str,
    album: str = "",
    is_live: int = 0,
    album_context_live: int = 0,
    album_type: str = "",
    duration: float | None = None,
    exclude_below_seconds: float | None = None,
    exclude_title_regex: str | None = None,
) -> bool:
    if is_live or album_context_live:
        return True

    if duration is not None:
        try:
            if exclude_below_seconds is None:
                from services.popularity.popularity_config import (
                    get_exclude_from_median_below_seconds,
                )
                exclude_below_seconds = get_exclude_from_median_below_seconds()
            if float(exclude_below_seconds) > 0 and float(duration) < float(exclude_below_seconds):
                return True
        except Exception:
            pass

    if title:
        try:
            if exclude_title_regex is None:
                from services.popularity.popularity_config import (
                    get_exclude_title_regex,
                )
                exclude_title_regex = get_exclude_title_regex()
            if exclude_title_regex:
                if re.search(exclude_title_regex, title, re.IGNORECASE):
                    return True
        except re.error as exc:
            # ⚠️ A BROKEN PATTERN MUST NOT DISABLE THE FILTER FOR EVER.
            #
            # The reported config compiled to
            #   (?i)(^intro$|\x08intro$|interlude|\[intro\]|\(intro\|[untitled]))
            # — corrupted twice: ``\b`` (word boundary) had become a literal
            # ``\x08`` BACKSPACE byte, and a ``)`` was unbalanced. ``re.search``
            # then raised on EVERY title, so intro/interlude exclusion never ran.
            #
            # Only warning was not enough: the effect of the user's broken value
            # was that spoken-word intros kept cratering the album median, with
            # nothing visible except wrong statistics. Falling back to the
            # BUILT-IN pattern keeps the filter working while still reporting the
            # mistake — a bad value degrades to the default, it does not switch
            # the feature off.
            warn_once_per_bad_regex(exc, exclude_title_regex)
            try:
                from services.popularity.popularity_config import (
                    _INTRO_INTERLUDE_TITLE_RE,
                )

                if re.search(_INTRO_INTERLUDE_TITLE_RE, title, re.IGNORECASE):
                    return True
            except Exception:
                pass
        except Exception:
            pass

    if not (album_type or "").strip():
        if is_live_or_alternate_album(album):
            return True

    return any(re.search(pattern, title or "", re.IGNORECASE) for pattern in ALT_TRACK_PATTERNS)


_TRAILING_ALTERNATE_PHRASES = (
    r"\s*[-–—]\s*(?:live|acoustic|unplugged|demo|instrumental|orchestral|remix|karaoke|alternate)\s*$",
    r"\s+(?:live|acoustic|unplugged|demo|instrumental|orchestral|karaoke)\s*$",
    r"\s+for\s+dogs\s*$",
    r"\s+für\s+hunde\s*$",
)


def alternate_take_group_key(title: str) -> str:
    stripped = str(title or "")
    for pattern in _TRAILING_ALTERNATE_PHRASES:
        stripped = re.sub(pattern, "", stripped, flags=re.IGNORECASE)
    key = normalize_title_for_lookup(stripped)
    return key or normalize_title_for_lookup(title)


def is_alternate_or_bonus_title(title: str) -> bool:
    return bool(
        is_bonus_track_title(title)
        or is_live_or_alternate_track_title(title)
        or is_instrumental_track_title(title)
    )


def detect_alternate_takes(tracks: list[Any]) -> dict[str, list[Any]]:
    groups: dict[str, list[Any]] = defaultdict(list)

    for track in tracks or []:
        title = track.get("title") if isinstance(track, dict) else str(track)
        groups[alternate_take_group_key(title)].append(track)

    grouped: dict[str, list[Any]] = {}
    for key, variants in groups.items():
        if len(variants) < 2:
            continue
        variants.sort(key=lambda t: is_alternate_or_bonus_title(
            t.get("title") if isinstance(t, dict) else str(t)
        ))
        grouped[key] = variants
    return grouped


_VA_ALBUM_ARTIST_NAMES = frozenset(
    {
        "various artists", "various artists -", "various",
        "va", "v/a", "compilation", "soundtrack",
    }
)


def classify_compilation_category(
    artist: str,
    album: str,
    tracks: list[Any],
    album_artist: str | None = None,
    spotify_album_type: str | None = None,
    musicbrainz_album_type: str | None = None,
    type_text: str | None = None,
) -> str:
    joined = (
        type_text
        if type_text is not None
        else " ".join(
            filter(None, (spotify_album_type or "", musicbrainz_album_type or ""))
        )
    )
    type_text_lower = joined.lower()
    is_compilation_type_tag = any(
        token in type_text_lower for token in COMPILATION_TYPES
    )

    if (album_artist or "").strip().lower() in _VA_ALBUM_ARTIST_NAMES:
        return "va"

    artists = {
        str(t.get("artist", "")).strip().lower()
        for t in tracks or []
        if isinstance(t, dict) and t.get("artist")
    }
    if len(artists) >= 4 and (artist or "").lower() not in artists:
        return "va"

    # ⭐⭐ COMPILATION COMES ONLY FROM REAL TYPE DATA.
    #
    # ``detect_greatest_hits_album`` is a bare substring match on the album
    # TITLE ("greatest hits", "best of", "anthology", "collection", "singles"),
    # so it fires on real STUDIO albums whose names merely contain a token:
    #
    #     "Best of Both Worlds"   matched "best of"
    #     "The Best of Me"        matched "best of"
    #     "Collection"            matched "collection"
    #     "ANThology"             matched "anthology"   (Alien Ant Farm)
    #
    # It is no longer used here AT ALL. Two reasons:
    #
    #   1. When MusicBrainz HAS classified the release, a name guess is strictly
    #      worse — MB models compilation as a secondary TYPE on the release
    #      group, set by editors with the whole release in front of them.
    #   2. When MusicBrainz has NO data, guessing from the name is what produced
    #      the false positives above. An unenriched album is now simply not
    #      classified: it is not evidence that it IS one.
    #
    # So a type tag is the only input. See ``detect_greatest_hits_album``'s own
    # docstring — it survives as an INFORMATIONAL flag (``is_greatest_hits``)
    # and as corroboration for an MB answer that already exists, but it no
    # longer classifies anything on its own.
    if is_compilation_type_tag:
        return "single_artist"

    return ""


def detect_compilation_album(
    artist: str,
    album: str,
    tracks: list[Any],
    album_artist: str | None = None,
    spotify_album_type: str | None = None,
) -> bool:
    return (
        classify_compilation_category(
            artist=artist,
            album=album,
            tracks=tracks,
            album_artist=album_artist,
            spotify_album_type=spotify_album_type,
        )
        != ""
    )


_GREATEST_HITS_TOKENS = (
    "greatest hits", "best of", "anthology", "collection", "singles",
)

_GREATEST_HITS_TITLE_RE = re.compile(r"^\s*(?:the\s+)?hits\s*(?:[([].*)?$")


def detect_greatest_hits_album(album: str, artist: str) -> bool:
    """True when an album NAME reads like a greatest-hits record.

    ⚠️⚠️ INFORMATIONAL ONLY. THIS MUST NOT CLASSIFY AN ALBUM AS A COMPILATION.

    It is a bare substring match over
    ``("greatest hits", "best of", "anthology", "collection", "singles")`` plus
    an anchored "Hits", so it fires on real STUDIO albums whose names merely
    contain a token:

        "Best of Both Worlds"    (matched "best of")
        "The Best of Me"         (matched "best of")
        "Collection"
        "ANThology"              (Alien Ant Farm — the reported case)

    Compilation now comes ONLY from a real MusicBrainz/Spotify type tag; see
    ``classify_compilation_category``. Every former CLASSIFIER call site was
    removed on request:

        "I'm happy to remove the manual lookup and ignore compilation with no
         musicbrainz data."

    What remains legitimate, and why the function is still here:

      * an INFORMATIONAL flag (``is_greatest_hits`` in the scan context) that
        nothing consults for rating;
      * corroboration for a MusicBrainz answer that ALREADY exists — it can
        confirm an MB type, never create one.

    Do not reintroduce a caller that uses this as the sole reason to treat an
    album as a compilation. If a genuine greatest-hits record is unmarked, the
    fix is to enrich it, not to guess from its name.
    """
    text = (album or "").lower()

    if any(token in text for token in _GREATEST_HITS_TOKENS):
        return True
    return bool(_GREATEST_HITS_TITLE_RE.match(text))


_CHRISTMAS_PATTERNS = [
    r"\bchristmas\b", r"\bxmas\b", r"\bx-mas\b", r"\bholiday",
    r"\bnoel\b", r"\bsanta\b", r"\bsleigh\b", r"\bjingle\b",
    r"\bsilent night\b", r"\bholy night\b", r"\bwinter wonderland\b",
    r"\bwhite christmas\b", r"\bjingle bells\b", r"\blast christmas\b",
    r"\byule\b", r"\byuletide\b", r"\badvent\b",
]


def detect_christmas_song(track_title: str, album_title: str) -> bool:
    combined = f"{track_title or ''} {album_title or ''}".lower()
    return any(re.search(pattern, combined) for pattern in _CHRISTMAS_PATTERNS)


CHRISTMAS_GENRE_TOKENS = frozenset({
    "christmas", "xmas", "x mas", "x-mas", "holiday", "holidays",
    "noel", "yule", "yuletide", "advent", "hanukkah", "chanukah",
})


def iter_genre_tokens(genres: Any) -> list[str]:
    if not genres:
        return []

    tokens: list[str] = []
    if isinstance(genres, (list, tuple, set)):
        tokens = [str(g) for g in genres]
    else:
        raw = str(genres).strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    tokens = [str(g) for g in parsed]
            except Exception:
                tokens = []
        if not tokens:
            tokens = [g for g in re.split(r"[,;/\\|]+", raw) if g]

    # ⚠️ SPLIT A COMPOSITE ENTRY THE SAME WAY THE REST OF THE APP DOES.
    #
    # A LIST entry (or a parsed-JSON entry) was passed through verbatim, so a tag
    # stored as ONE genre value — "Emo / Screamo", "Metalcore / Post-Hardcore",
    # "Crust Punk" — stayed a single token, matched no vocabulary entry, and
    # ``deciding_family`` answered "" (no main genre at all). Only the raw-STRING
    # branch split on those delimiters, and it did so BLINDLY, which is the
    # opposite error: ``death/doom``, ``drum & bass`` and ``r&b`` are real single
    # genres that a blind split destroys.
    #
    # ``split_genre_value`` already encodes the rule that resolves both: safe
    # separators always split, while ``/`` and ``&`` are applied ONLY to a part
    # the vocabulary does not recognise whole. Reusing it means this tokenizer and
    # the artist-side one cannot disagree.
    try:
        from services.enrichment.genre_normalization import split_genre_value

        expanded: list[str] = []
        for token in tokens:
            parts = split_genre_value(token)
            expanded.extend(parts or [token])
        tokens = expanded
    except Exception:
        # A normaliser failure must not lose the genres outright.
        pass

    out: list[str] = []
    for token in tokens:
        # ⚠️ THIS USED TO BE A THIRD, PRIVATE NORMALISER —
        # ``re.sub(r"[^\w\s-]", "", ...)`` — which DELETED punctuation just like
        # the old ``normalize_token`` did. "R&B" became ``rb`` here while
        # ``Vocabulary.classify`` (using ``normalize_token``) resolved it to
        # ``r_and_b``, so ``deciding_family`` reported a genre it knew perfectly
        # well as UNKNOWN. ``classify_main_genre(["R&B"])`` then returned None and
        # the config normaliser fell back to the raw id ``r_b``.
        #
        # ⭐ ONE NORMALISER, USED EVERYWHERE: whatever ``classify`` can resolve,
        # this must hand it in the same form.
        from services.enrichment.genre_vocabulary import normalize_token

        norm = normalize_token(token)
        if norm:
            out.append(norm)
    return out


METAL_GENRE_SUBSTRING = "metal"
METAL_GENRE_FAMILY = "metal"


def genre_tokens_contain(genres: Any, needle: str) -> bool:
    wanted = re.sub(r"[^\w\s-]", "", str(needle or "").strip().lower()).strip()
    if not wanted:
        return False
    return any(wanted in token for token in iter_genre_tokens(genres))


def is_metal_genre(genres: Any) -> bool:
    return genre_tokens_contain(genres, METAL_GENRE_SUBSTRING)


def is_christmas_genre(genres: Any) -> bool:
    return any(token in CHRISTMAS_GENRE_TOKENS for token in iter_genre_tokens(genres))


def is_christmas_track(
    *,
    title: str = "",
    album: str = "",
    genres: Any = None,
) -> bool:
    if detect_christmas_song(title, album):
        return True
    return is_christmas_genre(genres)


_LIVE_ALBUM_ENHANCED_PATTERNS = [
    r"\(live\)\s*$",
    r"\[live\]\s*$",
    r"-\s*live\s*$",
    r",\s*live\s*$",
    r"\+\s*live\s*$",
    r"\s+live\s*$",
    r"\s+live\s*[\)\]]\s*$",
    r"live\s+at\b",
    r"live\s+in\b",
    r"live\s+from\b",
    r"live\s+session",
    r"live\s+recording",
    r"live\s+tour\b",
    r"\bin\s+concert\b",
]


def is_live_album_enhanced(album_title: str) -> bool:
    if not album_title:
        return False
    text = album_title.lower()
    if "how to live" in text:
        return False
    return any(re.search(pattern, text) for pattern in _LIVE_ALBUM_ENHANCED_PATTERNS)

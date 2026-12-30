"""Genre Aggregation and Normalization Service

This module handles genre collection, normalization, and aggregation from multiple
music metadata sources (MusicBrainz, Discogs, AudioDB, Last.fm, ListenBrainz, Spotify, Navidrome).

Key Responsibilities:
    - Genre name normalization and synonym resolution
    - Conflict detection and removal (e.g., "electronic" vs "punk")
    - Weighted aggregation from multiple sources
    - Top-N genre selection based on source authority and cross-source agreement
    - Dynamic 3rd genre inclusion for strong consensus
    - Rank-decay voting to penalize low-frequency meme tags
    - Native JSONB/string compatibility with robust scalar and delimiter parsing
    - Preservation of filter-friendly tags (Live, Christmas, Acoustic, etc.)
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections import OrderedDict, defaultdict
from typing import Any, Iterable

import structlog
from sqlalchemy import text

from db.engine import db_session
from helpers.config_helpers import get_genre_synonyms, get_genre_weights

from services.enrichment.genre_sources import (
    GENRE_EVIDENCE_COLUMNS,
    GENRE_EVIDENCE_SOURCES,
    with_manual,
)
from services.enrichment.genre_gates import family_change_rejection

logger = structlog.get_logger(__name__)


def _genre_track_limit() -> int:
    """How many MUSICAL genres to write onto one track (default 3).

    Read through ``helpers.config_helpers.get_genre_track_limit`` so the number
    lives in ``config.yaml`` rather than in three call sites. FAILS OPEN to 3:
    a config problem must not silently narrow every track to one genre.
    """
    try:
        from helpers.config_helpers import get_genre_track_limit

        return int(get_genre_track_limit())
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("Genre track limit unreadable — using 3", error=str(exc))
        return 3

logging.getLogger(__name__).setLevel(logging.DEBUG)

# NOTE: these module-level snapshots are kept only as a last-resort fallback
# for `_source_weight()` / `_genre_synonyms()` below, in case `get_config()`
# itself throws (e.g. during early startup). They are NOT the source of
# truth during normal operation - both weights and synonyms are re-read from
# live config on every call so that a hot config reload (see
# `_reload_config_before_scan()` in the scan pipeline entrypoint) takes
# effect on the next scan without requiring a process restart.
GENRE_WEIGHTS = get_genre_weights()
GENRE_SYNONYMS = get_genre_synonyms()

_BUILTIN_SYNONYMS: dict[str, str] = {
    "goth rock": "gothic rock",
    "goth metal": "gothic metal",
    "prog rock": "progressive rock",
    "prog metal": "progressive metal",
    "alt rock": "alternative rock",
    "alt metal": "alternative metal",
    "hip hop": "hip-hop",
    "folk": "folk rock",
    "traditional folk": "folk rock",
    "folk music": "folk rock",
    # Punk Rock and Punk are ONE genre. Hardcore Punk and Hardcore are NOT — they
    # are different genres in different families (Hardcore Punk is punk, Hardcore
    # is metal), so they must keep separate spellings here.
    "punk rock": "punk",
    "punk-rock": "punk",
}

_CHRISTMAS_KEYWORDS = [
    "christmas", "xmas", "yuletide", "jingle bells", "silent night",
    "deck the halls", "winter wonderland", "feliz navidad",
    "rudolph", "santa claus", "sleigh bells", "noel", "hanukkah",
]

_SPECIFIC_TO_GENERIC: dict[str, list[str]] = {
    "metalcore": ["metal", "heavy metal", "hardcore"],
    "deathcore": ["metal", "heavy metal", "hardcore", "death metal"],
    "post-punk": ["punk", "rock"],
    "hardcore punk": ["punk"],
    # Hardcore is a METAL genre here, not a spelling of Hardcore Punk.
    "hardcore": ["metal", "heavy metal"],
    "electronic rock": ["electronic", "rock"],
    "indie rock": ["rock", "alternative"],
    "alternative rock": ["rock", "alternative"],
    # A track keeps ONE "Alternative *" genre. Alternative Metal is the more
    # specific identity; keeping its Alternative Rock ancestor spends a slot on
    # a broader statement (reported as "Alternative Rock, Alternative Metal").
    "alternative metal": ["alternative rock"],
}

_GENERIC_ROOTS: dict[str, frozenset[str]] = {
    "metal": frozenset({"metal", "heavy metal"}),
    "folk": frozenset({"folk", "traditional folk", "folk music"}),
    "rock": frozenset({"rock", "rock music", "rock & roll"}),
    "punk": frozenset({"punk"}),
    "goth": frozenset({"goth"}),
    "gothic": frozenset({"gothic"}),
    "industrial": frozenset({"industrial", "industrial music"}),
}
_GENERIC_ROOT_PATTERNS: dict[str, re.Pattern[str]] = {
    root: re.compile(rf"\b{re.escape(root)}\b") for root in _GENERIC_ROOTS
}

#: The ONE token the whole holiday family collapses to.
#:
#: Christmas, Xmas, Noel, Yule, Advent, Hanukkah, Chanukah and Holiday all mean
#: the SAME thing to this pipeline — seasonal music, one playlist bucket — so
#: they merge to a single token instead of competing for genre slots. Without
#: this, an album tagged "Christmas" on one track and "Holiday" on another
#: produced two near-duplicate pools and two chips for one idea.
#:
#: "Holiday" is the umbrella deliberately: it covers Christmas AND the other
#: winter holidays. Calling the merged token "Christmas" would label a Hanukkah
#: track as Christmas.
HOLIDAY_CANONICAL_TOKEN = "Holiday"

#: Every spelling the family arrives under (lower-case, as stored).
#:
#: Matches ``album_classification_service.CHRISTMAS_GENRE_TOKENS`` — the two
#: live in different modules but must agree, so a change to one needs the other.
HOLIDAY_FAMILY_ALIASES: frozenset[str] = frozenset({
    "christmas", "xmas", "x mas", "x-mas", "holiday", "holidays",
    "noel", "yule", "yuletide", "advent", "hanukkah", "chanukah",
})

# Tags that are stripped from the main "genre" voting pool,
# but safely appended at the end of the list for playlist filtering
_FILTER_TAGS: frozenset[str] = frozenset({
    "live", "acoustic", "unplugged", "remix", "remixed",
    "remaster", "remastered", "instrumental", "cover",
    "comedy", "orchestral", "symphonic", "soundtrack",
    "christmas", "holiday",
    # Mastering / edition words. These are VERSION attributes, not musical
    # genres: intercepting them keeps them out of the voting pool, and
    # ``_VERSION_ONLY_FINAL_TAGS`` keeps them out of Final Genres entirely.
    "demo", "mono", "stereo", "deluxe", "deluxe edition",
    "radio edit", "edit", "album version", "single version",
    "explicit", "clean",
})

#: Filter tags that describe the FILE/EDITION rather than the music. They stay
#: intercepted (so they can never win a genre vote) but are never appended to
#: the final list — the audit found "Remaster" stored as a Final Genre. Cover is
#: deliberately NOT here: it drives the cover playlists and is a relationship.
_VERSION_ONLY_FINAL_TAGS: frozenset[str] = frozenset({
    "remaster", "remastered", "demo", "mono", "stereo", "deluxe",
    "deluxe edition", "radio edit", "edit", "album version",
    "single version", "explicit", "clean", "instrumental",
})

#: Canonical display mapping for intercepted filter tags so variants like
#: "remixed" / "remix" or "remastered" / "remaster" resolve deterministically.
_CANONICAL_FILTER_DISPLAY: dict[str, str] = {
    "live": "Live",
    "acoustic": "Acoustic",
    "unplugged": "Unplugged",
    "remix": "Remix",
    "remixed": "Remix",
    "remaster": "Remaster",
    "remastered": "Remaster",
    "instrumental": "Instrumental",
    "cover": "Cover",
    "comedy": "Comedy",
    "orchestral": "Orchestral",
    "symphonic": "Symphonic",
    "soundtrack": "Soundtrack",
    "christmas": "Christmas",
    "holiday": HOLIDAY_CANONICAL_TOKEN,
    "demo": "Demo",
    "mono": "Mono",
    "stereo": "Stereo",
    "deluxe": "Deluxe Edition",
    "deluxe edition": "Deluxe Edition",
    "radio edit": "Radio Edit",
    "edit": "Edit",
    "album version": "Album Version",
    "single version": "Single Version",
    "explicit": "Explicit",
    "clean": "Clean",
}

#: Subset of ``_FILTER_TAGS`` that describe ONE TRACK's performance
#: (a cover, a live take, an acoustic arrangement, a remaster…). They may be
#: appended to the track whose own title/sources justify them, but must NEVER
#: be spread to every track of an album by an album-level blend — that is the
#: reported "track genres saved to album / Cover on non-cover songs".
#: The Christmas family stays album-valid: a Christmas album IS an album
#: property and the playlist builder depends on the tag surviving.
_TRACK_AFFILIATION_FILTER_TAGS: frozenset[str] = frozenset(
    _FILTER_TAGS - frozenset({"christmas", "holiday"})
)

#: Which ``is_*`` column owns each track-affiliation marker.
#:
#: ⭐ THE FLAG IS THE AUTHORITATIVE STORE, NOT THE GENRE LIST. The vocabulary's
#: ``attributes`` block says these are "never genre slots… is_* booleans on the
#: tracks table remain the authoritative store", so a marker is kept in
#: ``genres`` only when its own flag is set on THAT row.
#:
#: ⚠️ REPORTED: "Live, Acoustic and Cover stored as genres". They were appended
#: from title/source heuristics with NO reference to the flags, so a row could
#: carry a "Cover" genre with is_cover = 0. ``_FILTER_TAGS`` cannot be deleted
#: outright: the Covers and Acoustic playlists and the album blend still read the
#: markers, and Christmas/Soundtrack/Comedy are genuine markers. The mapping makes
#: the marker AGREE with the flag instead.
_MARKER_FLAG_COLUMNS: dict[str, str] = {
    "live": "is_live",
    "acoustic": "is_acoustic",
    "unplugged": "is_acoustic",
    "cover": "is_cover",
    "remix": "is_remix",
    "remixed": "is_remix",
}


def marker_flag_allows(marker: str, row: dict[str, Any] | None) -> bool:
    """True when *marker* may be written into this row's ``genres``.

    A marker with no owning flag (Christmas, Soundtrack, Comedy, Remaster,
    Instrumental, Orchestral, Symphonic) is always allowed — those are vocabulary
    ``slot: "marker"`` genres or album properties, not per-recording affiliations.

    ⚠️ A MISSING KEY FAILS OPEN. Callers pass different row shapes (a playlist row
    from ``_CURATED_ROWS_SQL``, a pending ``update_payload``); treating an absent
    column as False would silently delete a legitimate Live tag. Only an explicit
    falsey value suppresses the marker.
    """
    column = _MARKER_FLAG_COLUMNS.get(str(marker or "").strip().lower())
    if not column or row is None:
        return True
    if column not in row:
        return True
    value = row.get(column)
    if isinstance(value, str):
        return value.strip().casefold() in ("1", "true", "t", "yes")
    return bool(value)


def is_holiday_family_token(value: Any) -> bool:
    """True when ``value`` is any spelling of the holiday family."""
    return str(value or "").strip().lower() in HOLIDAY_FAMILY_ALIASES


def canonical_holiday_token(value: Any) -> str:
    """The family's single token for ``value``, or ``""`` when not holiday."""
    return HOLIDAY_CANONICAL_TOKEN if is_holiday_family_token(value) else ""


def merge_holiday_tokens(genres: list[str]) -> list[str]:
    """Collapse every holiday spelling to ONE token, keeping its position.

    Order is preserved: the family name takes the slot of the FIRST spelling
    seen, so a holiday marker that was appended last stays last and the
    playlist builder's genre window is unaffected.
    """
    merged: list[str] = []
    seen_holiday = False
    for genre in genres or []:
        if is_holiday_family_token(genre):
            if seen_holiday:
                continue
            seen_holiday = True
            merged.append(HOLIDAY_CANONICAL_TOKEN)
            continue
        merged.append(genre)
    return merged


def is_track_affiliation_tag(value: Any) -> bool:
    """True when ``value`` is a per-TRACK affiliation marker (Cover/Live/…).

    These describe ONE recording's performance, never the album. The
    holiday family is deliberately NOT one of them: a seasonal album IS an
    album property and the playlist builder relies on the tag surviving.

    ⚠️ Because the family is exempt here, it needs its OWN guard against
    spreading from one track to an album — see ``album_is_holiday_album``.
    """
    cleaned = _strip_admin_genre_markers(str(value or "").strip().lower())
    return cleaned in _TRACK_AFFILIATION_FILTER_TAGS


def is_propagatable_genre(value: Any) -> bool:
    """True when an ALBUM-level genre may be INHERITED by a track that has none.

    ⭐⭐ ONLY MUSICAL GENRES PROPAGATE.

    Two families must not spread from an album to its tracks:

    * the per-track affiliation markers (Cover/Live/Acoustic/Remix/Remaster/
      Instrumental/…) — they describe ONE recording's performance;
    * the Christmas/Holiday family — it describes the ALBUM's OCCASION, and a
      plain track on a Christmas compilation is not itself a Christmas track.

    Both used to reach every track of an album that had one cover or one
    holiday record, because the album's genre list is a FILL for a track with
    no genre evidence of its own. The reported symptom: "Holiday, Christmas,
    Cover shouldn't automatically assign to all tracks if the track doesn't
    have any genres. Only musical genres should propagate to all tracks."

    ⭐ The CHRISTMAS EXEMPTION in ``_TRACK_AFFILIATION_FILTER_TAGS`` is
    about the ALBUM's own genre list (the album IS a Christmas album, and the
    genre-playlist builder reads it from there). This rule is about a TRACK
    INHERITING that list, which is a different question — so the two do not
    conflict.
    """
    if is_track_affiliation_tag(value) or is_holiday_family_token(value):
        return False
    return not is_admin_genre(value)


def strip_track_affiliation_tags(values: Any) -> list[str]:
    """Drop every per-TRACK affiliation marker from a list of genre names.

    Used wherever an ALBUM-level (or artist-level) genre list is assembled
    from per-track sources: an affiliation belongs to the track that earned
    it, and spreading it to siblings is the reported "albums are still
    assigning the cover genre to non cover tracks".

    The input may be a list of names or any of the delimited/JSON shapes the
    genre columns use; the output is a list of plain names with the markers
    removed (case-insensitively) and order preserved.
    """
    names: list[str] = []
    for raw in _parse_genre_input(values) or []:
        if isinstance(raw, dict):
            raw = raw.get("name") or ""
        name = str(raw or "").strip()
        if not name or is_track_affiliation_tag(name):
            continue
        names.append(name)
    return names


_ADMIN_GENRE_WORDS: frozenset[str] = frozenset({
    "covers", "tribute", "tributes", "tribute band",
    "live album", "live recordings", "rework", "reworked",
    "mashup", "mashups", "demo", "demos", "mixtape", "mixtapes",
    "soundtracks", "score", "scores", "original soundtrack",
    "karaoke", "instrumentals", "bootleg", "bootlegs",
    "unofficial", "promo", "promos", "sampler",
    # ⭐ DISCOGS FORMAT CATEGORIES ARE NOT GENRES — DROP THEM ENTIRELY.
    #
    # Discogs returns these in its top-level ``genres`` field, so they arrive
    # through exactly the same path as a real genre. "Stage & Screen" was
    # additionally an ALIAS of Musical Theatre in the vocabulary (removed), so
    # Stray Kids' Japanese releases came out tagged "K-Pop; Musical Theatre".
    #
    # ⚠️ NOT added to ``_FILTER_TAGS``: a member of that set is excluded from
    # voting but APPENDED to the final list as a playlist marker (Live, Cover,
    # Acoustic…). A format category must not survive as a marker either, so it
    # belongs here — ``is_admin_genre`` drops it with no append.
    "stage & screen", "stage and screen", "stage screen",
    "stage & screen music",
})


#: Markers that must NEVER become a genre playlist of their own.
#:
#: ⚠️ DELIBERATELY NARROWER THAN ``_TRACK_AFFILIATION_FILTER_TAGS``. That set is
#: derived from ``_FILTER_TAGS`` and therefore also contains
#: Comedy / Orchestral / Symphonic / Soundtrack — values that are real enough to
#: be worth a playlist of their own, and which existing libraries may already
#: have pools for. Only the markers that describe a PERFORMANCE (a live take, a
#: cover, a remaster, a remix, an instrumental) are excluded from pooling, plus
#: the holiday family, which the playlist builder places with its own logic.
_PLAYLIST_POOL_EXCLUDED: tuple[str, ...] = (
    "live", "acoustic", "unplugged", "cover",
    "remix", "remixed", "remaster", "remastered", "instrumental",
)


def _marker_append_limit() -> int | None:
    """How many performance/seasonal markers may be appended. ``None`` = no cap.

    Reads ``genres.selection.candidate_clamp.markers`` (flat ``markers`` also
    accepted) and defaults to 2, so a track cannot carry an endless marker tail.
    """
    try:
        from helpers.config_helpers import get_genre_selection_config

        raw = get_genre_selection_config() or {}
        block = raw.get("candidate_clamp")
        value = (
            block.get("markers")
            if isinstance(block, dict) and "markers" in block
            else raw.get("markers", 2)
        )
        return None if value is None else max(0, int(value))
    except Exception:
        return 2


def is_playlist_pool_genre(value: Any) -> bool:
    """May ``value`` name a genre PLAYLIST?

    False for performance markers (Cover/Live/Acoustic/Remix/Remaster/
    Instrumental), for the Christmas/Holiday family — those are appended to
    a track's genre list as extras, never used as a pooling key of their own —
    and for vocabulary-classified moods / geographies / content / junk tags.
    The seasonal playlists are built from ``is_christmas_track`` instead, so a
    Christmas mix still exists without a "Christmas" pool.
    """
    raw_cleaned = _strip_admin_genre_markers(str(value or "").strip())
    cleaned = raw_cleaned.lower()
    if not cleaned:
        return False
    # Chart positions, languages/countries, decade markers, debug flags and
    # junk descriptors are NOT genres — never let one name a playlist.
    try:
        from services.enrichment.genre_normalization import (
            is_noise_genre,
            is_non_genre_value,
        )

        if is_noise_genre(raw_cleaned) or is_non_genre_value(raw_cleaned):
            return False
    except Exception:
        pass
    try:
        if is_junk_genre(raw_cleaned):
            return False
    except Exception:
        pass
    if cleaned in _PLAYLIST_POOL_EXCLUDED:
        return False
    return not is_holiday_family_token(cleaned)


#: A track carrying more genres than this cannot be trusted to name a playlist.
#:
#: ⭐ REPORTED: "a small number of compilation tracks have clearly inherited an
#: aggregated genre set from Various Artists … 40 to 66 resolved genres, covering
#: unrelated styles such as Alternative Rock, Heavy Metal, House, Folk, Hip-Hop,
#: Soul and Techno simultaneously."
#:
#: The album-level overwrite that caused this was fixed in 968c10d1 (2026-09-28),
#: so those rows are STALE — written before the fix and never re-scanned. The
#: selector caps at ``max_genres`` (4 by default), so nothing new can reach this
#: many. This ceiling is therefore a detector as much as a guard: it keeps such a
#: row from claiming a slot in every genre playlist at once, and the clamp is
#: logged so the stale rows are findable rather than silently tolerated.
MAX_POOL_GENRES = 8


def playlist_pool_genres(
    values: Any, limit: int | None = None, *, scores: dict[str, Any] | None = None
) -> list[str]:
    """The genres a track POOLS BY for genre playlists.

    ⭐⭐ THIS IS THE FIX FOR "IT WAS REMOVED FROM THE TRACK BUT IT IS STILL ON
    THE PLAYLIST". The pool must be built from the track's FINAL ``genres``
    value — the three applied musical genres plus any extras — and NOT from the
    per-provider source columns. Last.fm / MusicBrainz / Discogs keep whatever
    they originally returned, so a genre removed from the track's metadata (by
    the selection engine, a manual correction, or a re-scan) survives forever
    in those columns and keeps the track in a playlist Navidrome says it is not
    in. One value, one answer.

    Performance markers are dropped so Cover/Live/Acoustic/Remaster never
    consume a slot or name a playlist; the holiday family is dropped for the
    same reason and placed by the seasonal branch instead.

    ``limit=None`` keeps every musical genre, up to :data:`MAX_POOL_GENRES`.

    ``scores`` (optional) maps a genre to its evidence score. When the stored
    list exceeds the ceiling, the survivors are chosen by SCORE, not by input
    order — a stale album-level blend is then trimmed to the best-supported
    genres rather than whichever happened to be written first.
    """
    out: list[str] = []
    seen: set[str] = set()
    # ONE canonical authority. The pool name must match what the rest of the app
    # considers the genre: canonical spelling (``Pîwer Metal`` → ``Power Metal``),
    # mojibake repaired, and noise (charts/languages/decades) dropped. Without
    # this, junk tags like "offizielle charts" and "deutsch" named playlists and
    # "Neue Deutsche HÃ¤rte" survived as its own bucket.
    try:
        from services.enrichment.genre_normalization import canonicalize_genre
    except Exception:  # pragma: no cover - defensive
        canonicalize_genre = None  # type: ignore[assignment]
    for raw in _parse_genre_input(values) or []:
        if isinstance(raw, dict):
            raw = raw.get("name") or ""
        text = str(raw or "").strip()
        if canonicalize_genre is not None:
            text = canonicalize_genre(text)
        name = str(text or "").strip()
        if not name or not is_playlist_pool_genre(name):
            continue
        try:
            if is_junk_genre(name):
                continue
        except Exception:
            pass
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
        if limit is not None and len(out) >= max(1, int(limit)):
            break

    # ⚠️ THE CEILING APPLIES EVEN WHEN THE CALLER ASKED FOR NO LIMIT. A caller
    # passing ``limit=None`` means "all the musical genres", which is correct
    # for a normal track (1-4). It is not correct for a row holding an
    # aggregated compilation blend, and honouring it there is how one track
    # ends up in eight unrelated playlists.
    if len(out) > MAX_POOL_GENRES:
        dropped = out[MAX_POOL_GENRES:]
        if isinstance(scores, dict) and scores:
            def _score(name: str) -> float:
                try:
                    value = scores.get(name)
                    if value is None:
                        value = scores.get(str(name).casefold(), 0.0)
                    return float(value or 0.0)
                except (TypeError, ValueError):
                    return 0.0

            ranked = sorted(out, key=_score, reverse=True)
            out = ranked[:MAX_POOL_GENRES]
            dropped = ranked[MAX_POOL_GENRES:]
        else:
            # ⚠️ NO INPUT-ORDER CLAMP. "Whichever was written first" is how a
            # stale album-level blend kept moods (Action, Energetic, Dark,
            # Corporate, female vocalists) and dropped Melodic Death Metal,
            # Metalcore and Viking Metal. Order is not evidence, so rank on
            # SPECIFICITY (more words = more specific) and then lexically.
            ranked = sorted(
                out, key=lambda name: (-len(str(name).split()), str(name).casefold())
            )
            out = ranked[:MAX_POOL_GENRES]
            dropped = ranked[MAX_POOL_GENRES:]
        _log_pool_clamp(len(out) + len(dropped), dropped, scored=bool(scores))
    return out


#: Ancestry-aware membership may add parent genres on top of the direct pool.
#: The direct pool keeps its own ceiling; this larger cap only bounds a stale
#: row (the historical 40-66 genre blend) from claiming every playlist.
MAX_MEMBERSHIP_GENRES = 16


def playlist_membership_genres(
    values: Any,
    limit: int | None = None,
    *,
    scores: dict[str, Any] | None = None,
    include_ancestors: bool = True,
    include_roots: bool = False,
) -> list[str]:
    """Playlist-membership genres: the direct pool PLUS its vocabulary ancestors.

    ⭐ A TRACK WITH ``Symphonic Power Metal`` BELONGS IN THE POWER METAL AND
    SYMPHONIC METAL PLAYLISTS. The playlist builder matched exact genre names, so
    composing a child genre (Symphonic Power Metal, Death-Doom, Emo Pop,
    Progressive Death Metal) moved tracks OUT of their parent playlists — the
    reported Power Metal −20 / Death Metal −36 / Progressive Metal −29 churn.

    The direct genres keep their own ``limit`` and ``MAX_POOL_GENRES`` clamp.
    Ancestors are appended after them, nearest first, and never displace a
    direct genre. **Roots (specificity 0) are excluded by default**: the
    existing parent-rollup pass already builds Metal/Punk/Rock playlists, and
    adding them here too pushed the same track twice. ``include_roots=True``
    serves user-authored rules that explicitly select a root genre.
    ``include_ancestors=False`` (the parent-rollup switch is off) returns the
    leaf pool exactly.

    The final ``genres`` value written to the track is unchanged; this is
    membership only. Use ``playlist_pool_genres`` where the exact list is wanted
    (reports, diagnostics).
    """
    direct = playlist_pool_genres(values, limit=limit, scores=scores)
    if not direct or not include_ancestors:
        return direct
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
    except Exception:
        return direct

    out = list(direct)
    seen = {str(name).casefold() for name in out}
    #: Playlist-only ancestor blocks. A genre may descend from another in the
    #: taxonomy without belonging in that ancestor's audience playlist:
    #: Post-Hardcore and Screamo are closer to Emo than to raw Punk/Hardcore
    #: Punk, and Hardcore (metal) is not Hardcore Punk.
    ancestor_exclusions: dict[str, frozenset[str]] = {
        "post_hardcore": frozenset({"hardcore_punk"}),
        "screamo": frozenset({"hardcore_punk"}),
        "hardcore": frozenset({"hardcore_punk"}),
    }
    for name in list(direct):
        try:
            classification = vocab.classify(name)
            genre_id = str(getattr(classification, "canonical", "") or "")
            entry = vocab.genres.get(genre_id) if genre_id else None
            if entry is None:
                continue
            child_family = entry.family_of(vocab.genres)
            ancestors = entry.ancestors(vocab.genres)
        except Exception:
            continue
        blocked_ancestors = ancestor_exclusions.get(genre_id, frozenset())
        blocked_branch = False
        for ancestor_id in ancestors:
            if ancestor_id in blocked_ancestors:
                blocked_branch = True
                continue
            if blocked_branch:
                continue
            ancestor = vocab.genres.get(ancestor_id)
            display = str(getattr(ancestor, "display", "") or "").strip()
            if not display or not is_playlist_pool_genre(display):
                continue
            # Roots are supplied by the parent-rollup pass; adding them here
            # duplicates the same playlist entry unless a rule asks for them.
            if (
                ancestor is None
                or (
                    not include_roots
                    and int(getattr(ancestor, "specificity", 0) or 0) <= 0
                )
            ):
                continue
            # ⭐ SAME-FAMILY ANCESTORS ONLY. A parent edge can also express a
            # cross-family relationship (Alternative Metal descends from Metal
            # AND Alternative Rock; Folk Metal from Metal AND Folk). Rolling a
            # Nu Metal / Alternative Metal track into the Alternative Rock
            # playlist because of that second parent put every Slipknot song
            # there. The rollup exists for a genre's own family branches
            # (Symphonic Power Metal -> Power Metal / Symphonic Metal).
            ancestor_family = ancestor.family_of(vocab.genres)
            if child_family and ancestor_family and ancestor_family != child_family:
                continue
            key = display.casefold()
            if key in seen:
                continue
            out.append(display)
            seen.add(key)
            if len(out) >= MAX_MEMBERSHIP_GENRES:
                return out
    return out[:MAX_MEMBERSHIP_GENRES]


#: Pool-clamp warnings already logged this process. A single scan pools the same
#: stale blend for every sibling track, so an un-deduplicated warning printed
#: dozens of identical lines (reported as "every clamp warning appears twice" —
#: it was once per track, twice per playlist pass).
_POOL_CLAMP_SEEN: set[tuple[str, ...]] = set()


def _log_pool_clamp(found: int, dropped: list[str], *, scored: bool) -> None:
    key = tuple(sorted(str(name).casefold() for name in dropped))
    if key in _POOL_CLAMP_SEEN:
        return
    if len(_POOL_CLAMP_SEEN) < 500:
        _POOL_CLAMP_SEEN.add(key)
    logger.debug(
        "Track genre pool exceeded the ceiling",
        found=found,
        kept=MAX_POOL_GENRES,
        dropped=dropped,
        by="score" if scored else "specificity",
    )


def _genre_synonyms() -> dict[str, str]:
    """Live-reloaded genre synonym map."""
    try:
        return get_genre_synonyms() or {}
    except Exception:
        return GENRE_SYNONYMS or {}


def normalize_genre(genre: Any) -> str:
    value = str(genre or "").lower().strip()
    value = _BUILTIN_SYNONYMS.get(value, value)
    return _genre_synonyms().get(value, value)


def _strip_admin_genre_markers(value: str) -> str:
    if not value:
        return ""
    text_value = value
    text_value = re.sub(r"\([^)]*\)", "", text_value)
    text_value = re.sub(r"\[[^\]]*\]", "", text_value)
    text_value = re.sub(
        r"[-–—/\\]+\s*(remaster|remastered|bonus track|bonus|edit|radio edit|album version|single version|reissue|remastered version)\s*$",
        "",
        text_value,
        flags=re.IGNORECASE,
    )
    return text_value.strip()


def _canonical_filter_tag(raw_genre: str) -> str | None:
    """Resolve a raw genre string to its canonical filter tag display name, or None."""
    lower_g = str(raw_genre or "").strip().lower()
    if not lower_g:
        return None
    for candidate in (lower_g, _strip_admin_genre_markers(lower_g)):
        if not candidate:
            continue
        if candidate in _CANONICAL_FILTER_DISPLAY:
            return _CANONICAL_FILTER_DISPLAY[candidate]
        if is_holiday_family_token(candidate):
            return HOLIDAY_CANONICAL_TOKEN
    return None


def is_admin_genre(genre: Any) -> bool:
    if not genre:
        return True
    value = str(genre).strip().lower()
    if not value:
        return True
    if value in _FILTER_TAGS or is_holiday_family_token(value):
        return True
    value = _strip_admin_genre_markers(value)
    if not value:
        return True
    if value in _ADMIN_GENRE_WORDS:
        return True
    # Filter tags and holiday variants shouldn't participate in main voting pool
    if value in _FILTER_TAGS or is_holiday_family_token(value):
        return True
    return False


_JUNK_GENRE_WORDS: frozenset[str] = frozenset({
    "2010", "2011", "2012", "2013", "2014", "2015", "2016", "2017",
    "2018", "2019", "2020", "2021", "2022", "2023", "2024", "2025",
    "2000", "2001", "2002", "2003", "2004", "2005", "2006", "2007",
    "2008", "2009", "1990", "1995", "1980", "1970", "1960", "1950",
    "beautiful", "romantic", "sad", "happy", "fun", "funny", "awesome",
    "amazing", "great", "best", "favourite", "favorite", "love", "loved",
    "loving", "beauty", "sexy", "cool", "epic", "brilliant", "good",
    "nice", "perfect", "wonderful", "powerful", "emotional", "feelings",
    "feeling", "guitar", "guitars", "singer", "voice", "vocals", "vocal",
    "drums", "bass", "songs", "song", "music", "album", "band", "artist",
    "seen live", "seen live in", "live seen", "classic", "oldies",
    "underrated", "overrated", "worship", "night", "summer", "winter",
    "party", "danceable", "melancholy", "mood", "moody", "relaxing",
    "chill", "chillout", "ambient chill", "study", "sleep", "workout",
    "work", "driving", "running", "gym", "morning", "evening", "nighttime",
    # Report junk: descriptive tags, artist names and non-genre labels.
    "remark", "catchy", "humorous", "humor", "club", "ai slop",
    "female vocal", "female vocals", "female vocalist", "female vocalists",
    "male vocalist", "male vocalists", "delaware",
    "tzuyu", "seventeen", "exo", "txt",
})
_JUNK_GENRE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\d+$"),
    re.compile(r"^\d+\s*'s$"),
    re.compile(r"^(19|20)\d{2}s?$"),
    re.compile(r"^\d{2}s$"),
    re.compile(r"^(my|the|a|an)\s+\S", re.IGNORECASE),
)


def _junk_filter_enabled() -> bool:
    try:
        from helpers.config_helpers import get_config
        _cfg = get_config() or {}
        return bool(_cfg.get("genres", {}).get("junk_filter", True))
    except Exception:
        return True


def is_junk_genre(genre: Any, *, enabled: bool | None = None) -> bool:
    if not genre:
        return True
    if enabled is None:
        enabled = _junk_filter_enabled()
    if not enabled:
        return False
    value = str(genre).strip().lower()
    if not value:
        return True
    if value in _JUNK_GENRE_WORDS:
        return True
    if any(p.search(value) for p in _JUNK_GENRE_PATTERNS):
        return True
    try:
        from services.enrichment.genre_normalization import is_non_genre_value

        if is_non_genre_value(value):
            return True
    except Exception:
        pass
    return False


def normalize_genre_for_vote(genre: Any) -> str:
    value = str(genre or "").lower().strip()
    value = _BUILTIN_SYNONYMS.get(value, value)
    value = _genre_synonyms().get(value, value)
    return re.sub(r"[^a-z0-9]+", "", value)


def _source_weight(source: str, weights: dict[str, Any] | None = None) -> float:
    if weights is None:
        try:
            weights = get_genre_weights() or {}
        except Exception:
            weights = GENRE_WEIGHTS or {}

    if source in weights:
        return float(weights[source] or 0)
    if source == "essentia":
        return 0.01
    return 0.05


def _genre_min_weight() -> float:
    try:
        from helpers.config_helpers import get_config
        cfg = get_config() or {}
        return max(0.0, float(cfg.get("genres", {}).get("min_weight", 0.25) or 0.25))
    except Exception:
        return 0.25


def _parse_genre_input(raw: Any) -> list[str]:
    """Robust parser handling lists, dicts, JSONB scalars, and delimited strings."""

    def _extract(r: Any) -> list[str]:
        if not r:
            return []
        if isinstance(r, (list, tuple)):
            res = []
            for item in r:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("tag") or ""
                    if name:
                        res.extend(_extract(str(name)))
                elif item is not None:
                    res.extend(_extract(str(item)))
            return res

        if isinstance(r, dict):
            res = []
            for _, v in r.items():
                if isinstance(v, dict):
                    name = v.get("name") or v.get("tag") or ""
                    if name:
                        res.extend(_extract(str(name)))
                elif v is not None:
                    res.extend(_extract(str(v)))
            return res

        if isinstance(r, str):
            stripped = r.strip()
            if not stripped or stripped.lower() in ("[]", "{}", "null", "none"):
                return []

            if stripped.startswith("[") or stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, (list, dict)):
                        return _extract(parsed)
                except Exception:
                    pass

            # ⚠️ THE SPLIT GOES THROUGH ``genre_normalization.split_genre_values``.
            #
            # This used to split on ``[,;/\\]+`` only, so a pipe-delimited
            # provider value ("Gothic Metal | Symphonic Metal | Power Metal")
            # stayed ONE token and named a single compound playlist — one of the
            # spelling variants the collection export called out. The shared
            # splitter also knows that ``death/doom``, ``drum & bass`` and
            # ``r&b`` are single genres, which a blind split destroyed.
            from services.enrichment.genre_normalization import (
                split_genre_values,
            )

            parts = [
                g for g in split_genre_values(stripped)
                if g and g.lower() not in ("null", "none")
            ]
            return parts

        return []

    raw_list = _extract(raw)

    seen = set()
    clean = []
    for g in raw_list:
        if not g:
            continue
        k = g.lower()
        if k not in seen:
            seen.add(k)
            clean.append(g)

    return clean


def _suppress_generic_parents(genres: list[str]) -> list[str]:
    if not genres:
        return genres
    lowered = [g.lower() for g in genres]
    to_drop: set[str] = set()

    for root, generic_labels in _GENERIC_ROOTS.items():
        pattern = _GENERIC_ROOT_PATTERNS[root]
        has_specific_subgenre = any(
            pattern.search(g) and g not in generic_labels
            for g in lowered
        )
        if has_specific_subgenre:
            to_drop.update(generic_labels)

    if not to_drop:
        return genres
    return [g for g, low in zip(genres, lowered) if low not in to_drop]


def clean_conflicting_genres(genres: list[Any]) -> list[str]:
    """Drop redundant generics, keeping ONE canonical spelling per genre.

    ⚠️ THIS IS THE FUNCTION THAT CREATED THE 883 DISTINCT STRINGS. It used the
    normalised (lowercased) key as the OUTPUT value, so every genre that reached
    here left as lower case regardless of the spelling the caller resolved —
    ``_resolve_display_name``'s canonical "Death Metal" came out as
    "death metal", and a file tagged "Rock" beside one tagged "rock" produced
    two different strings in the database.

    The key is still used for COMPARISON (that is what makes ``Rock`` and
    ``rock`` the same genre); it is simply not used as the value any more.
    """
    from services.enrichment.genre_normalization import (
        is_noise_genre,
        split_genre_values,
    )

    expanded: list[str] = []
    for g in genres or []:
        expanded.extend(split_genre_values(g))

    ordered_keys: list[str] = []
    display_for: dict[str, str] = {}
    seen: set[str] = set()
    for g in expanded:
        if is_noise_genre(g):
            continue
        norm = normalize_genre(g)
        if not norm or norm in seen or is_noise_genre(norm):
            continue
        seen.add(norm)
        ordered_keys.append(norm)
        # Prefer the vocabulary's canonical spelling; keep the caller's value
        # when the vocabulary does not know this genre.
        display_for[norm] = _canonical_display_name(norm) or str(g or "").strip() or norm

    lowered_set = set(ordered_keys)
    cleaned: list[str] = []
    for genre in ordered_keys:
        removed = False
        for specific, generics in _SPECIFIC_TO_GENERIC.items():
            if genre in generics and specific in lowered_set:
                removed = True
                break
        if genre == "electronic" and ("punk" in lowered_set or "metal" in lowered_set):
            continue
        if not removed:
            cleaned.append(display_for.get(genre, genre))

    return _suppress_generic_parents(cleaned)


_CANONICAL_DISPLAY_CACHE: dict[str, str] = {}
_CANONICAL_DISPLAY_LOCK = threading.Lock()


def _squash(value: Any) -> str:
    """Separator- and case-insensitive form used for lookups only."""
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _canonical_display_name(key: str) -> str | None:
    """The vocabulary's ONE display spelling for a normalised genre key.

    ⭐ THIS IS WHAT MAKES THE FINAL LIST CANONICAL. ``_resolve_display_name``
    picks the highest-weighted raw SPELLING a source happened to send, so
    ``Rock`` and ``rock`` both reached the database as distinct strings — 883
    distinct genre strings for a vocabulary of a few hundred. The vocabulary
    already knows the right one (``rock`` → ``Rock``, ``drum_and_bass`` →
    ``Drum and Bass``), so the answer is to ask it rather than to vote.

    ⚠️ THE VOTE KEY HAS ITS SEPARATORS STRIPPED (``deathmetal``) while the
    vocabulary id keeps them (``death_metal``), so a direct ``genres.get``
    misses almost everything. The index below is squashed on BOTH sides, which
    is what makes the two forms meet. (319 ids, no collisions — asserted in
    tests/test_genre_canonical_spelling.py.)

    Returns ``None`` when the genre is not in the vocabulary, so an
    unrecognised value keeps its own spelling instead of being renamed.
    """
    key = str(key or "").strip()
    if not key:
        return None

    squashed = _squash(key)
    if not squashed:
        return None

    with _CANONICAL_DISPLAY_LOCK:
        cached = _CANONICAL_DISPLAY_CACHE.get(squashed)
    if cached is not None:
        return cached or None

    display: str | None = None
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
        for gid, entry in vocab.genres.items():
            if _squash(gid) == squashed or _squash(entry.display) == squashed:
                display = entry.display
                break
        if display is None:
            classification = vocab.classify(key)
            # ``classify`` answers ``unknown`` for anything it cannot place, and
            # echoes the input as ``display`` — that is not a canonical name.
            if classification is not None and classification.canonical:
                display = classification.display
    except Exception:
        return None

    with _CANONICAL_DISPLAY_LOCK:
        # Cache a miss as "" so an unknown genre is not re-scanned every call.
        _CANONICAL_DISPLAY_CACHE[squashed] = display or ""
    return display


def _resolve_display_name(key: str, spellings: dict[str, list[tuple[float, str]]]) -> str:
    # ⚠️ CANONICAL FIRST. See ``_canonical_display_name`` — the vote below is
    # only a fallback for genres the vocabulary does not list.
    canonical = _canonical_display_name(key)
    if canonical:
        return canonical

    if key not in spellings:
        return key
    candidates = spellings[key]
    best = max(candidates, key=lambda s: s[0])

    def _top_weight(forms: list[str]) -> str:
        form_weight: dict[str, float] = defaultdict(float)
        for s in candidates:
            if s[1] in forms:
                form_weight[s[1]] += s[0]
        return sorted(set(forms), key=lambda f: (form_weight.get(f, 0.0), len(f)))[-1]

    spaced = [s[1] for s in candidates if " " in s[1]]
    if spaced:
        return _top_weight(spaced)
    hyphenated = [s[1] for s in candidates if "-" in s[1]]
    if hyphenated:
        return _top_weight(hyphenated)
    if " " in best[1]:
        return best[1]
    split = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", best[1]).lower()
    return split.strip() or best[1]


def _vote_genres(
    source_map: dict[str, Any] | None,
    *,
    extra_votes: dict[str, tuple[float, str]] | None = None,
) -> tuple[dict[str, float], dict[str, list[tuple[float, str]]], dict[str, set[str]], set[str]]:
    """Returns votes, spellings, source_hits, and any intercepted _FILTER_TAGS."""
    votes: dict[str, float] = defaultdict(float)
    spellings: dict[str, list[tuple[float, str]]] = defaultdict(list)
    source_hits: dict[str, set[str]] = defaultdict(set)
    intercepted_filters: set[str] = set()

    junk_enabled = _junk_filter_enabled()
    try:
        weights = get_genre_weights() or {}
    except Exception:
        weights = GENRE_WEIGHTS or {}

    for source, raw_genres in (source_map or {}).items():
        # Strip @entity suffix if caller passed v2-style keys into legacy voter
        clean_source = source.split("@", 1)[0] if "@" in source else source
        base_weight = _source_weight(clean_source, weights=weights)
        genres = _parse_genre_input(raw_genres)
        from services.enrichment.genre_vocabulary import values_are_alphabetical
        alphabetically_sorted = values_are_alphabetical(genres)

        for rank, genre in enumerate(genres or []):
            # Intercept filter tags before junk/admin validation strips them
            matched_filter = _canonical_filter_tag(genre)
            if matched_filter:
                intercepted_filters.add(matched_filter)

            if is_junk_genre(genre, enabled=junk_enabled) or is_admin_genre(genre):
                continue

            key = normalize_genre_for_vote(genre)
            if not key:
                continue

            decay = 1.0 if alphabetically_sorted else 1.0 / math.log2(rank + 2)
            weighted_vote = base_weight * decay

            votes[key] += weighted_vote
            spellings[key].append((weighted_vote, normalize_genre(genre)))
            source_hits[key].add(clean_source)

    for key, (weight, spelling) in (extra_votes or {}).items():
        votes[key] += weight
        spellings[key].append((weight, spelling))
        source_hits[key].add("context")

    # Authoritative external / primary sources
    primary_sources = {
        "musicbrainz",
        "discogs",
        "lastfm",
        "listenbrainz",
        "spotify",
        "manual",
    }

    # --- Strict Primary Confirmation Guardrail ---
    # Navidrome and Essentia can ONLY confirm primary sources. They cannot
    # confirm each other, nor can they stand alone.
    keys_to_delete = [
        k for k, hits in source_hits.items()
        if not bool(hits & (primary_sources | {"context"}))
    ]

    for k in keys_to_delete:
        del votes[k]
        del spellings[k]
        del source_hits[k]

    return votes, spellings, source_hits, intercepted_filters


def _context_boost_votes(context_title: str, context_album: str) -> dict[str, tuple[float, str]]:
    context_lower = f"{context_title or ''} {context_album or ''}".lower()
    boosts: dict[str, tuple[float, str]] = {}
    if any(kw in context_lower for kw in _CHRISTMAS_KEYWORDS):
        boosts["christmas"] = (2.0, "christmas")
    return boosts


def _normalize_nav_keys(nav_genres: Any) -> frozenset[str]:
    if not nav_genres:
        return frozenset()
    junk_enabled = _junk_filter_enabled()
    keys = set()
    for g in _parse_genre_input(nav_genres):
        if not g or is_junk_genre(g, enabled=junk_enabled) or is_admin_genre(g):
            continue
        key = normalize_genre_for_vote(g)
        if key:
            keys.add(key)
    return frozenset(keys)


def _rank_genres(
    votes: dict[str, float],
    spellings: dict[str, list[tuple[float, str]]],
    source_hits: dict[str, set[str]],
    *,
    max_genres: int,
    nav_keys: frozenset[str] = frozenset(),
) -> list[str]:
    min_weight = _genre_min_weight()
    qualified = [k for k, v in votes.items() if min_weight <= 0 or v >= min_weight]

    qualified.sort(
        key=lambda k: (
            len(source_hits.get(k, ())),
            votes[k],
            1 if k in nav_keys else 0,
        ),
        reverse=True,
    )

    display_names = [_resolve_display_name(k, spellings) for k in qualified]
    cleaned = clean_conflicting_genres(display_names)

    # -----------------------------------------------------------------
    # DYNAMIC 3RD GENRE INCLUSION
    # -----------------------------------------------------------------
    if len(cleaned) > max_genres and max_genres >= 2:
        # Check if the genre just outside the cutoff (e.g. rank #3) is strongly corroborated
        runner_up_key = normalize_genre_for_vote(cleaned[max_genres])
        runner_up_weight = votes.get(runner_up_key, 0.0)
        runner_up_hits = len(source_hits.get(runner_up_key, set()))

        # Compare against the weakest included genre (e.g. rank #2)
        borderline_key = normalize_genre_for_vote(cleaned[max_genres - 1])
        borderline_weight = votes.get(borderline_key, 0.0)

        # Rule: If it appears in at least 2 sources and has >= 60% of the weight of #2, include it!
        if runner_up_hits >= 2 and borderline_weight > 0 and (runner_up_weight / borderline_weight) >= 0.60:
            logger.debug(f"Promoted strong runner-up genre '{cleaned[max_genres]}' past the cutoff")
            return cleaned[:max_genres + 1]

    final_list = cleaned[:max_genres]
    logger.debug("Genre ranking complete", final_genres=final_list)

    return final_list


def _append_extra_genres(
    genres: list[str],
    title: str,
    album: str,
    intercepted_filters: set[str] | None = None,
    row: dict[str, Any] | None = None,
) -> list[str]:
    title_lower = str(title or "").lower()
    context_lower = f"{title or ''} {album or ''}".lower()
    filters = set(intercepted_filters or ())

    # Base heuristic checks
    # ⚠️ ACOUSTIC/UNPLUGGED ARE NOT LIVE. This used to match
    # ``(live|acoustic|unplugged)`` and always append "Live", so an acoustic
    # bonus track carried a false Live marker and never got "Acoustic". The
    # markers are per-performance attributes and must name the right
    # performance.
    if re.search(r"[\(\[]\s*live[^)\]]*[\)\]]\s*$", title_lower) or \
       any(re.search(p, context_lower) for p in [r"\bconcert\b", r"\bat\s+\w+\s+(arena|stadium|hall|club|theatre|theater)"]):
        filters.add("Live")
    if re.search(r"[\(\[]\s*unplugged[^)\]]*[\)\]]\s*$", title_lower):
        filters.add("Unplugged")
    elif re.search(r"[\(\[]\s*acoustic[^)\]]*[\)\]]\s*$", title_lower):
        filters.add("Acoustic")

    # "Cover" is a per-TRACK affiliation, never an album property.
    if (re.search(r"[\(\[]\s*[^)\]]+\s+cover\s*[\)\]]\s*$", title_lower)
            or re.search(r"\bcover\s+of\b|\boriginally\s+by\b", title_lower)):
        filters.add("Cover")

    if "remaster" in title_lower or "remaster" in context_lower:
        filters.add("Remaster")

    # ⭐ EDITION/MASTERING WORDS ARE NEVER FINAL GENRES. "Remaster" (and Mono,
    # Stereo, Deluxe Edition, Radio Edit…) describes the file, not the music;
    # the audit found it stored in ``genres`` and read by the playlist surface.
    # They stay intercepted above (so they cannot win a vote) and are dropped
    # here — AFTER the heuristics, so a title-derived Remaster is dropped too.
    # Cover/Live/Acoustic deliberately remain markers.
    filters = {
        f_tag for f_tag in filters
        if str(f_tag or "").strip().casefold() not in _VERSION_ONLY_FINAL_TAGS
    }

    # Append all safely intercepted filter tags in deterministic order.
    #
    # ⭐ ORDER IS DETERMINISTIC (sorted) AND A TRACK-AFFILIATION MARKER IS KEPT
    # ONLY WHEN ITS OWN FLAG SAYS SO (``marker_flag_allows``). The text heuristics
    # above can be wrong — a title ending "(Live)" on a row whose is_live is 0 was
    # still given a Live genre — and the flag is the authoritative store.
    existing_lower = {g.lower() for g in genres}
    _marker_cap = _marker_append_limit()
    _appended = 0
    for f_tag in sorted(filters):
        if _marker_cap is not None and _appended >= _marker_cap:
            logger.debug(
                "Genre marker cap reached — extra markers dropped",
                cap=_marker_cap,
                dropped=sorted(set(filters) - set(genres)),
            )
            break
        if f_tag.lower() in existing_lower:
            continue
        if not marker_flag_allows(f_tag, row):
            logger.debug(
                "Genre marker suppressed — its is_* flag is not set",
                marker=f_tag, title=title,
            )
            continue
        genres.append(f_tag)
        existing_lower.add(f_tag.lower())
        _appended += 1

    # ⭐ CANONICAL CASING. Provider tags arrive as "alternative rock" and
    # "melodic death metal"; the vocabulary's display name is the one the rest
    # of the UI writes. The audit flagged the mixed casing as a path bypassing
    # formatting, so every final value is matched case-insensitively here.
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        _by_display = {
            entry.display.casefold(): entry.display
            for entry in get_vocabulary().genres.values()
        }
        genres = [
            _by_display.get(str(genre).strip().casefold(), genre)
            for genre in genres
        ]
    except Exception as exc:  # pragma: no cover - display polish only
        logger.debug("Genre display canonicalisation unavailable", error=str(exc))

    return genres


def _collect_intercepted_filter_tags(source_map: dict[str, Any] | None) -> set[str]:
    """Every ``_FILTER_TAGS`` / holiday token present in the sources, canonically cased.

    Extracted from ``_vote_genres`` so the canonical-selection engine can keep
    appending the SAME filter tags the legacy engine does. Those tags are not
    genres — they are the playlist/filter markers (Live, Cover, Acoustic,
    Christmas/Holiday) that other code depends on, and dropping them just
    because the genre SLOTS are chosen differently would break live/acoustic
    and seasonal filtering.
    """
    intercepted: set[str] = set()
    for raw_genres in (source_map or {}).values():
        for genre in _parse_genre_input(raw_genres) or []:
            matched = _canonical_filter_tag(genre)
            if matched:
                intercepted.add(matched)
    return _drop_unconfirmed_vocabulary_markers(intercepted)


def _drop_unconfirmed_vocabulary_markers(intercepted: set[str]) -> set[str]:
    """Remove a marker the vocabulary says is not confirmed for this track.

    ⭐ ``_FILTER_TAGS`` is a hardcoded Python list, so a marker used to be
    appended purely because a provider mentioned it — which reinstated exactly
    what ``scope.require_confirmation`` exists to prevent. Probed: with a
    ``require_confirmation`` soundtrack scope, three track-level "Soundtrack"
    tags still produced a Soundtrack marker on a plain studio album, because
    this append runs AFTER the selector has already rejected it.

    A tag that is not a declared vocabulary marker is left alone: these tags
    predate the vocabulary and other code depends on them.
    """
    if not intercepted:
        return intercepted
    try:
        from services.enrichment.genre_vocabulary import get_vocabulary

        vocab = get_vocabulary()
    except Exception:
        return intercepted

    out = set(intercepted)
    for tag in list(intercepted):
        entry = None
        for candidate in vocab.genres.values():
            if candidate.display.casefold() == str(tag).casefold():
                entry = candidate
                break
        if entry is None or not entry.scope.is_marker or not entry.scope.require_confirmation:
            continue
        # A marker that requires confirmation cannot be granted by this append:
        # the selector already decided, and it has no confirming evidence here.
        out.discard(tag)
    return out


def _selection_engine_v2_enabled() -> bool:
    """Is the canonical-vocabulary selection engine active?

    FAILS OPEN TO THE LEGACY ENGINE on any config problem: a selection engine that
    cannot read its own switch must not silently stop writing genres.
    """
    try:
        from helpers.config_helpers import get_genre_selection_config

        return bool(get_genre_selection_config().get("enabled", True))
    except Exception as exc:
        logger.debug("Genre selection config unreadable — using the legacy engine", error=str(exc))
        return False


def _aggregate_genres_v2(
    source_map: dict[str, Any],
    *,
    max_genres: int,
    context_title: str,
    context_album: str,
    release_types: Iterable[str] = (),
    row: dict[str, Any] | None = None,
    album_context: dict[str, Any] | None = None,
    artist_profile: dict[str, Any] | None = None,
) -> list[str] | None:
    """The canonical-vocabulary path. ``None`` means "fall back to legacy"."""
    try:
        from services.enrichment.genre_pipeline import run_genre_pipeline

        result = run_genre_pipeline(
            source_map,
            max_genres=max_genres,
            album_title=context_album,
            track_title=context_title,
            release_types=tuple(release_types or ()),
            existing_genres=(row or {}).get("genres"),
            row=row,
            album_context=album_context,
            artist_profile=artist_profile,
        )
        selected = list(result.get("genres") or [])
    except Exception as exc:
        logger.warning(
            "Canonical genre selection failed — falling back to the legacy engine",
            error=str(exc),
            exc_info=True,
        )
        return None

    # Markers and invariants are already finalised in run_genre_pipeline. Do not
    # re-append marker tags from provider strings here; source tags are hints only.
    moved = result.get("moved") or {}
    if moved:
        logger.debug(
            "Genre selection set non-genre values aside",
            moods=len(moved.get("mood") or []),
            geography=len(moved.get("geography") or []),
            attributes=len(moved.get("attribute") or []),
            content=len(moved.get("content") or []),
            unknown=len(moved.get("unknown") or []),
            junk=len(moved.get("junk") or []),
        )
    return selected


def _split_navidrome_sources(
    source_map: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Separate online evidence from Navidrome's file-tag echo.

    Navidrome is a LOW-AUTHORITY fallback, not a peer of MusicBrainz/Discogs/
    ListenBrainz. It must not change an answer the online sources already made.
    """
    online: dict[str, Any] = {}
    navidrome: dict[str, Any] = {}
    for key, value in (source_map or {}).items():
        source = str(key or "").split("@", 1)[0].strip().casefold()
        target = navidrome if source == "navidrome" else online
        target[key] = value
    return online, navidrome


def _aggregate_from_sources(
    source_map: dict[str, Any],
    *,
    max_genres: int,
    context_title: str,
    context_album: str,
    nav_genres: Any = None,
    release_types: Iterable[str] = (),
    row: dict[str, Any] | None = None,
    album_context: dict[str, Any] | None = None,
    artist_profile: dict[str, Any] | None = None,
) -> list[str]:
    """Run one engine over one evidence map."""
    if _selection_engine_v2_enabled():
        v2 = _aggregate_genres_v2(
            source_map,
            max_genres=max_genres,
            context_title=context_title,
            context_album=context_album,
            release_types=release_types,
            row=row,
            album_context=album_context,
            artist_profile=artist_profile,
        )
        if v2 is not None:
            return v2

    votes, spellings, source_hits, intercepted_filters = _vote_genres(
        source_map,
        extra_votes=_context_boost_votes(context_title, context_album),
    )
    nav_keys = _normalize_nav_keys(nav_genres)
    top_genres = _rank_genres(votes, spellings, source_hits, max_genres=max_genres, nav_keys=nav_keys)
    legacy = _append_extra_genres(
        top_genres, context_title, context_album, intercepted_filters, row=row
    )
    try:
        from services.enrichment.genre_finalise import finalise_genres

        return finalise_genres(
            legacy,
            row=row,
            release_types=release_types,
            source_map=source_map,
            track_title=context_title,
        ).get("genres") or []
    except Exception:
        return legacy


def aggregate_genres(
    source_map: dict[str, Any],
    max_genres: int = 2,
    context_title: str = "",
    context_album: str = "",
    nav_genres: Any = None,
    release_types: Iterable[str] = (),
    row: dict[str, Any] | None = None,
    album_context: dict[str, Any] | None = None,
    artist_profile: dict[str, Any] | None = None,
) -> list[str]:
    """Top genres for one track or album.

    Two engines, one switch (``genres.selection.enabled``):

    * **canonical (v2, default)** — ``services/enrichment/genre_selection.py``.
      Classifies every value, weights evidence by entity level, condenses the
      hierarchy, and requires each position to earn its place.
    * **legacy** — the vote-counting path below, kept intact so the switch is a
      real way back rather than a promise.

    ⭐ NAVIDROME IS A FALLBACK, NOT A VOTER. It serves the tags of the files this
    pipeline writes, so it must never change a result the online sources
    already produced. It is consulted only when the online sources yield no
    musical genre at all; otherwise its low-weight tie-breaker role belongs to
    ``get_top_genres_with_navidrome``.

    ⚠️ Callers SHOULD declare an entity level with the ``source@entity`` key
    convention (``"lastfm@track"``, ``"musicbrainz@album"``, ``"wikidata@artist"``).
    A bare source key is treated as ``track``, which is both the previous
    behaviour and usually the truth — but it means a caller passing pooled
    artist data under a bare key will have it weighted as the most reliable
    evidence rather than as support.
    """
    online_map, navidrome_map = _split_navidrome_sources(source_map)
    if online_map:
        online_result = _aggregate_from_sources(
            online_map,
            max_genres=max_genres,
            context_title=context_title,
            context_album=context_album,
            nav_genres=nav_genres,
            release_types=release_types,
            row=row,
            album_context=album_context,
            artist_profile=artist_profile,
        )
        if any(
            genre and not is_track_affiliation_tag(genre)
            for genre in online_result
        ):
            return online_result
        # Online evidence was empty or markers-only: let Navidrome break the
        # tie / provide the missing musical evidence.
        return _aggregate_from_sources(
            {**online_map, **navidrome_map},
            max_genres=max_genres,
            context_title=context_title,
            context_album=context_album,
            nav_genres=nav_genres,
            release_types=release_types,
            row=row,
            album_context=album_context,
            artist_profile=artist_profile,
        )
    return _aggregate_from_sources(
        navidrome_map,
        max_genres=max_genres,
        context_title=context_title,
        context_album=context_album,
        nav_genres=nav_genres,
        release_types=release_types,
        row=row,
        album_context=album_context,
        artist_profile=artist_profile,
    )


def get_top_genres_with_navidrome(
    sources: dict[str, Any],
    nav_genres: Any,
    title: str = "",
    album: str = "",
) -> tuple[list[str], list[str]]:
    votes, spellings, source_hits, intercepted_filters = _vote_genres(
        sources,
        extra_votes=_context_boost_votes(title, album),
    )
    nav_keys = _normalize_nav_keys(nav_genres)
    online_top = _rank_genres(votes, spellings, source_hits, max_genres=2, nav_keys=nav_keys)
    online_top = _append_extra_genres(online_top, title, album, intercepted_filters)

    junk_enabled = _junk_filter_enabled()
    nav_cleaned = sorted({
        normalize_genre(g).capitalize()
        for g in _parse_genre_input(nav_genres)
        if g and not is_junk_genre(g, enabled=junk_enabled) and not is_admin_genre(g)
    })
    return online_top, nav_cleaned


def rank_genres_with_local_tags(
    sources: dict[str, Any],
    nav_genres: Any,
    title: str = "",
    album: str = "",
    *,
    max_genres: int = 2,
) -> list[str]:
    votes, spellings, source_hits, intercepted_filters = _vote_genres(
        sources,
        extra_votes=_context_boost_votes(title, album),
    )
    nav_keys = _normalize_nav_keys(nav_genres)
    top_genres = _rank_genres(votes, spellings, source_hits, max_genres=max_genres, nav_keys=nav_keys)
    return _append_extra_genres(top_genres, title, album, intercepted_filters)


def update_get_top_genres_with_navidrome(
    sources: dict[str, Any],
    nav_genres: Any,
    title: str = "",
    album: str = "",
) -> list[str]:
    return rank_genres_with_local_tags(sources, nav_genres, title=title, album=album)


def _album_holiday_votes(rows: list[Any], album: str, indices: list[int]) -> tuple[int, int]:
    """``(tracks_carrying_a_holiday_token, tracks_examined)`` for an album.

    ⚠️ ``examined`` counts EVERY row, INCLUDING rows with no genre data at all.

    That is the whole point, and it was the bug in the first version of this
    helper: counting only the rows that HAD a genre made a SPARSE album score
    1-of-1 = 100%, so an album where just one track was tagged (the Christmas
    one) and the other thirteen had no genre data evaluated as SEASONAL and the
    Holiday token was written to all of them — the reported "all songs on So
    Much for the Afterglow are being set as Holiday", 14 tracks with a single
    "Hating You for Christmas".

    ⭐ A MAJORITY MUST BE OVER THE ALBUM'S REAL TRACK COUNT. A denominator
    that shrinks to fit the evidence turns "one track of fourteen" into
    "every track we looked at", which is how a minority becomes a majority.
    """
    with_holiday = 0
    examined = 0
    for row in rows:
        row_genres: list[str] = []
        for idx in indices:
            try:
                value = row[idx]
            except (IndexError, KeyError, TypeError):
                continue
            row_genres.extend(_parse_genre_input(value) or [])
        examined += 1
        if any(is_holiday_family_token(g) for g in row_genres):
            with_holiday += 1
    return with_holiday, examined


def album_is_holiday_album(
    *,
    album: str = "",
    track_titles: Any = None,
    holiday_track_count: int = 0,
    track_count: int = 0,
) -> bool:
    """Is the ALBUM itself seasonal, rather than one track on it?

    ⭐⭐ THE FIX FOR "one track's holiday tag becomes the whole album".

    The holiday family is deliberately exempt from the per-track affiliation
    filter (a Christmas album IS an album property, and the playlist builder
    needs the tag outside its genre window). That exemption is what let a
    single Last.fm "holiday" tag on one track reach every sibling: the album
    blend kept it, and the album-wide ``UPDATE tracks SET genres`` then wrote
    it everywhere — including onto tracks that never carried it.

    An album IS seasonal when either signal says so:

    * the album TITLE names it ("A Very Special Christmas", "Holiday Album") —
      the tag always counts, because the title is album-scoped evidence; or
    * MOST of the album's tracks carry a holiday token. A majority, not "any":
      one seasonal bonus track on an otherwise ordinary album ("So Much for
      the Afterglow" with a single Holiday tag) is a per-TRACK fact, and
      spreading it re-labels the whole record.

    ⚠️ ``track_count`` MUST be the album's REAL track count — every row, whether
    or not it has any genre data. See ``_album_holiday_votes`` for why a
    denominator of "tracks that had something to say" turns a minority into a
    majority.

    A one-track release whose only track is seasonal IS a seasonal release, so
    no absolute minimum is imposed: the majority test alone is the rule, and it
    is only meaningful because the denominator is the full track count.
    """
    from services.catalog.album_classification_service import detect_christmas_song

    if detect_christmas_song("", album):
        return True

    if holiday_track_count <= 0 or track_count <= 0:
        return False
    return holiday_track_count * 2 > track_count


def get_track_recommendations(
    artist: str,
    album: str,
    *,
    rows: list[Any] | None = None,
    release_types: Iterable[str] = (),
) -> dict[str, Any]:
    """The ALBUM-level genre blend, and whether the album is seasonal.

    ``rows`` lets a caller that ALREADY loaded the album's rows (the genre
    RESYNC) reuse this exact blend instead of re-querying and, worse, computing
    a different answer. Each dict row is normalised to the column order below.

    ⚠️⚠️ ``navidrome_genres`` IS DELIBERATELY NOT READ. Reading it made the
    blend FEED ON ITS OWN OUTPUT.

    ``navidrome_genres`` is not an independent source. Navidrome serves the tags
    of the FILES ON DISK, and this pipeline WRITES those files
    (``album_tag_sync_service.sync_album_file_tags`` → ``_put("genres", …)`` →
    the ``TCON``/``genre`` frame).

    ⭐ A TAG PIPELINE MUST NOT TREAT A REFLECTION OF ITS OWN WRITE AS EVIDENCE.
    """
    _blend_columns = GENRE_EVIDENCE_COLUMNS + ("manual_genres",)
    if rows is None:
        _fallback_columns = tuple(
            column for column in _blend_columns
            if column not in ("discogs_styles", "essentia_genres")
        )
        try:
            with db_session() as session:
                result = session.execute(
                    text(
                        "SELECT "
                        + ", ".join(_blend_columns)
                        + " FROM tracks "
                        "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                        "  AND album = :album"
                    ),
                    {"artist": artist, "album": album},
                )
                rows = result.fetchall()
        except Exception:
            # Pre-migration databases (and reduced test fixtures) may not yet
            # have the newest evidence columns; read the established set.
            _blend_columns = _fallback_columns
            with db_session() as session:
                result = session.execute(
                    text(
                        "SELECT "
                        + ", ".join(_blend_columns)
                        + " FROM tracks "
                        "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist "
                        "  AND album = :album"
                    ),
                    {"artist": artist, "album": album},
                )
                rows = result.fetchall()
    else:
        # Normalise the preloaded rows to the SAME positional shape the SQL
        # result has, so the holiday vote below can index them uniformly.
        rows = [
            (tuple(row.get(column) for column in _blend_columns)
             if isinstance(row, dict) else tuple(row))
            for row in rows
        ]

    source_map: dict[str, list[str]] = {}
    # Derived from the SAME column tuple the query/rows use, so a future change
    # to the allowlist cannot leave a stale positional index here (the bug that
    # caused "tuple index out of range" when the list shrank).
    _source_by_column = {column: source for source, column in GENRE_EVIDENCE_SOURCES}
    _source_by_column["manual_genres"] = "manual"
    column_mapping = [
        (_source_by_column[column], index)
        for index, column in enumerate(_blend_columns)
    ]
    _genre_indices = [idx for _src, idx in column_mapping]
    # AudioDB/Wikidata are artist-level lookups; the rest are album-pooled.
    _entity_by_source = {"audiodb": "artist", "wikidata": "artist"}

    for row in rows:
        for src_key, idx in column_mapping:
            val = row[idx]
            if not val:
                continue
            parsed_vals = _parse_genre_input(val)
            if parsed_vals:
                # ``@album``: this is a POOLED view across the album's tracks,
                # not one recording's own tags. Declaring the level stops it
                # being weighted as the most specific evidence available.
                _entity = _entity_by_source.get(src_key, "album")
                source_map.setdefault(f"{src_key}@{_entity}", []).extend(parsed_vals)

    recommended = aggregate_genres(
        source_map,
        # The album blend hands the same list to every track of the album, so it
        # uses the SAME limit the per-track path writes — otherwise a track
        # could gain 3 genres from its own sources and then be flattened to 2
        # by the album pass a moment later.
        max_genres=_genre_track_limit(),
        context_album=album,
        release_types=release_types,
    )

    # ── Album blend must NOT carry per-track affiliation tags ──────────────
    recommended = [
        g for g in recommended
        if not is_track_affiliation_tag(g)
    ]

    # ── The holiday family needs the guard the affiliation filter gives ────
    _holiday_tracks, _examined = _album_holiday_votes(rows, album, _genre_indices)
    _keep_holiday = album_is_holiday_album(
        album=album,
        holiday_track_count=_holiday_tracks,
        track_count=_examined,
    )
    if not _keep_holiday:
        recommended = [
            g for g in recommended
            if not is_holiday_family_token(g)
        ]
    else:
        if not any(is_holiday_family_token(g) for g in recommended):
            recommended.append(HOLIDAY_CANONICAL_TOKEN)
        recommended = merge_holiday_tokens(recommended)

    return {
        "success": True,
        "artist": artist,
        "album": album,
        "genres": recommended,
        "seasonal": bool(_keep_holiday),
    }


#: Columns feeding a VARIOUS-ARTISTS track's genre vote, and the source key
#: ``aggregate_genres`` weights them under.
#:
#: ``navidrome_genres`` is DELIBERATELY absent. On a compilation each track has
#: a different performer, so the album-level write is skipped (it would hand
#: one blended list to every performer).
VA_GENRE_SOURCES: tuple[tuple[str, str], ...] = tuple(
    (column, source) for source, column in with_manual()
)


def va_track_source_map(track: dict[str, Any]) -> dict[str, list[str]]:
    """One VA track's genre sources, without Navidrome's own tag.

    Pure: no aggregation, no writes, so the source set can be tested on its own.
    An empty result means "this track has nothing but Navidrome" — the caller
    must leave such a track alone rather than blank it.
    """
    source_map: dict[str, list[str]] = {}
    for column, source in VA_GENRE_SOURCES:
        values = _parse_genre_input(track.get(column))
        if values:
            existing = source_map.setdefault(source, [])
            existing_lower = {v.lower() for v in existing}
            for v in values:
                if v.lower() not in existing_lower:
                    existing.append(v)
                    existing_lower.add(v.lower())
    return source_map


# ---------------------------------------------------------------------------
# ARTIST-LEVEL GENRE FALLBACK
# ---------------------------------------------------------------------------

_ARTIST_GENRE_SOURCE_ORDER: tuple[str, ...] = (
    "library",
    "musicbrainz",
    "discogs",
    "lastfm",
)

_ARTIST_GENRE_FALLBACK_LOCK = threading.Lock()
_ARTIST_GENRE_FALLBACK_CACHE: "OrderedDict[str, list[str]]" = OrderedDict()
_ARTIST_GENRE_FALLBACK_MAX = 2048


def _artist_genres_from_library(
    artist: str, *, exclude_track_id: str = "", exclude_album: str = ""
) -> list[str]:
    """The artist's genres that are ALREADY in this database.

    ``exclude_album`` keeps a VA compilation from borrowing genre evidence from
    its own SIBLING tracks. On a compilation several rows can share the same
    ``artist`` value (the folder's credit, an unresolved placeholder variant,
    or the same performer appearing twice); without this, a sparse track was
    given genres "matched" from the other tracks on that compilation instead of
    from its own sources or its performer's catalogue elsewhere.
    """
    genres: list[str] = []

    try:
        with db_session() as session:
            rows = session.execute(
                text("""
                    SELECT genres FROM tracks
                    WHERE LOWER(TRIM(artist)) = LOWER(TRIM(:artist))
                      AND genres IS NOT NULL AND TRIM(genres) <> ''
                      AND CAST(id AS TEXT) <> :exclude_id
                      AND (
                        :exclude_album = ''
                        OR LOWER(TRIM(COALESCE(album, ''))) <> LOWER(TRIM(:exclude_album))
                      )
                    LIMIT 25
                """),
                {
                    "artist": artist,
                    "exclude_id": str(exclude_track_id or ""),
                    "exclude_album": str(exclude_album or ""),
                },
            ).fetchall()
        for row in rows:
            genres.extend(_parse_genre_input(row[0]))
    except Exception as exc:
        logger.debug("Artist genre library read failed", artist=artist, error=str(exc))

    try:
        with db_session() as session:
            row = session.execute(
                text(
                    "SELECT lastfm_artist_tags FROM artists "
                    "WHERE LOWER(TRIM(name)) = LOWER(TRIM(:artist))"
                ),
                {"artist": artist},
            ).first()
        if row and row[0]:
            genres.extend(_parse_genre_input(row[0]))
    except Exception as exc:
        logger.debug("Artist tag cache read failed", artist=artist, error=str(exc))

    return genres


def _artist_genres_from_musicbrainz(artist: str) -> list[str]:
    """MusicBrainz artist genres."""
    try:
        from services.enrichment.musicbrainz_service import get_shared_mb_client

        client = get_shared_mb_client()
        escaped = _escape_lucene(artist)
        results = client.search_artists(f'artist:"{escaped}"', limit=1) or []
        mbid = str((results[0] or {}).get("id") or "") if results else ""
        if not mbid:
            return []
        data = client.get_artist(mbid, inc="genres") or {}
        return [
            str(item.get("name"))
            for item in (data.get("genres") or [])
            if isinstance(item, dict) and item.get("name")
        ]
    except Exception as exc:
        logger.debug("MusicBrainz artist genre lookup failed", artist=artist, error=str(exc))
        return []


def _artist_genres_from_discogs(artist: str) -> list[str]:
    """Discogs artist genres (an artist-only query is artist-level)."""
    try:
        from helpers.config_helpers import get_config
        from api_clients.discogs import get_discogs_genres

        cfg = (get_config().get("api_integrations", {}) or {}).get("discogs", {}) or {}
        token = str(cfg.get("token") or "")
        if not token or not cfg.get("enabled", True):
            return []
        return list(get_discogs_genres("", artist, token=token, enabled=True) or [])
    except Exception as exc:
        logger.debug("Discogs artist genre lookup failed", artist=artist, error=str(exc))
        return []


def _artist_genres_from_lastfm(artist: str) -> list[str]:
    """Last.fm artist top tags."""
    try:
        from helpers.config_helpers import get_config

        cfg = (get_config().get("api_integrations", {}) or {}).get("lastfm", {}) or {}
        api_key = str(cfg.get("api_key") or "")
        if not cfg.get("enabled") or api_key in {
            "", "your_lastfm_api_key", "YOUR_API_KEY", "<your_api_key>"
        }:
            return []
        from api_clients.lastfm import LastFmClient

        tags = LastFmClient(api_key).get_artist_top_tags(artist, limit=15) or []
        names = [
            str(tag.get("name") or "").strip()
            for tag in tags
            if isinstance(tag, dict) and str(tag.get("name") or "").strip()
        ]
        if names:
            _cache_lastfm_artist_tags(artist, names)
        return names
    except Exception as exc:
        logger.debug("Last.fm artist genre lookup failed", artist=artist, error=str(exc))
        return []


def _cache_lastfm_artist_tags(artist: str, names: list[str]) -> None:
    """Store Last.fm artist tags on the artist row, only when it has none."""
    if not artist or not names:
        return
    try:
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE artists SET lastfm_artist_tags = :tags "
                    "WHERE LOWER(TRIM(name)) = LOWER(TRIM(:artist)) "
                    "  AND (lastfm_artist_tags IS NULL OR TRIM(lastfm_artist_tags) = '')"
                ),
                {"tags": json.dumps(names, ensure_ascii=False), "artist": artist},
            )
    except Exception as exc:
        logger.debug("Could not cache Last.fm artist tags", artist=artist, error=str(exc))


def _escape_lucene(value: str) -> str:
    """Reuse the shared Lucene escaper (a raw quote would break the query)."""
    try:
        from api_clients.musicbrainz_http import escape_lucene_special_chars

        return escape_lucene_special_chars(value)
    except Exception:
        return value.replace('"', "")


def _merge_artist_genre_sources(
    sources: dict[str, list[str]], max_genres: int = 2
) -> list[str]:
    """Rank artist-level candidates: source PRIORITY first, then vote order.

    ⚠️ EVERY VALUE GOES THROUGH THE SAME CLASSIFIER AS TRACK EVIDENCE.

    Reported: artist fallback produced identical WRONG pairs across unrelated
    artists — coldwave+gothic rock on ~30 punk bands, metalcore+speed metal on
    metal bands, black metal+death metal on Rammstein/Ozzy/Rob Zombie,
    Atmospheric+musiques de Noël on Christmas artists. The old filter here was
    only ``is_junk_genre``/``is_admin_genre``, which let MOODS (Atmospheric,
    Energetic, Dark), GEOGRAPHY (Australian, Danish), audience tags (female
    vocalists) and source artefacts (5+ Wochen, Chart, Eurovision, South Korea,
    video games) through as if they were genres.

    ``classify_vocabulary_value`` is the single authority the track pipeline
    already uses, so a value that cannot name a track's genre can no longer name
    an artist's either.
    """
    ranked: list[str] = []
    seen: set[str] = set()
    junk_enabled = _junk_filter_enabled()

    def _classify(name: str) -> str:
        try:
            from services.enrichment.genre_vocabulary import get_vocabulary

            return str(get_vocabulary().classify(name).kind or "").strip().lower()
        except Exception:
            return ""

    #: The classifier's genre kind, resolved lazily with the classifier so this
    #: module does not depend on the vocabulary module at import time.
    try:
        from services.enrichment.genre_vocabulary import KIND_GENRE as _KIND_GENRE
    except Exception:
        _KIND_GENRE = "genre"

    for source in _ARTIST_GENRE_SOURCE_ORDER:
        for raw in sources.get(source) or []:
            name = str(raw or "").strip()
            if not name or is_junk_genre(name, enabled=junk_enabled) or is_admin_genre(name):
                continue
            # Only a GENRE may fill an artist-fallback slot. A mood, geography,
            # attribute, content or junk value is never one.
            if _classify(name) != _KIND_GENRE:
                continue
            if not is_playlist_pool_genre(name):
                continue
            key = normalize_genre_for_vote(name)
            if not key or key in seen:
                continue
            seen.add(key)
            ranked.append(name)
            if len(ranked) >= max_genres:
                return ranked

    return ranked


def fallback_genres_for_artist(
    artist: str,
    *,
    exclude_track_id: str = "",
    exclude_album: str = "",
    max_genres: int = 2,
) -> list[str]:
    """Genres for the PERFORMER, for a VA track that has none of its own.

    ``exclude_album`` is the compilation being synced. The artist's genre
    evidence is read from its OTHER albums, never from sibling tracks on this
    one — otherwise a sparse VA track borrowed whatever its neighbours on the
    compilation carried.
    """
    artist = str(artist or "").strip()
    if not artist:
        return []

    try:
        from helpers.normalization_service import is_track_artist_placeholder

        if is_track_artist_placeholder(artist):
            return []
    except Exception:
        pass

    # The excluded album changes the answer, so it is part of the cache key.
    key = f"{artist.casefold()}::{str(exclude_album or '').casefold()}"
    with _ARTIST_GENRE_FALLBACK_LOCK:
        cached = _ARTIST_GENRE_FALLBACK_CACHE.get(key)
        if cached is not None:
            _ARTIST_GENRE_FALLBACK_CACHE.move_to_end(key)
            return list(cached)

    sources: dict[str, list[str]] = {}
    # ⭐⭐ EXTERNAL ARTIST-LEVEL EVIDENCE ONLY.
    #
    # Reported: the fallback produced identical WRONG pairs on unrelated
    # artists, most flagged ``from_local=True``. The local branch read
    # ``tracks.genres`` for the artist's other albums — but that column holds
    # POPULARR-GENERATED output, so the fallback was re-feeding Popularr's own
    # (often wrong) answers back into the next calculation, and a VA/compilation
    # row's blend leaked onto every performer on it.
    #
    # Popularr output is not evidence. Only provider ARTIST metadata may seed a
    # fallback; when none exists the correct answer is "no fallback", not "the
    # last thing we wrote".
    sources["musicbrainz"] = _artist_genres_from_musicbrainz(artist)
    sources["discogs"] = _artist_genres_from_discogs(artist)
    sources["lastfm"] = _artist_genres_from_lastfm(artist)

    resolved = _merge_artist_genre_sources(sources, max_genres=max_genres)

    # ⭐ A FAILURE IS CACHED TOO. Reported: "Korn resolves ~25 times with
    # differing results; Nirvana returns two different pairs." The empty answer
    # was never stored, so every track re-ran the provider lookups and could see
    # a different provider snapshot each time. Caching the empty list makes the
    # SAME input give the SAME answer for the whole run.
    with _ARTIST_GENRE_FALLBACK_LOCK:
        _ARTIST_GENRE_FALLBACK_CACHE[key] = list(resolved)
        _ARTIST_GENRE_FALLBACK_CACHE.move_to_end(key)
        while len(_ARTIST_GENRE_FALLBACK_CACHE) > _ARTIST_GENRE_FALLBACK_MAX:
            _ARTIST_GENRE_FALLBACK_CACHE.popitem(last=False)
    if resolved:
        logger.info(
            "Artist genre fallback resolved",
            artist=artist,
            genres=resolved,
            source="external",
        )
    else:
        logger.debug("Artist genre fallback empty", artist=artist)
    return resolved


def _genre_spelling_canon(value: Any) -> list[str]:
    """Genre names reduced to bare letters/digits, so ``Hip Hop`` == ``hip-hop``."""
    from services.metadata.metadata_proposal_service import _genre_names

    return sorted(
        "".join(ch for ch in name.casefold() if ch.isalnum())
        for name in _genre_names(value)
        if name
    )


def _same_genre_value(existing: Any, proposed: str) -> bool:
    """True when the track already carries these genres, in any spelling."""
    try:
        from services.metadata.metadata_proposal_service import _genre_sets_equal

        if _genre_sets_equal(existing, proposed):
            return True
        return _genre_spelling_canon(existing) == _genre_spelling_canon(proposed)
    except Exception:
        return str(proposed).strip().casefold() == str(existing or "").strip().casefold()


def various_artists_final_genres(
    tracks: list[dict[str, Any]],
    album: str = "",
    *,
    allow_external_fallback: bool = True,
) -> dict[str, list[str]]:
    """Each VA track's genres from its OWN sources (no DB writes).

    The pure half of ``sync_various_artists_track_genres`` so the genre RESYNC
    can ask the same question without writing, and cannot drift from it.

    ``allow_external_fallback=False`` makes the resync's "stored evidence only"
    promise true: a track with no provider evidence is left alone instead of
    triggering live MusicBrainz/Discogs/Last.fm artist lookups during a
    70k-track walk.
    """
    out: dict[str, list[str]] = {}
    for track in tracks or []:
        track_id = track.get("id")
        if not track_id:
            continue
        source_map = va_track_source_map(track)
        source_keys = list(source_map)
        if source_map:
            source_map = {f"{k}@track": v for k, v in source_map.items()}
            top_genres = aggregate_genres(
                source_map,
                max_genres=_genre_track_limit(),
                context_title=str(track.get("title") or ""),
                context_album=str(album or ""),
                nav_genres=None,
                row=track,
            )
        elif allow_external_fallback:
            top_genres = fallback_genres_for_artist(
                str(track.get("artist") or ""),
                exclude_track_id=str(track_id),
                exclude_album=str(album or ""),
            )
        else:
            top_genres = []
        if top_genres:
            # A family change needs exact recording identity + two independent
            # source groups; a compilation blend alone is not enough.
            _reject = family_change_rejection(
                current_genres=track.get("genres"),
                proposed_genres=top_genres,
                source_keys=source_keys,
                recording_mbid=track.get("recording_mbid"),
                isrc=track.get("isrc"),
            )
            if _reject:
                logger.debug(
                    "VA genre family change rejected",
                    track_id=str(track_id),
                    reason=_reject,
                    artist=str(track.get("artist") or ""),
                )
                continue
            out[str(track_id)] = list(top_genres)
    return out


def sync_various_artists_track_genres(
    tracks: list[dict[str, Any]], album: str = ""
) -> int:
    """Give each track of a VA compilation the genres ITS OWN sources rate."""
    import json as _json
    from services.enrichment.genre_finalise import finalise_genres, source_map_for_row

    pending_updates: list[tuple[dict[str, Any], Any, str, str, str]] = []

    for track in tracks:
        track_id = track.get("id")
        if not track_id:
            continue

        source_map = va_track_source_map(track)
        source_keys = list(source_map)
        if source_map:
            source_map = {f"{k}@track": v for k, v in source_map.items()}
            top_genres = aggregate_genres(
                source_map,
                max_genres=_genre_track_limit(),
                context_title=str(track.get("title") or ""),
                context_album=str(album or ""),
                nav_genres=None,
                release_types=(),
                row=track,
                album_context={"album": str(album or "")},
            )
            origin = "own sources"
        else:
            top_genres = fallback_genres_for_artist(
                str(track.get("artist") or ""),
                exclude_track_id=str(track_id),
                exclude_album=str(album or ""),
            )
            origin = "track artist"

        if not top_genres:
            continue

        # A genuine user edit is preserved; a family change needs exact
        # recording identity + two independent source groups.
        if str(track.get("genre_source") or "").strip().casefold() == "user_manual":
            continue
        _reject = family_change_rejection(
            current_genres=track.get("genres"),
            proposed_genres=top_genres,
            source_keys=source_keys,
            recording_mbid=track.get("recording_mbid"),
            isrc=track.get("isrc"),
        )
        if _reject:
            logger.debug(
                "VA genre family change rejected",
                track_id=str(track_id),
                reason=_reject,
                artist=str(track.get("artist") or ""),
            )
            continue

        _final = finalise_genres(
            top_genres,
            row=track,
            album_context={"album": str(album or "")},
            source_map=source_map_for_row(track),
            track_title=str(track.get("title") or ""),
        )
        top_genres = list(_final.get("genres") or [])
        if not top_genres:
            continue
        genres_str = ", ".join(top_genres)
        if _same_genre_value(track.get("genres"), genres_str):
            continue
        groups_json = _json.dumps(
            _final.get("genre_source_groups") or {}, ensure_ascii=False
        )
        pending_updates.append((track, track_id, genres_str, origin, groups_json))

    if not pending_updates:
        return 0

    updated = 0
    from services.enrichment.genre_diagnostics import (
        DIAGNOSTIC_SQL_SET,
        diagnostic_params,
    )

    batch_params = []
    for _track, _track_id, _genres_str, _origin, _groups in pending_updates:
        _param = diagnostic_params(_track, _genres_str)
        _param["genres"] = _genres_str
        _param["track_id"] = _track_id
        _param["genre_source_groups"] = _groups
        batch_params.append(_param)

    try:
        with db_session() as session:
            session.execute(
                text(
                    "UPDATE tracks SET genres = :genres, "
                    "genre_source = 'popularr_generated', "
                    "genre_source_groups = :genre_source_groups, "
                    + DIAGNOSTIC_SQL_SET
                    + " WHERE id = :track_id"
                ),
                batch_params,
            )
        for track, track_id, genres_str, origin, groups in pending_updates:
            track["genres"] = genres_str
            track["genre_source"] = "popularr_generated"
            track["genre_source_groups"] = json.loads(groups) if groups else {}
            updated += 1
            if origin == "track artist":
                logger.debug(
                    "Various-artist track genre set from its artist",
                    track_id=track_id,
                    artist=str(track.get("artist") or ""),
                    genres=genres_str,
                )
    except Exception as batch_exc:
        logger.debug("Batch VA genre update failed, falling back to per-row", error=str(batch_exc))
        for track, track_id, genres_str, origin, groups in pending_updates:
            try:
                with db_session() as session:
                    session.execute(
                        text(
                            "UPDATE tracks SET genres = :genres, "
                            "genre_source = 'popularr_generated', "
                            "genre_source_groups = :genre_source_groups, "
                            + DIAGNOSTIC_SQL_SET
                            + " WHERE id = :track_id"
                        ),
                        {
                            **diagnostic_params(track, genres_str),
                            "genres": genres_str,
                            "genre_source_groups": groups,
                            "track_id": track_id,
                        },
                    )
                track["genres"] = genres_str
                track["genre_source"] = "popularr_generated"
                track["genre_source_groups"] = json.loads(groups) if groups else {}
                updated += 1
                if origin == "track artist":
                    logger.debug(
                        "Various-artist track genre set from its artist",
                        track_id=track_id,
                        artist=str(track.get("artist") or ""),
                        genres=genres_str,
                    )
            except Exception as exc:
                logger.debug(
                    "Various-artist track genre sync failed",
                    track_id=track_id, error=str(exc),
                )

    if updated:
        logger.info(
            "Synced various-artist track genres",
            album=album, tracks=len(tracks), updated=updated,
        )
    return updated


def sync_confident_genres(
    artist: str,
    album: str,
    source_map: dict[str, Any],
    nav_genres: Any = None,
    max_genres: int = 2,
    context_title: str = "",
    context_album: str = "",
) -> list[str]:
    top = aggregate_genres(
        source_map,
        max_genres=max_genres,
        context_title=context_title or artist,
        context_album=context_album or album,
        nav_genres=nav_genres,
    )
    try:
        from services.enrichment.genre_finalise import finalise_genres

        _final = finalise_genres(
            top,
            album_context={"album": context_album or album},
            release_types=(),
            source_map=source_map,
            track_title=context_title or artist,
        )
        top = list(_final.get("genres") or [])
        _groups = json.dumps(_final.get("genre_source_groups") or {}, ensure_ascii=False)
    except Exception:
        _groups = "{}"

    try:
        with db_session() as session:
            result = session.execute(
                text(
                    "UPDATE tracks SET genres = :genres_str, "
                    "genre_source = 'popularr_generated', "
                    "genre_source_groups = :genre_source_groups "
                    "WHERE COALESCE(NULLIF(album_artist, ''), artist) = :artist AND album = :album"
                ),
                {
                    "genres_str": ", ".join(top),
                    "genre_source_groups": _groups,
                    "artist": artist,
                    "album": album,
                },
            )
        logger.info(
            "Synced confident genres, cleared prior values",
            artist=artist,
            album=album,
            updated_rows=getattr(result, "rowcount", None),
            genres=top,
        )
    except Exception as e:
        logger.debug("Failed to sync confident genres to DB", artist=artist, album=album, error=str(e))

    return top


def adjust_genres(genres: list[str], artist_is_metal: bool = False) -> list[str]:
    adjusted = []
    for g in genres:
        g_lower = g.lower()

        if g_lower == "goth rock":
            g = "Gothic rock"
            g_lower = "gothic rock"
        elif g_lower in ("folk", "traditional folk", "folk music"):
            g = "Folk rock"
            g_lower = "folk rock"
        elif g_lower == "hip hop":
            g = "Hip-hop"
            g_lower = "hip-hop"

        if artist_is_metal:
            if g_lower in ("prog rock", "progressive rock", "prog"):
                adjusted.append("Progressive metal")
            elif g_lower == "folk rock":
                adjusted.append("Folk metal")
            elif g_lower in ("gothic rock", "goth", "gothic"):
                adjusted.append("Gothic metal")
            elif g_lower in ("industrial", "industrial rock"):
                adjusted.append("Industrial metal")
            else:
                adjusted.append(g)
        else:
            adjusted.append(g)

    adjusted = _suppress_generic_parents(adjusted)
    return list(dict.fromkeys(adjusted))


def enrich_genres_aggressively(artist_name: str, conn: Any = None, verbose: bool = False) -> set[str]:
    genres_collected: list[str] = []
    junk_enabled = _junk_filter_enabled()

    def _add_clean(raw_genres: list[str] | None, source: str) -> None:
        if not raw_genres:
            return
        kept = []
        for g in raw_genres:
            if not g:
                continue
            if is_junk_genre(g, enabled=junk_enabled) or is_admin_genre(g):
                logger.debug("Filtered out junk/admin genre tag", source=source, genre=g)
                continue
            kept.append(normalize_genre(g))

        if kept:
            genres_collected.extend(kept)
            if verbose:
                logger.info(f"{source} genres found", artist=artist_name, count=len(kept))

    try:
        from api_clients.audiodb import get_audiodb_genres
        _add_clean(get_audiodb_genres(artist_name), "AudioDB")
    except Exception as e:
        logger.debug("AudioDB genre lookup failed", artist=artist_name, error=str(e))

    try:
        from helpers.config_helpers import get_config
        lastfm_config = (get_config().get("api_integrations", {}) or {}).get("lastfm", {}) or {}
        api_key = str(lastfm_config.get("api_key") or "")
        if lastfm_config.get("enabled") and api_key not in {
            "", "your_lastfm_api_key", "YOUR_API_KEY", "<your_api_key>"
        }:
            from api_clients.lastfm import LastFmClient
            tags = LastFmClient(api_key).get_artist_top_tags(artist_name, limit=15) or []
            lastfm_genres = [
                str(tag.get("name") or "").strip()
                for tag in tags
                if isinstance(tag, dict)
            ]
            _add_clean([g for g in lastfm_genres if g], "Last.fm")
    except Exception as e:
        logger.debug("Last.fm genre lookup failed", artist=artist_name, error=str(e))

    cleaned = clean_conflicting_genres(genres_collected)[:3]

    if cleaned:
        try:
            from services.enrichment.genre_finalise import finalise_genres

            _final = finalise_genres(cleaned, row={"artist": artist_name})
            cleaned = list(_final.get("genres") or [])
            _groups = json.dumps(_final.get("genre_source_groups") or {}, ensure_ascii=False)
        except Exception:
            _groups = "{}"
        try:
            with db_session() as session:
                result = session.execute(
                    text(
                        "UPDATE tracks SET genres = :genres_str, "
                        "genre_source = 'popularr_generated', "
                        "genre_source_groups = :genre_source_groups "
                        "WHERE LOWER(TRIM(COALESCE(NULLIF(album_artist, ''), artist))) = LOWER(TRIM(:artist_name)) "
                        "  AND (genres IS NULL OR TRIM(genres) = '')"
                    ),
                    {
                        "genres_str": ", ".join(cleaned),
                        "genre_source_groups": _groups,
                        "artist_name": artist_name,
                    },
                )
            if verbose:
                logger.info(
                    "Updated tracks with enriched genres",
                    updated_rows=result.rowcount,
                    artist=artist_name,
                    genres_count=len(cleaned),
                )
        except Exception as e:
            logger.debug("Failed to update genres in DB", artist=artist_name, error=str(e))

    return set(cleaned)

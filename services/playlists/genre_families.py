"""Genre FAMILIES — the coarse bucket a genre playlist is grouped by (§3).

Why a second taxonomy
---------------------
``services/enrichment/genre_vocabulary.py`` answers "what genre is this?" at the
level the SELECTION engine needs (a few hundred canonical ids with parents and
specificities). A FAMILY answers a different question — "which of the twelve
coarse buckets does a playlist/covers/Christmas grouping use?" — and the
specification defines it as an ordered rule list, not as data in the vocabulary:

    Punk, Metal, Hip-Hop, Rock, Pop, Country, Jazz, Soul/Blues, Electronic,
    Folk, Classical, Children's   (and ``Unclassified`` when nothing matches)

⭐ ORDER IS THE ALGORITHM. ``Hardcore Punk`` contains both "punk" and "core", so
whichever rule runs first decides its family; the order below is exactly the
one the specification lists, and each rule is evaluated as "first match wins".
That is why this module does NOT simply read ``entry.family`` from the
vocabulary: the vocabulary's branches (``metal`` under ``rock``) are a
hierarchy, while a family is a FLAT bucket with its own precedence.

Where the config lives
----------------------
``genres.parent_overrides`` in ``config.yaml`` maps a genre to the genre that
decides its family::

    parent_overrides:
      Post-Punk: Alternative Rock

so ``Post-Punk`` is classified as ``Alternative Rock`` (Rock family) rather than
matching a rule on its own spelling. Equivalents are read through
:func:`helpers.config_helpers.get_genre_family_config`, which also accepts the
older ``genres.selection.parent_overrides`` spelling.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

#: The family display names. Stable strings — they appear in playlist names
#: ("Metal - Great Covers", "Folk Christmas") and in the report.
FAMILY_PUNK = "Punk"
FAMILY_METAL = "Metal"
FAMILY_HIP_HOP = "Hip-Hop"
FAMILY_ROCK = "Rock"
FAMILY_POP = "Pop"
FAMILY_COUNTRY = "Country"
FAMILY_JAZZ = "Jazz"
FAMILY_SOUL_BLUES = "Soul/Blues"
FAMILY_ELECTRONIC = "Electronic"
FAMILY_FOLK = "Folk"
FAMILY_CLASSICAL = "Classical"
FAMILY_CHILDRENS = "Children's"
FAMILY_UNCLASSIFIED = "Unclassified"

#: Every family, in rule order.
FAMILIES: tuple[str, ...] = (
    FAMILY_PUNK,
    FAMILY_METAL,
    FAMILY_HIP_HOP,
    FAMILY_ROCK,
    FAMILY_POP,
    FAMILY_COUNTRY,
    FAMILY_JAZZ,
    FAMILY_SOUL_BLUES,
    FAMILY_ELECTRONIC,
    FAMILY_FOLK,
    FAMILY_CLASSICAL,
    FAMILY_CHILDRENS,
)

#: Genres the specification names explicitly, as ``exact`` membership sets.
_PUNK_GENRES: frozenset[str] = frozenset({
    "punk", "punk rock", "skate punk", "street punk", "hardcore punk",
    "melodic hardcore", "pop punk", "anarcho punk", "horror punk",
    "celtic punk", "folk punk", "oi", "oi!", "crust punk", "d beat",
    "ska punk", "hardcore",
})

_EXACT_FAMILY: dict[str, str] = {
    # Metal
    "djent": FAMILY_METAL,
    # Hip-Hop
    "grime": FAMILY_HIP_HOP,
    "trap": FAMILY_HIP_HOP,
    # Rock
    "grunge": FAMILY_ROCK,
    "post grunge": FAMILY_ROCK,
    "emo": FAMILY_ROCK,
    "shoegaze": FAMILY_ROCK,
    "new wave": FAMILY_ROCK,
    "brit pop": FAMILY_ROCK,
    # Pop
    "k pop": FAMILY_POP,
    "synthpop": FAMILY_POP,
    "disco": FAMILY_POP,
    # Country
    "bluegrass": FAMILY_COUNTRY,
    "americana": FAMILY_COUNTRY,
    # Jazz
    "swing": FAMILY_JAZZ,
    "big band": FAMILY_JAZZ,
    "lounge": FAMILY_JAZZ,
    "easy listening": FAMILY_JAZZ,
    "traditional pop": FAMILY_JAZZ,
    # Soul / Blues
    "funk": FAMILY_SOUL_BLUES,
    # Electronic
    "electronic": FAMILY_ELECTRONIC,
    "electro": FAMILY_ELECTRONIC,
    "ebm": FAMILY_ELECTRONIC,
    "techno": FAMILY_ELECTRONIC,
    "house": FAMILY_ELECTRONIC,
    "industrial": FAMILY_ELECTRONIC,
    "trance": FAMILY_ELECTRONIC,
    "ambient": FAMILY_ELECTRONIC,
    "breakbeat": FAMILY_ELECTRONIC,
    "big beat": FAMILY_ELECTRONIC,
    "synthwave": FAMILY_ELECTRONIC,
    "downtempo": FAMILY_ELECTRONIC,
    "idm": FAMILY_ELECTRONIC,
    "edm": FAMILY_ELECTRONIC,
    # Folk
    "celtic": FAMILY_FOLK,
    "medieval": FAMILY_FOLK,
    "neofolk": FAMILY_FOLK,
    # Classical
    "choral": FAMILY_CLASSICAL,
    "orchestral": FAMILY_CLASSICAL,
    "opera": FAMILY_CLASSICAL,
    # Children's
    "children s music": FAMILY_CHILDRENS,
    "childrens music": FAMILY_CHILDRENS,
}

#: Substring rules, checked in the specification's order after the exact sets.
#: ``(token, family)`` — a genre whose normalised form CONTAINS ``token``.
_CONTAINS_RULES: tuple[tuple[str, str], ...] = (
    ("hip hop", FAMILY_HIP_HOP),
    ("hip-hop", FAMILY_HIP_HOP),
    ("rap", FAMILY_HIP_HOP),
)

#: The shipped ``genres.parent_overrides`` (§1).
DEFAULT_PARENT_OVERRIDES: dict[str, str] = {
    "Post-Punk": "Alternative Rock",
    "Post-Punk Revival": "Alternative Rock",
    "Dance-Punk": "Alternative Rock",
    "Punk Blues": "Blues Rock",
    "Coldwave": "Alternative Rock",
    "Gothic Rock": "Alternative Rock",
}

#: The BROAD genres whose playlist membership is governed by §4.1's family rule
#: rather than by simple presence.
BROAD_GENRES: frozenset[str] = frozenset({
    "rock", "metal", "pop", "hardcore", "industrial", "electronic", "folk",
    "alternative rock",
})

#: The Punk/Punk Rock pair, which §4.1 gives its own rule.
_PUNK_PLURAL = frozenset({"punk", "punk rock"})


def normalize_genre_name(value: Any) -> str:
    """Comparison key for a genre name: casefolded, diacritics and punctuation
    removed, ``-`` folded to a space.

    ``"Synth-Pop"``, ``"Synth Pop"`` and ``"SYNTHPOP"`` all have to reach the
    same rules, which is why punctuation is stripped rather than preserved.
    """
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.replace("\u2010", "-").replace("\u2011", "-").replace("\u2012", "-")
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _override_lookup(parent_overrides: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (parent_overrides or {}).items():
        norm_key = normalize_genre_name(key)
        norm_value = str(value or "").strip()
        if norm_key and norm_value:
            out[norm_key] = norm_value
    return out


def _classify_once(
    genre: str,
    overrides: dict[str, str],
    *,
    _depth: int = 0,
) -> str | None:
    """The family of ONE genre, applying the rule order. ``None`` = no match."""
    norm = normalize_genre_name(genre)
    if not norm:
        return None

    # 1. parent_overrides — a genre re-pointed at the genre that decides it.
    override = overrides.get(norm)
    if override and _depth < 4:
        # The override's target is itself classified, so "Post-Punk ->
        # Alternative Rock" resolves through the Rock rules.
        return _classify_once(override, overrides, _depth=_depth + 1)

    # 2. Punk — checked FIRST: "Hardcore Punk" must not fall into Metal.
    if norm in _PUNK_GENRES:
        return FAMILY_PUNK

    # 3. Metal — contains "metal", or ends in "core" (the punk list is already
    #    excluded above), or is Djent.
    if "metal" in norm:
        return FAMILY_METAL
    if norm.endswith("core"):
        return FAMILY_METAL
    if norm in _EXACT_FAMILY and _EXACT_FAMILY[norm] == FAMILY_METAL:
        return FAMILY_METAL

    # 4. Hip-Hop — contains hip-hop/rap, or is Grime/Trap.
    for token, family in _CONTAINS_RULES:
        if token in norm:
            return family
    if _EXACT_FAMILY.get(norm) == FAMILY_HIP_HOP:
        return FAMILY_HIP_HOP

    # 5. Rock — contains "rock", or one of the named rock genres.
    if "rock" in norm:
        return FAMILY_ROCK
    if _EXACT_FAMILY.get(norm) == FAMILY_ROCK:
        return FAMILY_ROCK

    # 6. Pop — contains "pop", or K-Pop/Synthpop/Disco.
    if "pop" in norm:
        return FAMILY_POP
    if _EXACT_FAMILY.get(norm) == FAMILY_POP:
        return FAMILY_POP

    # 7. Country.
    if "country" in norm:
        return FAMILY_COUNTRY
    if _EXACT_FAMILY.get(norm) == FAMILY_COUNTRY:
        return FAMILY_COUNTRY

    # 8. Jazz.
    if "jazz" in norm:
        return FAMILY_JAZZ
    if _EXACT_FAMILY.get(norm) == FAMILY_JAZZ:
        return FAMILY_JAZZ

    # 9. Soul/Blues — soul, r&b, gospel, blues, Funk.
    for token in ("soul", "r b", "rb", "gospel", "blues"):
        if token in norm:
            return FAMILY_SOUL_BLUES
    if _EXACT_FAMILY.get(norm) == FAMILY_SOUL_BLUES:
        return FAMILY_SOUL_BLUES

    # 10. Electronic.
    if _EXACT_FAMILY.get(norm) == FAMILY_ELECTRONIC:
        return FAMILY_ELECTRONIC

    # 11. Folk.
    if "folk" in norm:
        return FAMILY_FOLK
    if _EXACT_FAMILY.get(norm) == FAMILY_FOLK:
        return FAMILY_FOLK

    # 12. Classical.
    if "classical" in norm:
        return FAMILY_CLASSICAL
    if _EXACT_FAMILY.get(norm) == FAMILY_CLASSICAL:
        return FAMILY_CLASSICAL

    # 13. Children's.
    if _EXACT_FAMILY.get(norm) == FAMILY_CHILDRENS:
        return FAMILY_CHILDRENS

    return None


def classify_family(
    genre: Any,
    *,
    parent_overrides: dict[str, Any] | None = None,
) -> str | None:
    """The family of one genre, or ``None`` when no rule matches.

    ``None`` (rather than ``Unclassified``) so a caller can tell "this genre has
    no family" from "this track has no genres at all"; the playlist-level answer
    below folds both to ``Unclassified``.
    """
    overrides = _override_lookup(
        DEFAULT_PARENT_OVERRIDES if parent_overrides is None else parent_overrides
    )
    return _classify_once(str(genre or ""), overrides)


def family_of(genre: Any, *, parent_overrides: dict[str, Any] | None = None) -> str:
    """``classify_family`` with the ``Unclassified`` fallback."""
    return classify_family(genre, parent_overrides=parent_overrides) or FAMILY_UNCLASSIFIED


def playlist_family(
    genres: Iterable[Any],
    *,
    parent_overrides: dict[str, Any] | None = None,
    considered: int = 3,
) -> str:
    """The family a PLAYLIST for this track is filed under (§3).

    "Family = most common family across up to 3 music genres; ties first listed
    genre. No music → Unclassified."

    ⚠️ ``considered`` IS THE MUSIC-GENRE WINDOW, NOT THE RAW LIST. The caller
    passes MUSIC genres only (tags are never counted), and only the first three
    of those may decide — the same window the genre playlists use.
    """
    families: list[str] = []
    for genre in list(genres or [])[: max(0, int(considered))]:
        family = classify_family(genre, parent_overrides=parent_overrides)
        if family:
            families.append(family)
    if not families:
        return FAMILY_UNCLASSIFIED

    counts: dict[str, int] = {}
    for family in families:
        counts[family] = counts.get(family, 0) + 1
    best = max(counts.values())
    # Ties resolve to the FIRST LISTED genre, which is what the spec says and
    # what makes the answer deterministic for an unordered pool.
    for family in families:
        if counts[family] == best:
            return family
    return families[0]


def is_broad_genre(genre: Any) -> bool:
    """Is this one of §4.1's broad genres (family rule instead of presence)?"""
    return normalize_genre_name(genre) in {
        normalize_genre_name(g) for g in BROAD_GENRES
    }


def is_punk_plural(genre: Any) -> bool:
    """Is this ``Punk`` or ``Punk Rock`` (which §4.1 treats as one key)?"""
    return normalize_genre_name(genre) in _PUNK_PLURAL


def punk_family_genre_count(
    genres: Iterable[Any],
    *,
    parent_overrides: dict[str, Any] | None = None,
) -> int:
    """How many of *genres* are Punk-family. Used by the §4.1 Punk rule."""
    return sum(
        1
        for genre in genres or []
        if classify_family(genre, parent_overrides=parent_overrides) == FAMILY_PUNK
    )

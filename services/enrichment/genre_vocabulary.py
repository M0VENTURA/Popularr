"""Canonical genre/mood/geography/attribute vocabulary, and the classifier.

Why this exists
---------------
Genre aggregation used to compare raw source strings directly, so the three slots
were contested by things that are not genres at all — moods (`dark`,
`aggressive`), geography (`Australian`, `German`), performance attributes
(`live`, `cover`) and source artefacts (`Billboard Hot 100`) — alongside broad
parents (`rock`) and precise subgenres (`melodic death metal`). That is the
reported problem: **the selection stage was happening too early.** Nothing had
first asked "what KIND of value is this?".

This module answers that question, and gives every value a stable canonical
identity so four spellings of one genre become four pieces of evidence for one
genre rather than four competing entries.

Vocabulary storage
------------------
The vocabulary is DATA, not code:

* ``services/enrichment/genre_vocabulary.json`` — the shipped default, tracked in
  git so a change to it is reviewable.
* ``<config_dir>/genre_vocabulary.json`` — a user's edits from the Config page.
  It takes precedence, so a repo update never clobbers them.

The Config page edits the override and offers a reset back to the default. Both
are validated on load AND on save, because a malformed vocabulary would otherwise
fail silently at scan time.
"""

from __future__ import annotations

import copy
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

import structlog

# The canonical token parser lives with the classification helpers. Imported at
# module level (not inside the function) because there is no cycle:
# ``album_classification_service`` imports only json/re/structlog and
# ``helpers.normalization_service`` — it does NOT import this module.
from services.catalog.album_classification_service import iter_genre_tokens

logger = structlog.get_logger(__name__)

#: The shipped default, beside this module.
DEFAULT_VOCABULARY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "genre_vocabulary.json"
)

#: The user's override, in the config volume so it survives a container rebuild.
OVERRIDE_FILE_NAME = "genre_vocabulary.json"

#: Kinds a value can be classified as. ``genre`` is the ONLY kind that competes
#: for a genre slot; the rest are recognised so they can be excluded from it.
KIND_GENRE = "genre"
KIND_MOOD = "mood"
KIND_GEOGRAPHY = "geography"
KIND_ATTRIBUTE = "attribute"
KIND_CONTENT = "content"
KIND_JUNK = "junk"
KIND_UNKNOWN = "unknown"

#: How deep a chain of parents is followed before giving up. A cycle in a
#: hand-edited vocabulary must not hang the scan.
_MAX_PARENT_DEPTH = 12


def normalize_token(value: Any) -> str:
    """The lookup key for a raw value.

    NFKC → casefold → unify dash/underscore/slash variants to space → collapse
    whitespace → strip. Display text keeps its Unicode and punctuation; only
    the match key is folded.
    """
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    text = text.casefold().strip()
    text = re.sub(r"[\u2010-\u2015\u2212\-_/\\]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def values_are_alphabetical(values: Any) -> bool:
    """True when a provider returned an alphabetically sorted tag list.

    MusicBrainz/ListenBrainz tag arrays arrive sorted by name, not by
    popularity. Feeding that order into rank-decay made whichever genre sorts
    first look like the strongest evidence — e.g. "alternative rock" beat
    "pop" purely because ``a`` precedes ``p``.
    """
    tokens = [normalize_token(value) for value in values or []]
    tokens = [token for token in tokens if token]
    return len(tokens) >= 4 and tokens == sorted(tokens)


@dataclass(frozen=True)
class GenreScope:
    """Which evidence may create one genre, and whether it takes a slot.

    ⭐ THIS USED TO BE SILENTLY DISCARDED. A v4 vocabulary can carry a ``scope``
    block per genre and the loader had no field for it, so these rules were
    parsed away on load and never applied:

    * ``soundtrack`` / ``film_score`` / ``video_game_music`` declare
      ``require_confirmation: true`` with ``confirm_release_types: ["Soundtrack"]``
      — they must NOT be reachable from a track tag alone. Probed before this
      fix: three track-level "Soundtrack" tags on a plain album produced
      ``Soundtrack`` as a final genre.
    * ``christmas`` / ``comedy`` / ``soundtrack`` declare ``slot: "marker"`` —
      written on top of the selected genres, never consuming a Maximum Genres
      slot. Markers were previously only the hardcoded ``_FILTER_TAGS`` in
      Python, so a vocabulary could not change them.

    An EMPTY ``levels`` means "the vocabulary declares nothing here", not "no
    levels allowed" — the policy default applies.
    """

    #: Evidence levels that may create this genre (``track``/``album``/``artist``).
    levels: tuple[str, ...] = ()
    #: ``genre`` (default) or ``marker`` (never uses a Maximum Genres slot).
    slot: str = "genre"
    #: MusicBrainz release-group secondary types that confirm it.
    confirm_release_types: tuple[str, ...] = ()
    #: Regexes against the ALBUM title that confirm it.
    confirm_album_title_patterns: tuple[str, ...] = ()
    #: Regexes against the TRACK title that confirm it.
    confirm_title_patterns: tuple[str, ...] = ()
    #: ``True`` = rejected unless one of the confirm rules above matches.
    require_confirmation: bool = False
    #: Artist-level evidence only counts with at least this many source groups.
    artist_requires_min_sources: int = 0

    @property
    def is_marker(self) -> bool:
        return self.slot == "marker"

    @property
    def is_default(self) -> bool:
        """True when nothing was declared, i.e. the policy default applies."""
        return not (
            self.levels
            or self.confirm_release_types
            or self.confirm_album_title_patterns
            or self.confirm_title_patterns
            or self.require_confirmation
            or self.artist_requires_min_sources
            or self.is_marker
        )


#: The scope a genre gets when the vocabulary declares none for it.
DEFAULT_GENRE_SCOPE = GenreScope()


@dataclass(frozen=True)
class GenreEntry:
    """One canonical genre."""

    id: str
    display: str
    #: Broader genres. A LIST, not one value: the domain has multi-inheritance
    #: and the report's own rules need it — ``folk metal`` is both metal and
    #: folk, ``synthpop`` is both pop and electronic. With a single parent one
    #: of each pair's stated condensation rules could not work at all.
    parents: tuple[str, ...]
    specificity: int
    family: str
    aliases: tuple[str, ...]
    #: Which evidence may create it, and whether it takes a slot.
    scope: GenreScope = DEFAULT_GENRE_SCOPE
    #: Genres that REPLACE this one when they are also selected.
    #:
    #: ⭐ A DATA-DRIVEN redundancy list, declared per genre rather than inferred
    #: from the hierarchy. The ancestry walk cannot see these relationships: a
    #: ``Nu Metal`` track does not need ``Heavy Metal`` restating the umbrella it
    #: descends from, but ``heavy_metal`` is not an ANCESTOR of ``nu_metal`` in the
    #: graph (they meet at ``metal``). This list is the collection's own statement
    #: of which names stop being informative once a narrower one lands.
    #:
    #: Direction matters: the list belongs to the genre that LOSES. If any listed
    #: id is also selected, this entry is dropped.
    redundant_with: tuple[str, ...] = ()

    #: A TRACK or ALBUM level tag may create this genre without a second
    #: independent source group.
    #:
    #: ⚠️ NOT A BLANKET EXEMPTION. Measured on report 26, seven specific genres
    #: (Pagan Metal, Progressive Death Metal, Traditional Doom Metal, Epic Doom
    #: Metal, Celtic Metal, Melodic Metalcore, Viking Metal) lost 71-100% of their
    #: tracks to ``SINGLE_SOURCE``: the evidence exists, but MusicBrainz and
    #: ListenBrainz share ONE source group, so the two-group gate cannot see it.
    #:
    #: The exemption only fires when a DIFFERENT source group independently
    #: supports the genre's PARENT or FAMILY — e.g. MusicBrainz "Traditional Doom
    #: Metal" beside Discogs "Doom Metal". With no such support the candidate is
    #: gated exactly as before, so this cannot turn one lone tag into a genre.
    #: Artist-only evidence never qualifies, at either level.
    single_source_ok: bool = False

    #: Whether ``compose_component_genres`` may derive this genre from ALL of
    #: its ``parents``.
    #:
    #: ⚠️ ``parents`` is the hierarchy/multi-inheritance graph, NOT a recipe.
    #: ``Symphonic Power Metal`` really is Power Metal + Symphonic Metal, but
    #: ``Gypsy Punk`` (parents: punk, folk punk) and ``Phonk`` (hip hop,
    #: electronic) are distinct styles whose parents are ANCESTRY. Composing
    #: those turned every Folk Punk track into Gypsy Punk and every
    #: hip-hop/electronic track into Phonk.
    compose: bool = True

    #: Explicit component recipes for hybrids: every member must be selected
    #: (or represented by a selected descendant) for this genre to replace them.
    compose_from: tuple[tuple[str, ...], ...] = ()

    #: Resolve an ambiguous Discogs style using its parent Discogs genre.
    #: Keyed by parent genre text; ``default`` is the fallback target id.
    discogs_context: dict[str, str] = field(default_factory=dict)

    def ancestors(self, by_id: dict[str, "GenreEntry"]) -> list[str]:
        """Every ancestor id, nearest first. Breadth-first, cycle-safe, bounded."""
        chain: list[str] = []
        seen: set[str] = {self.id}
        frontier = [p for p in self.parents if p]
        for _ in range(_MAX_PARENT_DEPTH):
            if not frontier:
                break
            next_frontier: list[str] = []
            for parent in frontier:
                if parent in seen:
                    continue
                seen.add(parent)
                chain.append(parent)
                entry = by_id.get(parent)
                if entry is not None:
                    next_frontier.extend(p for p in entry.parents if p)
            frontier = next_frontier
        return chain

    def family_of(self, by_id: dict[str, "GenreEntry"]) -> str:
        """The nearest DECLARED family, starting with this entry's OWN.

        Declared rather than derived from the root, because ``metal`` sits under
        ``rock`` (so §9's "Rock + Death Metal -> Death Metal" works) while still
        being its own FAMILY — otherwise the family-slot limit would treat every
        rock and metal genre as one branch and cap them together.

        ⚠️ ``self.family`` is checked FIRST. The ancestor walk alone is not
        enough: ``metal`` declares family "metal" but its only ancestor is
        ``rock``, so skipping self returned **"rock"** for metal — the exact
        opposite of the branch it is meant to name. Production was accidentally
        safe because the sole call site is ``entry.family or
        entry.family_of(...)`` and ``metal`` declares its own family, so the
        ``or`` short-circuited — but the method's own docstring invites a direct
        call, and that call would have silently answered "rock".

        Ordering note: a genre with its own family ignores its parents', which is
        what lets ``metalcore`` be metal while still descending (also) from
        ``hardcore_punk``.
        """
        if self.family:
            return self.family
        for ancestor in self.ancestors(by_id):
            entry = by_id.get(ancestor)
            if entry is not None and entry.family:
                return entry.family
        chain = self.ancestors(by_id)
        return chain[-1] if chain else self.id


@dataclass(frozen=True)
class SimpleEntry:
    """A mood, attribute or content value — identified, but not a genre."""

    id: str
    display: str
    family: str


@dataclass(frozen=True)
class Classification:
    """What one raw value turned out to be."""

    kind: str
    #: Canonical id for a genre/mood/attribute; the normalised country/region
    #: NAME for geography; ``""`` for junk and unknown.
    canonical: str
    display: str
    family: str = ""
    specificity: int = 0


@dataclass(frozen=True)
class Vocabulary:
    genres: dict[str, GenreEntry] = field(default_factory=dict)
    genre_lookup: dict[str, str] = field(default_factory=dict)
    moods: dict[str, SimpleEntry] = field(default_factory=dict)
    mood_lookup: dict[str, str] = field(default_factory=dict)
    countries: dict[str, str] = field(default_factory=dict)
    regions: dict[str, str] = field(default_factory=dict)
    attributes: dict[str, str] = field(default_factory=dict)
    attribute_lookup: dict[str, str] = field(default_factory=dict)
    content: dict[str, str] = field(default_factory=dict)
    #: Values that are never a genre, mood, place or attribute. Dropped before
    #: scoring. ⭐ This block used to be discarded: a hand-written
    #: ``noise_values`` list had no effect, and values the junk HEURISTIC did
    #: not recognise ("alternative & punk", "folk, world, & country") reached
    #: the final genres anyway.
    noise_values: frozenset[str] = frozenset()
    source_path: str = ""
    is_override: bool = False
    errors: tuple[str, ...] = ()
    #: The ``tokenizer`` block: delimiter and protected-value configuration.
    #:
    #: ⭐ IN THE JSON SO IT IS EDITABLE, not hardcoded — the protected list is a
    #: statement about how THIS collection's sources spell things.
    tokenizer: dict[str, Any] = field(default_factory=dict)
    #: The ``evidence_policy`` block, verbatim.
    #:
    #: ⚠️ THIS WAS DISCARDED BY THE LOADER. The file documented a dozen selection
    #: rules — per-position evidence levels, artist-only limits, corroboration and
    #: dilution weights — and NOTHING read them, so edits there changed no
    #: behaviour at all. The settings builder now reads the keys it implements;
    #: this field is what carries them out of the file.
    evidence_policy: dict[str, Any] = field(default_factory=dict)
    #: Normalised Discogs style → context map (parent genre → target id).
    discogs_style_contexts: dict[str, dict[str, str]] = field(default_factory=dict)
    #: A human-readable note about how this vocabulary was obtained — a repaired
    #: override, or a fallback to the shipped default. The dashboard shows it so
    #: a silent recovery is still visible.
    notice: str = ""
    #: The shipped vocabulary version the user override was based on.
    base_version: int | None = None
    #: The version of the shipped vocabulary currently on disk.
    shipped_version: int | None = None
    #: ``shipped``, ``diff`` (base-versioned user overrides), or ``legacy_full``.
    override_format: str = "shipped"
    #: Human-readable conflicts between the user override and the shipped base.
    conflicts: tuple[str, ...] = ()

    def is_noise_value(self, raw: Any) -> bool:
        """True when ``raw`` is listed in the vocabulary's ``noise_values``.

        Matched on the NORMALISED token, so a punctuation difference between the
        list and a provider's spelling ("1–4 wochen" vs "1-4 wochen") still
        matches. Only exact normalised equality counts: a substring test would
        drop "folk" because "folk, world" was listed.

        ⚠️⚠️ A NOISE ENTRY MUST NOT SHADOW A REAL GENRE.

        ``noise_values`` lists Discogs' compound fragments to drop — "& country",
        "alternative & punk", "folk, world, & country". Those exist because the
        provider's "Folk, World, & Country" must not become three genres. But
        normalisation strips punctuation, so "& country" normalises to the SAME
        key as the real genre "Country" (id ``country``), and "alternative & punk"
        to the same key as ``alternative_punk``.

        A plain normalised-equality test therefore deleted the genres themselves:
        every track whose provider said "Country" lost it, and the surviving
        columns showed Country tracks with only Folk. Measured on the reviewed
        collection: 95 rows carried a real "Country" in their final genres and
        318 rows still carried noise fragments, i.e. the filter was misfiring in
        both directions.

        The discriminator is the punctuation that makes the entry noise in the
        first place. A colliding entry matches ONLY when the raw value actually
        carries a separator ("& country"); a clean genre name ("Country") does
        not, and classifies normally.
        """
        if not self.noise_values:
            return False
        key = normalize_token(raw)
        if key not in self.noise_values:
            return False
        if key in self.genre_lookup:
            # Only the punctuated artifact is noise; the bare name is the genre.
            return bool(re.search(r"[^A-Za-z0-9\s]", str(raw)))
        return True

    def classify(self, raw: Any) -> Classification:
        """Classify one raw value.

        ⚠️ ORDER IS LOAD-BEARING. A genre is matched FIRST, because the vocabulary
        deliberately contains words that are also moods or activities —
        ``ambient``, ``chillout``, ``dark ambient``, ``dream pop``. Running the
        mood map first would reclassify real genres as moods and delete them from
        every track's tags.
        """
        key = normalize_token(raw)
        if not key:
            return Classification(KIND_UNKNOWN, "", "")

        if self.is_noise_value(raw):
            return Classification(KIND_JUNK, "", raw if isinstance(raw, str) else str(raw))

        country = self.countries.get(key)
        if country:
            return Classification(KIND_GEOGRAPHY, country, country)

        region = self.regions.get(key)
        if region:
            return Classification(KIND_GEOGRAPHY, region, region)

        mood_id = self.mood_lookup.get(key)
        if mood_id:
            entry = self.moods[mood_id]
            return Classification(KIND_MOOD, entry.id, entry.display, entry.family)

        attribute_id = self.attribute_lookup.get(key)
        if attribute_id:
            return Classification(KIND_ATTRIBUTE, attribute_id, raw if isinstance(raw, str) else str(raw))

        content_id = self.content.get(key)
        if content_id:
            return Classification(KIND_CONTENT, content_id, content_id.replace("_", " ").title())

        genre_id = self.genre_lookup.get(key)
        if genre_id:
            entry = self.genres[genre_id]
            return Classification(
                KIND_GENRE, entry.id, entry.display, entry.family, entry.specificity
            )

        return Classification(KIND_UNKNOWN, "", raw if isinstance(raw, str) else str(raw))

    def deciding_family(self, tokens: Any) -> tuple[str, list[str]]:
        """The family that DECIDES a mixed genre set, and the tokens it cannot judge.

        Returns ``(family, unknown)`` — ``family`` is "" when nothing in the set
        is a genre the vocabulary knows, and ``unknown`` lists the tokens it
        could not classify. Callers need BOTH: the family answers the question
        for everything recognised, and ``unknown`` is the only part still
        eligible for a fallback test. Handing the whole set to a fallback after a
        considered non-metal answer re-introduces the bug this method exists to
        fix. (The former caller, ``_track_is_metal_by_identity``, was removed with
        the Genre Exclusions feature; ``deciding_family`` remains the shared
        "which family does this set belong to" authority.)

        ⭐ The rule is the requested one: *"use the third or fourth genre as a tie
        breaker — grunge is usually more aligned to rock than alt metal, where nu
        metal is closer to metal."*

        Rank the tokens by (specificity DESC, then their given order) and take
        the FIRST whose family is known. A genre's position is therefore its
        vote, and specificity means a concrete subgenre outranks the generic
        ``rock`` / ``metal`` umbrella.

        ⚠️ Why ordering decides, and family membership alone cannot: Audioslave
        and Slipknot have IDENTICAL family structure — both carry rock-family AND
        metal-family genres. No set-membership test separates them. The ORDER
        does:

            Audioslave  alternative_rock(rock/1) hard_rock(rock/1)
                        grunge(rock/2) alternative_metal(metal/2)
                        -> most specific tie at 2: grunge (rock) is earlier -> ROCK

            Slipknot    nu_metal(metal/2) alternative_metal(metal/2)
                        heavy_metal(metal/1) alternative_rock(rock/1)
                        -> most specific are both metal -> METAL
        """
        ranked: list[tuple[int, str, int]] = []
        unknown: list[str] = []
        for position, token in enumerate(iter_genre_tokens(tokens)):
            classified = self.classify(token)
            if classified.kind != KIND_GENRE:
                unknown.append(token)
                continue
            entry = self.genres.get(classified.canonical)
            if entry is None:
                unknown.append(token)
                continue
            # ``family`` is resolved at load time (declared, else inherited), so
            # it is never empty for a real genre — but an override file caught
            # mid-edit could carry one, and "" must not vote.
            if entry.family:
                ranked.append((entry.specificity, entry.family, position))
            else:
                unknown.append(token)

        if not ranked:
            return "", unknown
        # ⚠️ Position is sorted on EXPLICITLY, not left to the sort being
        # stable. Relying on stability worked, but it made the tie-break an
        # emergent property of the implementation rather than a stated rule —
        # and it left the recorded `position` unread, so removing it changed
        # nothing and the tie-break was untestable at this level.
        ranked.sort(key=lambda row: (-row[0], row[2]))
        return ranked[0][1], unknown

    def family_decider(self, tokens: Any) -> str:
        """Just the deciding family — ``deciding_family`` without the unknowns."""
        return self.deciding_family(tokens)[0]


#: Sources that are ONE voice for corroboration, because one derives from the
#: other. ListenBrainz's genres are a projection of MusicBrainz's, so counting
#: them separately would let a single upstream opinion satisfy a two-source
#: requirement on its own.
SOURCE_GROUP_OF: dict[str, str] = {
    "musicbrainz": "metabrainz",
    "musicbrainz_tags": "metabrainz",
    "listenbrainz": "metabrainz",
    "lastfm": "lastfm",
    "discogs": "discogs",
    "discogs_genre": "discogs",
    "discogs_style": "discogs",
    "wikidata": "wikidata",
    "audiodb": "audiodb",
    "spotify": "spotify",
    "essentia": "essentia",
    "navidrome": "navidrome",
    "manual": "manual",
    "library": "navidrome",
    "context": "context",
    "canonical_studio": "canonical_studio",
}


def source_group_count(sources: Any) -> int:
    """How many INDEPENDENT voices a set of sources represents.

    ``{"musicbrainz", "listenbrainz"}`` is ONE opinion, not two — which is what
    ``scope.artist_requires_min_sources`` means by "sources". An unknown source
    counts as its own group so a new provider is never silently merged.
    """
    return len(
        {
            SOURCE_GROUP_OF.get(str(source).strip().lower(), str(source).strip().lower())
            for source in (sources or ())
            if str(source or "").strip()
        }
    )


def override_vocabulary_path() -> str:
    """Where the Config page writes the user's vocabulary."""
    from helpers.config_helpers import get_config_directory

    return os.path.join(get_config_directory(), OVERRIDE_FILE_NAME)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_vocabulary(data: Any) -> list[str]:
    """Return a list of human-readable problems. Empty means valid.

    Called on load AND before a save, so a bad hand-edit is caught where it was
    made rather than surfacing as a scan that silently writes no genres.
    """
    errors: list[str] = []

    if not isinstance(data, dict):
        return ["the vocabulary must be a JSON object"]

    genres = data.get("genres")
    if not isinstance(genres, list) or not genres:
        errors.append("'genres' must be a non-empty list")
        genres = []

    ids: set[str] = set()
    aliases_seen: dict[str, str] = {}

    for index, raw in enumerate(genres):
        if not isinstance(raw, dict):
            errors.append(f"genres[{index}] must be an object")
            continue
        gid = str(raw.get("id") or "").strip()
        display = str(raw.get("display") or "").strip()
        if not gid:
            errors.append(f"genres[{index}] has no 'id'")
            continue
        if not re.fullmatch(r"[a-z0-9_]+", gid):
            errors.append(f"genres[{index}] id {gid!r} must be lower_snake_case")
        if not display:
            errors.append(f"genre {gid!r} has no 'display'")
        if gid in ids:
            errors.append(f"duplicate genre id {gid!r}")
        ids.add(gid)

        specificity = raw.get("specificity", 1)
        if not isinstance(specificity, int) or not 0 <= specificity <= 3:
            errors.append(f"genre {gid!r} specificity must be an integer 0-3")

        # ⚠️ An alias that maps to two genres makes the winner depend on dict
        # order, which is exactly the kind of silent ambiguity this vocabulary
        # exists to remove.
        for alias in _entry_aliases(raw):
            key = normalize_token(alias)
            if not key:
                continue
            owner = aliases_seen.get(key)
            if owner and owner != gid:
                errors.append(
                    f"alias {alias!r} is claimed by both {owner!r} and {gid!r}"
                )
            aliases_seen.setdefault(key, gid)

    for index, raw in enumerate(genres):
        if not isinstance(raw, dict):
            continue
        for parent in _entry_parents(raw):
            if parent not in ids:
                errors.append(
                    f"genre {raw.get('id')!r} has parent {parent!r}, which is not a genre id"
                )

    # ── Structural / semantic checks that need the complete id set ──────────
    by_id = {
        str(raw.get("id") or "").strip(): raw
        for raw in genres
        if isinstance(raw, dict) and str(raw.get("id") or "").strip()
    }
    canonical_keys: dict[str, str] = {}
    for gid, raw in by_id.items():
        display = str(raw.get("display") or "").strip()
        for key in (gid, normalize_token(display), normalize_token(gid.replace("_", " "))):
            if key:
                canonical_keys.setdefault(key, gid)

    for gid, raw in by_id.items():
        # An explicit alias must not silently steal another genre's canonical
        # name. Derived display/id aliases are excluded here so a genre's own
        # display never false-positives.
        extra = raw.get("aliases")
        aliases = (
            [str(a) for a in extra if a]
            if isinstance(extra, list)
            else ([str(extra)] if isinstance(extra, str) and extra else [])
        )
        for alias in aliases:
            key = normalize_token(alias)
            owner = canonical_keys.get(key)
            if owner and owner != gid:
                errors.append(
                    f"genre {gid!r} alias {alias!r} matches canonical genre {owner!r}"
                )

        # Redundancy references must resolve and must not point at self.
        for rid in raw.get("redundant_with") or []:
            rid = str(rid or "").strip()
            if not rid:
                continue
            if rid == gid:
                errors.append(f"genre {gid!r} is redundant with itself")
            elif rid not in ids:
                errors.append(
                    f"genre {gid!r} redundant_with references unknown genre {rid!r}"
                )

        # A child may equal its parent's specificity, never be less specific.
        specificity = raw.get("specificity", 1)
        if isinstance(specificity, int):
            for parent in _entry_parents(raw):
                parent_raw = by_id.get(parent)
                if not isinstance(parent_raw, dict):
                    continue
                parent_spec = parent_raw.get("specificity", 1)
                if isinstance(parent_spec, int) and specificity < parent_spec:
                    errors.append(
                        f"genre {gid!r} specificity {specificity} is lower than "
                        f"parent {parent!r} specificity {parent_spec}"
                    )

        # Explicit hybrid recipes: every component must resolve to a genre id
        # or a vocabulary alias/display name.
        alias_keys: dict[str, str] = {}
        for _raw_genre in genres:
            if not isinstance(_raw_genre, dict):
                continue
            _gid = str(_raw_genre.get("id") or "").strip()
            if not _gid:
                continue
            for _alias in _entry_aliases(_raw_genre):
                _key = normalize_token(_alias)
                if _key:
                    alias_keys.setdefault(_key, _gid)
        for recipe in _entry_compose_from(raw):
            if len(recipe) < 2:
                errors.append(
                    f"genre {gid!r} compose_from recipe {recipe!r} needs at least two genres"
                )
            for component in recipe:
                resolved = component if component in ids else alias_keys.get(
                    normalize_token(component), ""
                )
                if not resolved:
                    errors.append(
                        f"genre {gid!r} compose_from references unknown genre {component!r}"
                    )
                elif resolved == gid:
                    errors.append(
                        f"genre {gid!r} compose_from references itself"
                    )

        # Ambiguous Discogs style resolution targets must exist.
        context = raw.get("discogs_context")
        if context is not None:
            if not isinstance(context, dict):
                errors.append(f"genre {gid!r} discogs_context must be an object")
            else:
                for parent_name, target in context.items():
                    if str(parent_name).startswith("_"):
                        continue
                    if not isinstance(target, str) or target not in ids:
                        errors.append(
                            f"genre {gid!r} discogs_context[{parent_name!r}] references "
                            f"unknown genre {target!r}"
                        )

    # Circular parent relationships.
    for gid in by_id:
        visiting: set[str] = set()
        visited: set[str] = set()

        def _has_cycle(node: str) -> bool:
            if node in visiting:
                return True
            if node in visited:
                return False
            visiting.add(node)
            raw = by_id.get(node)
            if isinstance(raw, dict):
                for parent in _entry_parents(raw):
                    if parent in by_id and _has_cycle(parent):
                        return True
            visiting.remove(node)
            visited.add(node)
            return False

        if _has_cycle(gid):
            errors.append(f"genre {gid!r} has a circular parent relationship")

    # Evidence-policy sanity. These are the knobs the resolver reads; a typo
    # here silently disables a rule rather than failing loudly.
    policy = data.get("evidence_policy")
    if policy is not None:
        if not isinstance(policy, dict):
            errors.append("'evidence_policy' must be an object when present")
        else:
            positions = policy.get("positions")
            if positions is not None:
                if not isinstance(positions, list):
                    errors.append("evidence_policy.positions must be a list")
                else:
                    for index, position in enumerate(positions):
                        if not isinstance(position, dict):
                            errors.append(
                                f"evidence_policy.positions[{index}] must be an object"
                            )
                            continue
                        for key in ("min_score", "relative_floor"):
                            value = position.get(key)
                            if value is None:
                                continue
                            try:
                                number = float(value)
                            except (TypeError, ValueError):
                                errors.append(
                                    f"evidence_policy.positions[{index}].{key} must be numeric"
                                )
                                continue
                            if not 0.0 <= number <= 1.0:
                                errors.append(
                                    f"evidence_policy.positions[{index}].{key} must be 0-1"
                                )
                        levels = position.get("requires_levels_any")
                        if levels is not None:
                            if not isinstance(levels, list):
                                errors.append(
                                    f"evidence_policy.positions[{index}].requires_levels_any must be a list"
                                )
                            else:
                                for level in levels:
                                    if str(level) not in ("track", "album", "artist"):
                                        errors.append(
                                            f"evidence_policy.positions[{index}] has invalid level {level!r}"
                                        )
            source_groups = policy.get("source_groups")
            if source_groups is not None:
                if not isinstance(source_groups, dict):
                    errors.append("evidence_policy.source_groups must be an object")
                else:
                    seen_sources: dict[str, str] = {}
                    for group, providers in source_groups.items():
                        if str(group).startswith("_"):
                            continue
                        if not isinstance(providers, list):
                            errors.append(
                                f"evidence_policy.source_groups[{group!r}] must be a list"
                            )
                            continue
                        for provider in providers:
                            key = str(provider or "").strip().casefold()
                            if not key:
                                continue
                            owner = seen_sources.get(key)
                            if owner and owner != str(group):
                                errors.append(
                                    f"source {provider!r} appears in both source groups "
                                    f"{owner!r} and {group!r}"
                                )
                            seen_sources.setdefault(key, str(group))
            source_levels = policy.get("source_levels")
            if source_levels is not None:
                if not isinstance(source_levels, dict):
                    errors.append("evidence_policy.source_levels must be an object")
                else:
                    for provider, level in source_levels.items():
                        if str(provider).startswith("_"):
                            continue
                        if str(level) not in ("track", "album", "artist"):
                            errors.append(
                                f"evidence_policy.source_levels[{provider!r}] has invalid level {level!r}"
                            )
            level_weights = policy.get("level_weights")
            if level_weights is not None:
                if not isinstance(level_weights, dict):
                    errors.append("evidence_policy.level_weights must be an object")
                else:
                    for level, weight in level_weights.items():
                        if str(level).startswith("_"):
                            continue
                        try:
                            number = float(weight)
                        except (TypeError, ValueError):
                            errors.append(
                                f"evidence_policy.level_weights[{level!r}] must be numeric"
                            )
                            continue
                        if number < 0:
                            errors.append(
                                f"evidence_policy.level_weights[{level!r}] must be >= 0"
                            )
            source_value_level = policy.get("source_value_level")
            if source_value_level is not None:
                if not isinstance(source_value_level, dict):
                    errors.append("evidence_policy.source_value_level must be an object")
                else:
                    for source_name, value_level in source_value_level.items():
                        if str(source_name).startswith("_"):
                            continue
                        if str(value_level) not in ("root_only", "slot"):
                            errors.append(
                                f"evidence_policy.source_value_level[{source_name!r}] has "
                                f"invalid value {value_level!r}; expected 'root_only' or 'slot'"
                            )
            release_type_weights = policy.get("release_type_weights")
            if release_type_weights is not None:
                if not isinstance(release_type_weights, dict):
                    errors.append("evidence_policy.release_type_weights must be an object")
                else:
                    for rtype, weight in release_type_weights.items():
                        if str(rtype).startswith("_"):
                            continue
                        try:
                            number = float(weight)
                        except (TypeError, ValueError):
                            errors.append(
                                f"evidence_policy.release_type_weights[{rtype!r}] must be numeric"
                            )
                            continue
                        if number < 0:
                            errors.append(
                                f"evidence_policy.release_type_weights[{rtype!r}] must be >= 0"
                            )
            collection = policy.get("collection_policy")
            if collection is not None and not isinstance(collection, dict):
                errors.append("evidence_policy.collection_policy must be an object")
            elif isinstance(collection, dict):
                guard = collection.get("artist_profile_guard")
                if guard is not None:
                    if not isinstance(guard, dict):
                        errors.append("artist_profile_guard must be an object")
                    else:
                        if str(guard.get("max_family_distance", "different_root")) not in (
                            "different_root",
                            "any",
                        ):
                            errors.append(
                                "artist_profile_guard.max_family_distance must be "
                                "'different_root' or 'any'"
                            )
                        if str(guard.get("action", "require_track_level_2_groups")) not in (
                            "require_track_level_2_groups",
                            "drop",
                        ):
                            errors.append(
                                "artist_profile_guard.action must be "
                                "'require_track_level_2_groups' or 'drop'"
                            )

    for section in ("moods",):
        block = data.get(section)
        if block is not None and not isinstance(block, list):
            errors.append(f"'{section}' must be a list when present")

    # ⚠️ A scope typo is SILENT: an unknown level or a bad regex simply never
    # matches, so a genre is either never created or never confirmed. Validated
    # here because the Config page validates before it saves.
    for raw in genres:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("id") or "").strip()
        scope = raw.get("scope")
        if scope is None:
            continue
        if not isinstance(scope, dict):
            errors.append(f"genre {gid!r} scope must be an object")
            continue
        levels = scope.get("levels")
        if levels is not None:
            if not isinstance(levels, list):
                errors.append(f"genre {gid!r} scope.levels must be a list")
            else:
                for level in levels:
                    if str(level) not in ("track", "album", "artist"):
                        errors.append(
                            f"genre {gid!r} scope.levels has {level!r}; "
                            "expected track, album or artist"
                        )
        slot = scope.get("slot")
        if slot is not None and str(slot) not in ("genre", "marker"):
            errors.append(
                f"genre {gid!r} scope.slot is {slot!r}; expected 'genre' or 'marker'"
            )
        for pattern_key in ("confirm_album_title_patterns", "confirm_title_patterns"):
            for pattern in _string_tuple(scope.get(pattern_key)):
                try:
                    re.compile(pattern)
                except re.error as exc:
                    errors.append(
                        f"genre {gid!r} scope.{pattern_key} is not a valid regex: {exc}"
                    )

    noise = data.get("noise_values")
    if noise is not None:
        raw_noise = noise.get("values") if isinstance(noise, dict) else noise
        if not isinstance(raw_noise, list):
            errors.append("'noise_values' must be a list, or an object with a 'values' list")

    geo = data.get("geography")
    if geo is not None and not isinstance(geo, dict):
        errors.append("'geography' must be an object when present")

    # Position floors must cover the engine's core cardinality (Max Genres 3).
    if isinstance(policy, dict) and policy.get("positions") is not None:
        positions = policy.get("positions")
        if isinstance(positions, list) and len(positions) < 3:
            errors.append(
                "evidence_policy.positions must define at least 3 positions "
                "(Max Genres = 3)"
            )

    # Category collisions make the requested classification order destructive:
    # a mood/geography/attribute key sharing a genre key would shadow the genre.
    if isinstance(data.get("genres"), list):
        genre_keys: dict[str, str] = {}
        for raw in data["genres"]:
            if not isinstance(raw, dict):
                continue
            gid = str(raw.get("id") or "").strip()
            if not gid:
                continue
            for alias in _entry_aliases(raw):
                key = normalize_token(alias)
                if key:
                    genre_keys.setdefault(key, gid)
        for raw_mood in data.get("moods") or []:
            if not isinstance(raw_mood, dict):
                continue
            for alias in _entry_aliases(raw_mood):
                key = normalize_token(alias)
                if key and key in genre_keys:
                    errors.append(
                        f"mood {raw_mood.get('id')!r} key {alias!r} shadows genre "
                        f"{genre_keys[key]!r}"
                    )
        attr_block = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
        for group in ("performance", "content"):
            for attr_id, spellings in (attr_block.get(group) or {}).items():
                values = spellings if isinstance(spellings, list) else [spellings]
                for value in values:
                    key = normalize_token(value)
                    if key and key in genre_keys:
                        errors.append(
                            f"attribute {attr_id!r} key {value!r} shadows genre "
                            f"{genre_keys[key]!r}"
                        )
        if isinstance(geo, dict):
            for section in ("countries", "regions"):
                for raw_key in (geo.get(section) or {}):
                    key = normalize_token(raw_key)
                    if key and key in genre_keys:
                        errors.append(
                            f"geography {raw_key!r} shadows genre {genre_keys[key]!r}"
                        )

    errors.extend(_mojibake_problems(data))

    return errors


#: The signature of UTF-8 text that was decoded as Latin-1 and re-encoded.
#:
#: ⚠️ THESE ARE CODE POINTS, NOT A DISPLAY CHECK. ``"Ã¤"`` in this source file is
#: U+00C3 U+00A4 — the two characters you get when UTF-8 bytes C3 A4 (``ä``) are
#: read as Latin-1. A genre review found a whole draft vocabulary carrying these:
#:
#:     "Neue Deutsche HÃ¤rte"   U+00C3 U+00A4
#:     "nÃ¼ metal"              U+00C3 U+00BC
#:     "reggaetÃ³n"             U+00C3 U+00B3
#:     "no[eÃ«]l"               U+00C3 U+00AB
#:     "1â€“4 wochen"           U+00E2 U+20AC U+201C
#:     "TÃ¼rkiye", "amÃ©ricain"
#:
#: ``display`` is written STRAIGHT INTO FILE TAGS, so saving a file like that
#: corrupts every affected track's metadata. Caught here, before the write.
_MOJIBAKE_SEQUENCES: tuple[tuple[str, str], ...] = (
    ("\u00c3\u00a4", "ä"),
    ("\u00c3\u00bc", "ü"),
    ("\u00c3\u00b3", "ó"),
    ("\u00c3\u00ab", "ë"),
    ("\u00c3\u00a9", "é"),
    ("\u00c3\u00b1", "ñ"),
    ("\u00c3\u00a7", "ç"),
    ("\u00c3\u00b6", "ö"),
    ("\u00c3\u00a0", "à"),
    ("\u00c3\u00a8", "è"),
    ("\u00c3\u009f", "ß"),
    ("\u00e2\u20ac\u201c", "– (en dash)"),
    ("\u00e2\u20ac\u201d", "— (em dash)"),
    ("\u00e2\u20ac\u2122", "’ (apostrophe)"),
    ("\u00e2\u20ac\u0153", "“ (open quote)"),
    ("\u00e2\u20ac\u009d", "” (close quote)"),
)


def _mojibake_problems(data: Any) -> list[str]:
    """Report strings that look like double-decoded UTF-8.

    Walks every string in the document rather than only the obvious fields: the
    corruption appears in ``display``, ``aliases``, ``noise_values``, geography
    values and regex patterns, and any one of them is enough to write a broken
    tag or stop a confirmation rule from matching.
    """
    problems: list[str] = []
    seen: set[str] = set()

    def _walk(value: Any, path: str) -> None:
        if isinstance(value, str):
            for sequence, intended in _MOJIBAKE_SEQUENCES:
                if sequence in value and value not in seen:
                    seen.add(value)
                    problems.append(
                        f"mojibake at {path}: {value!r} contains bytes that decode "
                        f"to {intended!r} — re-save the file as UTF-8"
                    )
                    break
            return
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key) == "_comment":
                    continue  # prose, never written to a tag
                _walk(item, f"{path}.{key}" if path else str(key))
            return
        if isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                _walk(item, f"{path}[{index}]")

    _walk(data, "")
    return problems


def _string_tuple(value: Any) -> tuple[str, ...]:
    """Coerce a JSON list of strings (or a lone string) to a tuple."""
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item).strip() for item in value if str(item or "").strip())


def _parse_scope(raw: Any) -> GenreScope:
    """Parse one entry's ``scope`` block. Absent or malformed = the default."""
    if not isinstance(raw, dict):
        return DEFAULT_GENRE_SCOPE

    slot = str(raw.get("slot") or "genre").strip().lower()
    if slot not in ("genre", "marker"):
        slot = "genre"

    try:
        min_sources = int(raw.get("artist_requires_min_sources") or 0)
    except (TypeError, ValueError):
        min_sources = 0

    return GenreScope(
        levels=_string_tuple(raw.get("levels")),
        slot=slot,
        confirm_release_types=_string_tuple(raw.get("confirm_release_types")),
        confirm_album_title_patterns=_string_tuple(raw.get("confirm_album_title_patterns")),
        confirm_title_patterns=_string_tuple(raw.get("confirm_title_patterns")),
        require_confirmation=bool(raw.get("require_confirmation", False)),
        artist_requires_min_sources=max(0, min_sources),
    )


def _entry_parents(raw: dict[str, Any]) -> list[str]:
    """The entry's broader genres. Accepts ``parent`` (one) or ``parents`` (many)."""
    many = raw.get("parents")
    if isinstance(many, list):
        return [str(p).strip() for p in many if p and str(p).strip()]
    one = raw.get("parent")
    if one and str(one).strip():
        return [str(one).strip()]
    return []


def _entry_aliases(raw: dict[str, Any]) -> list[str]:
    """Every string that should resolve to this entry.

    The lowercased display name and the id-with-spaces are derived, so a
    vocabulary only lists EXTRA spellings — a hand-maintained file that repeated
    the obvious ones would drift the moment a display name changed.
    """
    display = str(raw.get("display") or "").strip()
    gid = str(raw.get("id") or "").strip()
    out = [display, gid.replace("_", " ")]
    extra = raw.get("aliases")
    if isinstance(extra, list):
        out.extend(str(a) for a in extra if a)
    elif isinstance(extra, str):
        out.append(extra)
    return out


def _entry_compose_from(raw: dict[str, Any]) -> list[tuple[str, ...]]:
    """Parse ``compose_from`` as a list of component-id recipes."""
    raw_value = raw.get("compose_from")
    if not isinstance(raw_value, list):
        return []
    out: list[tuple[str, ...]] = []
    for recipe in raw_value:
        if isinstance(recipe, (list, tuple)):
            parts = tuple(
                str(item or "").strip() for item in recipe if str(item or "").strip()
            )
            if parts:
                out.append(parts)
    return out


def _parse_discogs_context(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if str(key).startswith("_"):
            continue
        target = str(value or "").strip()
        if target:
            out[normalize_token(key) or str(key).strip()] = target
    return out


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

_CACHE: Vocabulary | None = None
_CACHE_STAMP: Any = None
_CACHE_DATA: dict[str, Any] | None = None


def clear_vocabulary_cache() -> None:
    """Drop the cached vocabulary. Called after a save, and by tests."""
    global _CACHE, _CACHE_STAMP, _CACHE_DATA
    _CACHE = None
    _CACHE_STAMP = None
    _CACHE_DATA = None


def _stamp(path: str) -> tuple[str, float, int]:
    try:
        stat = os.stat(path)
        return (path, stat.st_mtime, stat.st_size)
    except OSError:
        return (path, 0.0, 0)


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return repr(value)


def _is_diff_override(data: Any) -> bool:
    """True for the base-versioned override document (not a legacy full copy)."""
    return (
        isinstance(data, dict)
        and isinstance(data.get("overrides"), dict)
        and not isinstance(data.get("genres"), list)
    )


def _validate_diff_override(data: Any) -> list[str]:
    """Validate the override document itself, before merging it with the base."""
    if not isinstance(data, dict):
        return ["the override must be a JSON object"]
    errors: list[str] = []
    base_version = data.get("base_version")
    if not isinstance(base_version, int) or base_version < 1:
        errors.append("base_version must be a positive integer")
    overrides = data.get("overrides")
    if not isinstance(overrides, dict):
        errors.append("'overrides' must be an object")
        return errors
    for key in ("genres", "moods", "removed_genres", "removed_moods"):
        if key in overrides and not isinstance(overrides[key], list):
            errors.append(f"overrides.{key} must be a list")
    geography = overrides.get("geography")
    if geography is not None:
        if not isinstance(geography, dict):
            errors.append("overrides.geography must be an object")
        else:
            for key in ("countries", "regions"):
                if key in geography and not isinstance(geography[key], dict):
                    errors.append(f"overrides.geography.{key} must be an object")
            for key in ("removed_countries", "removed_regions"):
                if key in geography and not isinstance(geography[key], list):
                    errors.append(f"overrides.geography.{key} must be a list")
    for key in ("attributes", "tokenizer", "evidence_policy"):
        if key in overrides and not isinstance(overrides[key], dict):
            errors.append(f"overrides.{key} must be an object")
    if "noise_values" in overrides and not isinstance(
        overrides["noise_values"], (list, dict)
    ):
        errors.append("overrides.noise_values must be a list or an object")
    errors.extend(_mojibake_problems(data))
    return errors


def _merge_override(
    shipped: dict[str, Any], override: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Return the effective vocabulary (shipped + user diff) and conflicts."""
    effective = copy.deepcopy(shipped)
    overrides = override.get("overrides") if isinstance(override.get("overrides"), dict) else {}

    removed_genres = {
        str(value).strip()
        for value in (overrides.get("removed_genres") or [])
        if str(value or "").strip()
    }
    base_genres = [
        genre
        for genre in (effective.get("genres") or [])
        if isinstance(genre, dict)
        and str(genre.get("id") or "").strip() not in removed_genres
    ]
    genre_index = {
        str(genre.get("id") or "").strip(): index
        for index, genre in enumerate(base_genres)
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    for raw in overrides.get("genres") or []:
        if not isinstance(raw, dict):
            base_genres.append(raw)
            continue
        gid = str(raw.get("id") or "").strip()
        if gid and gid in genre_index:
            base_genres[genre_index[gid]] = copy.deepcopy(raw)
        else:
            if gid:
                genre_index[gid] = len(base_genres)
            base_genres.append(copy.deepcopy(raw))
    effective["genres"] = base_genres

    removed_moods = {
        str(value).strip()
        for value in (overrides.get("removed_moods") or [])
        if str(value or "").strip()
    }
    base_moods = [
        mood
        for mood in (effective.get("moods") or [])
        if isinstance(mood, dict)
        and str(mood.get("id") or "").strip() not in removed_moods
    ]
    mood_index = {
        str(mood.get("id") or "").strip(): index
        for index, mood in enumerate(base_moods)
        if isinstance(mood, dict) and str(mood.get("id") or "").strip()
    }
    for raw in overrides.get("moods") or []:
        if not isinstance(raw, dict):
            base_moods.append(raw)
            continue
        mid = str(raw.get("id") or "").strip()
        if mid and mid in mood_index:
            base_moods[mood_index[mid]] = copy.deepcopy(raw)
        else:
            if mid:
                mood_index[mid] = len(base_moods)
            base_moods.append(copy.deepcopy(raw))
    effective["moods"] = base_moods

    geography = effective.get("geography")
    if not isinstance(geography, dict):
        geography = {}
    geography = copy.deepcopy(geography)
    override_geo = overrides.get("geography") if isinstance(overrides.get("geography"), dict) else {}
    for section, removed_key in (
        ("countries", "removed_countries"),
        ("regions", "removed_regions"),
    ):
        current = geography.get(section)
        if not isinstance(current, dict):
            current = {}
        current = dict(current)
        for key in override_geo.get(removed_key) or []:
            current.pop(str(key), None)
        incoming = override_geo.get(section)
        if isinstance(incoming, dict):
            current.update(copy.deepcopy(incoming))
        geography[section] = current
    effective["geography"] = geography

    for key in ("attributes", "noise_values", "tokenizer", "evidence_policy"):
        if key in overrides:
            effective[key] = copy.deepcopy(overrides[key])

    return effective, _override_conflicts(shipped, override)


def _override_conflicts(
    shipped: dict[str, Any], override: dict[str, Any]
) -> list[str]:
    conflicts: list[str] = []
    base_version = override.get("base_version")
    shipped_version = shipped.get("version")
    if base_version == shipped_version:
        return conflicts
    conflicts.append(
        f"Override is based on vocabulary v{base_version}; shipped vocabulary is "
        f"v{shipped_version}."
    )
    shipped_genres = {
        str(genre.get("id") or "").strip(): genre
        for genre in (shipped.get("genres") or [])
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    overrides = override.get("overrides") if isinstance(override.get("overrides"), dict) else {}
    for raw in overrides.get("genres") or []:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("id") or "").strip()
        if gid and gid in shipped_genres and _canonical_json(raw) != _canonical_json(shipped_genres[gid]):
            conflicts.append(
                f"Genre {gid!r} is overridden and also differs from shipped "
                f"v{shipped_version}."
            )
    if len(conflicts) > 20:
        extra = len(conflicts) - 20
        conflicts = conflicts[:20] + [f"... and {extra} more override conflict(s)."]
    return conflicts


def _legacy_conflicts(
    shipped: dict[str, Any], override: dict[str, Any]
) -> list[str]:
    conflicts: list[str] = []
    base_version = override.get("version")
    shipped_version = shipped.get("version")
    if base_version != shipped_version:
        conflicts.append(
            f"Legacy full override is version {base_version}; shipped vocabulary "
            f"is version {shipped_version}. Save from the Config page to migrate "
            "to a base-versioned override."
        )
    shipped_genres = {
        str(genre.get("id") or "").strip(): genre
        for genre in (shipped.get("genres") or [])
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    override_genres = {
        str(genre.get("id") or "").strip(): genre
        for genre in (override.get("genres") or [])
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    changed = [
        gid for gid, genre in override_genres.items()
        if gid in shipped_genres and _canonical_json(genre) != _canonical_json(shipped_genres[gid])
    ]
    missing = [gid for gid in shipped_genres if gid not in override_genres]
    added = [gid for gid in override_genres if gid not in shipped_genres]
    if changed or missing or added:
        conflicts.append(
            f"Legacy full override differs from shipped v{shipped_version}: "
            f"{len(changed)} changed, {len(missing)} missing, {len(added)} added genre(s)."
        )
    return conflicts


def _diff_override(
    shipped: dict[str, Any], effective: dict[str, Any]
) -> dict[str, Any]:
    """Build the base-versioned override document from an effective vocabulary."""
    overrides: dict[str, Any] = {}

    shipped_genres = {
        str(genre.get("id") or "").strip(): genre
        for genre in (shipped.get("genres") or [])
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    effective_genres = {
        str(genre.get("id") or "").strip(): genre
        for genre in (effective.get("genres") or [])
        if isinstance(genre, dict) and str(genre.get("id") or "").strip()
    }
    changed_genres = [
        copy.deepcopy(genre)
        for gid, genre in effective_genres.items()
        if gid not in shipped_genres
        or _canonical_json(genre) != _canonical_json(shipped_genres[gid])
    ]
    removed_genres = [gid for gid in shipped_genres if gid not in effective_genres]
    if changed_genres:
        overrides["genres"] = changed_genres
    if removed_genres:
        overrides["removed_genres"] = removed_genres

    shipped_moods = {
        str(mood.get("id") or "").strip(): mood
        for mood in (shipped.get("moods") or [])
        if isinstance(mood, dict) and str(mood.get("id") or "").strip()
    }
    effective_moods = {
        str(mood.get("id") or "").strip(): mood
        for mood in (effective.get("moods") or [])
        if isinstance(mood, dict) and str(mood.get("id") or "").strip()
    }
    changed_moods = [
        copy.deepcopy(mood)
        for mid, mood in effective_moods.items()
        if mid not in shipped_moods
        or _canonical_json(mood) != _canonical_json(shipped_moods[mid])
    ]
    removed_moods = [mid for mid in shipped_moods if mid not in effective_moods]
    if changed_moods:
        overrides["moods"] = changed_moods
    if removed_moods:
        overrides["removed_moods"] = removed_moods

    shipped_geo = shipped.get("geography") if isinstance(shipped.get("geography"), dict) else {}
    effective_geo = effective.get("geography") if isinstance(effective.get("geography"), dict) else {}
    geo_overrides: dict[str, Any] = {}
    for section, removed_key in (
        ("countries", "removed_countries"),
        ("regions", "removed_regions"),
    ):
        shipped_map = shipped_geo.get(section) if isinstance(shipped_geo.get(section), dict) else {}
        effective_map = effective_geo.get(section) if isinstance(effective_geo.get(section), dict) else {}
        changed = {
            key: copy.deepcopy(value)
            for key, value in effective_map.items()
            if key not in shipped_map
            or _canonical_json(value) != _canonical_json(shipped_map[key])
        }
        removed = [key for key in shipped_map if key not in effective_map]
        if changed:
            geo_overrides[section] = changed
        if removed:
            geo_overrides[removed_key] = removed
    if geo_overrides:
        overrides["geography"] = geo_overrides

    for key in ("attributes", "noise_values", "tokenizer", "evidence_policy"):
        if _canonical_json(effective.get(key)) != _canonical_json(shipped.get(key)):
            overrides[key] = copy.deepcopy(effective.get(key))

    return {"base_version": shipped.get("version"), "overrides": overrides}


def _load_shipped_data() -> tuple[dict[str, Any], list[str]]:
    try:
        with open(DEFAULT_VOCABULARY_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception as exc:
        logger.error(
            "Shipped genre vocabulary unreadable",
            path=DEFAULT_VOCABULARY_PATH,
            error=str(exc),
        )
        return {}, [f"shipped vocabulary unreadable: {exc}"]
    if not isinstance(data, dict):
        return {}, ["shipped vocabulary must be a JSON object"]
    return data, validate_vocabulary(data)


def get_vocabulary() -> Vocabulary:
    """The effective vocabulary: shipped base + the user's base-versioned diff.

    A legacy full override is still accepted and used, but it is reported as
    ``legacy_full`` with conflicts so the Config page can migrate it on save.
    Re-read whenever either file's mtime or size changes.
    """
    global _CACHE, _CACHE_STAMP, _CACHE_DATA

    override_path = override_vocabulary_path()
    shipped_path = DEFAULT_VOCABULARY_PATH
    override_exists = os.path.isfile(override_path)
    stamp = (
        _stamp(shipped_path),
        _stamp(override_path) if override_exists else None,
    )

    if _CACHE is not None and _CACHE_STAMP == stamp:
        return _CACHE

    shipped_data, shipped_errors = _load_shipped_data()
    shipped_version = shipped_data.get("version") if isinstance(shipped_data, dict) else None

    data: dict[str, Any] = shipped_data
    errors: list[str] = list(shipped_errors)
    is_override = False
    override_format = "shipped"
    base_version = shipped_version
    conflicts: tuple[str, ...] = ()
    repair_note = ""
    fallback_note = ""
    fallback_conflicts: list[str] = []

    if override_exists:
        override_data: Any = {}
        try:
            with open(override_path, encoding="utf-8") as handle:
                override_data = json.load(handle)
        except Exception as exc:
            logger.error(
                "Genre vocabulary override unreadable",
                path=override_path,
                error=str(exc),
            )
            fallback_note = (
                f"The override at {override_path} could not be read ({exc}); "
                "the shipped default is in use."
            )
        else:
            if _is_diff_override(override_data):
                override_errors = _validate_diff_override(override_data)
                if override_errors:
                    repaired, override_errors, repair_note = _attempt_repair(
                        override_path,
                        override_data,
                        override_errors,
                        validator=_validate_diff_override,
                    )
                    if repaired is not None:
                        override_data = repaired
                if override_errors:
                    fallback_note = (
                        f"The override at {override_path} is invalid "
                        f"({len(override_errors)} problems) and could not be "
                        "repaired; the shipped default is in use."
                    )
                    _log_validation_errors_once(override_path, override_errors)
                else:
                    effective, conflicts = _merge_override(shipped_data, override_data)
                    effective_errors = validate_vocabulary(effective)
                    if effective_errors:
                        repaired, effective_errors, repair_note = _attempt_repair(
                            override_path,
                            override_data,
                            effective_errors,
                            validator=_validate_diff_override,
                        )
                        if repaired is not None:
                            override_data = repaired
                            effective, conflicts = _merge_override(
                                shipped_data, override_data
                            )
                            effective_errors = validate_vocabulary(effective)
                    if effective_errors:
                        fallback_note = (
                            f"The override at {override_path} is invalid "
                            f"({len(effective_errors)} problems) and could not be "
                            "repaired; the shipped default is in use."
                        )
                        _log_validation_errors_once(override_path, effective_errors)
                    else:
                        data = effective
                        errors = []
                        is_override = True
                        override_format = "diff"
                        base_version = override_data.get("base_version")
                        conflicts = tuple(conflicts)
            else:
                override_errors = validate_vocabulary(override_data)
                if override_errors:
                    repaired, override_errors, repair_note = _attempt_repair(
                        override_path, override_data, override_errors
                    )
                    if repaired is not None:
                        override_data = repaired
                if override_errors:
                    fallback_note = (
                        f"The override at {override_path} is invalid "
                        f"({len(override_errors)} problems) and could not be "
                        "repaired; the shipped default is in use."
                    )
                    _log_validation_errors_once(override_path, override_errors)
                else:
                    legacy_version = override_data.get("version")
                    if legacy_version != shipped_version:
                        legacy_conflicts = _legacy_conflicts(
                            shipped_data, override_data
                        )
                        fallback_conflicts = list(legacy_conflicts)
                        fallback_note = (
                            f"The legacy full override at {override_path} is "
                            f"vocabulary v{legacy_version} while the shipped "
                            f"vocabulary is v{shipped_version}; shipped "
                            f"v{shipped_version} is in use and the legacy file is "
                            "ignored. Migrate its edits with "
                            "tools/migrate_genre_vocabulary_override.py (or delete "
                            "it); saving the Config page replaces it with a diff of "
                            "the effective (shipped) vocabulary."
                        )
                    else:
                        data = override_data
                        errors = []
                        is_override = True
                        override_format = "legacy_full"
                        base_version = override_data.get("version")
                        conflicts = tuple(_legacy_conflicts(shipped_data, override_data))

    if fallback_note:
        data = shipped_data
        errors = list(shipped_errors)
        is_override = False
        override_format = "shipped"
        base_version = shipped_version
        conflicts = tuple(fallback_conflicts)
        repair_note = ""

    if errors:
        _log_validation_errors_once(
            override_path if is_override else shipped_path, errors
        )

    vocab = _build(
        data,
        path=override_path if is_override else shipped_path,
        is_override=is_override,
        errors=tuple(errors),
        notice=repair_note or fallback_note,
        base_version=base_version,
        shipped_version=shipped_version,
        override_format=override_format,
        conflicts=conflicts,
    )
    _CACHE = vocab
    _CACHE_DATA = data
    _CACHE_STAMP = (
        (
            _stamp(shipped_path),
            _stamp(override_path) if os.path.isfile(override_path) else None,
        )
        if repair_note
        else stamp
    )
    return vocab


def _attempt_repair(
    path: str,
    data: Any,
    errors: list[str],
    *,
    validator: Any = None,
) -> tuple[Any | None, list[str], str]:
    """Repair mojibake in place and re-read. Returns ``(data|None, errors, note)``.

    ``None`` means "nothing was changed" — the caller keeps its data.
    """
    mojibake = [problem for problem in errors if "mojibake" in problem]
    if not mojibake:
        return None, errors, ""
    try:
        from services.enrichment.genre_vocabulary_repair import repair_file

        report = repair_file(path)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Genre vocabulary repair failed", path=path, error=str(exc))
        return None, errors, ""
    if not report.get("repaired"):
        if report.get("error"):
            logger.warning(
                "Genre vocabulary could not be repaired", path=path,
                error=report.get("error"),
            )
        return None, errors, ""

    logger.info(
        "Genre vocabulary repaired and reloaded",
        path=path,
        fields=len(report.get("changes") or []),
        backup=report.get("backup"),
    )
    try:
        with open(path, encoding="utf-8") as handle:
            fresh = json.load(handle)
    except Exception as exc:  # pragma: no cover - defensive
        logger.error("Repaired vocabulary could not be re-read", error=str(exc))
        return None, errors, ""
    note = (
        f"Repaired {len(report.get('changes') or [])} double-decoded value(s) in "
        f"{path}; the previous file was backed up."
    )
    check = validator or validate_vocabulary
    return fresh, check(fresh), note


_LOGGED_ERROR_SETS: set[tuple[str, ...]] = set()


def _log_validation_errors_once(path: str, errors: list[str]) -> None:
    """Log each DISTINCT problem set once per process.

    ⚠️ A corrupt vocabulary is re-read on every request (the cache is
    mtime-keyed, so it reloads when the page rewrites the file). Logging all ten
    problems every time buried the rest of the log.
    """
    key = (path, *sorted(errors))
    if key in _LOGGED_ERROR_SETS:
        return
    _LOGGED_ERROR_SETS.add(key)
    for problem in errors:
        logger.error("Genre vocabulary invalid", path=path, problem=problem)


def _build(
    data: dict[str, Any],
    *,
    path: str,
    is_override: bool,
    errors: tuple[str, ...],
    notice: str = "",
    base_version: int | None = None,
    shipped_version: int | None = None,
    override_format: str = "shipped",
    conflicts: tuple[str, ...] = (),
) -> Vocabulary:
    genres: dict[str, GenreEntry] = {}
    lookup: dict[str, str] = {}

    for raw in data.get("genres") or []:
        if not isinstance(raw, dict):
            continue
        gid = str(raw.get("id") or "").strip()
        if not gid or gid in genres:
            continue
        specificity = raw.get("specificity", 1)
        genres[gid] = GenreEntry(
            id=gid,
            display=str(raw.get("display") or gid).strip(),
            parents=tuple(_entry_parents(raw)),
            specificity=specificity if isinstance(specificity, int) else 1,
            family=str(raw.get("family") or "").strip(),
            aliases=tuple(str(a) for a in (raw.get("aliases") or []) if a),
            scope=_parse_scope(raw.get("scope")),
            redundant_with=tuple(
                str(r).strip() for r in (raw.get("redundant_with") or [])
                if r and str(r).strip()
            ),
            single_source_ok=bool(raw.get("single_source_ok", False)),
            compose=bool(raw.get("compose", True)),
            compose_from=tuple(_entry_compose_from(raw)),
            discogs_context=_parse_discogs_context(raw.get("discogs_context")),
        )

    # A genre that declares no family INHERITS the nearest declared one from its
    # ancestors (see ``GenreEntry.family_of``), so the vocabulary only states a
    # family where the hierarchy alone would put a genre in the wrong branch.
    genres = {
        gid: GenreEntry(
            id=entry.id,
            display=entry.display,
            parents=entry.parents,
            specificity=entry.specificity,
            family=entry.family or entry.family_of(genres),
            aliases=entry.aliases,
            # ⚠️ Carried through: this rebuild exists only to back-fill the
            # inherited family, and dropping scope here re-discarded every
            # rule a second time (the file parsed, and the value still arrived
            # empty at the selector).
            scope=entry.scope,
            redundant_with=entry.redundant_with,
            single_source_ok=entry.single_source_ok,
            compose=entry.compose,
            compose_from=entry.compose_from,
            discogs_context=entry.discogs_context,
        )
        for gid, entry in genres.items()
    }

    discogs_style_contexts: dict[str, dict[str, str]] = {}
    for gid, entry in genres.items():
        if not entry.discogs_context:
            continue
        for key_source in (entry.display, gid.replace("_", " ")):
            key = normalize_token(key_source)
            if key:
                discogs_style_contexts.setdefault(key, dict(entry.discogs_context))

    for gid, entry in genres.items():
        for alias in _entry_aliases(
            {"id": gid, "display": entry.display, "aliases": list(entry.aliases)}
        ):
            key = normalize_token(alias)
            if key:
                lookup.setdefault(key, gid)

    moods: dict[str, SimpleEntry] = {}
    mood_lookup: dict[str, str] = {}
    for raw in data.get("moods") or []:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("id") or "").strip()
        if not mid or mid in moods:
            continue
        entry = SimpleEntry(
            id=mid,
            display=str(raw.get("display") or mid).strip(),
            family=str(raw.get("family") or "other").strip(),
        )
        moods[mid] = entry
        for alias in _entry_aliases(raw):
            key = normalize_token(alias)
            if key:
                mood_lookup.setdefault(key, mid)

    geo = data.get("geography") or {}
    countries = _normalise_map(geo.get("countries") if isinstance(geo, dict) else {})
    regions = _normalise_map(geo.get("regions") if isinstance(geo, dict) else {})

    attrs = data.get("attributes") or {}
    attributes: dict[str, str] = {}
    attribute_lookup: dict[str, str] = {}
    if isinstance(attrs, dict):
        for group in ("performance", "content"):
            block = attrs.get(group)
            if not isinstance(block, dict):
                continue
            for attr_id, spellings in block.items():
                values = spellings if isinstance(spellings, list) else [spellings]
                for value in values:
                    key = normalize_token(value)
                    if key:
                        attribute_lookup.setdefault(key, str(attr_id))
                attributes.setdefault(str(attr_id), str(group))
    content = {k: v for k, v in attributes.items() if v == "content"}

    #: ``noise_values.values`` — matched on the NORMALISED token, so "1–4 wochen"
    #: and "1-4 wochen" (en dash vs hyphen) are one entry.
    noise_block = data.get("noise_values")
    raw_noise = noise_block.get("values") if isinstance(noise_block, dict) else noise_block
    noise_values = frozenset(
        token for token in (normalize_token(v) for v in (raw_noise or [])) if token
    )

    return Vocabulary(
        genres=genres,
        genre_lookup=lookup,
        moods=moods,
        mood_lookup=mood_lookup,
        countries=countries,
        regions=regions,
        attributes=attributes,
        attribute_lookup=attribute_lookup,
        content=content,
        noise_values=noise_values,
        source_path=path,
        is_override=is_override,
        errors=errors,
        notice=notice,
        base_version=base_version,
        shipped_version=shipped_version,
        override_format=override_format,
        conflicts=conflicts,
        # ⭐ Carried through so ``tokenize_values`` can read
        # ``protected_values`` without re-reading the file (a caller may have
        # built a vocabulary from an override or a test fixture).
        tokenizer=dict(data.get("tokenizer") or {}) if isinstance(data.get("tokenizer"), dict) else {},
        evidence_policy=(
            dict(data.get("evidence_policy") or {})
            if isinstance(data.get("evidence_policy"), dict) else {}
        ),
        discogs_style_contexts=discogs_style_contexts,
    )


def _normalise_map(block: Any) -> dict[str, str]:
    if not isinstance(block, dict):
        return {}
    out: dict[str, str] = {}
    for raw_key, value in block.items():
        if str(raw_key).startswith("_"):
            continue
        key = normalize_token(raw_key)
        if key and value:
            out[key] = str(value).strip()
    return out


def _root_of(entry: GenreEntry, by_id: dict[str, GenreEntry]) -> str:
    chain = entry.ancestors(by_id)
    return chain[-1] if chain else entry.id

# ---------------------------------------------------------------------------
# Tokenising composite values
# ---------------------------------------------------------------------------

#: Relatively safe separators — a genre name essentially never contains one.
_SAFE_SPLIT = re.compile(r"[;|\\]+")

#: Dangerous separators. ``/`` appears inside real labels (``death/doom``,
#: ``death/doom metal``) and ``&`` inside ``r&b`` / ``drum & bass``, so these are
#: only split when the WHOLE value failed to match anything.
_UNSAFE_SPLIT = re.compile(r"[/&+]+")

#: ``", "`` is how this codebase WRITES a genre list into a TEXT column
#: (``", ".join(genres)`` in the album blend, the VA sync and the genre resync).
_COMMA_SPLIT = re.compile(r"\s*,\s*")

#: ⭐ THE HARD DELIMITERS: sources use these to SEPARATE genres and never inside
#: a genre name. They are split FIRST, before any whole-value match, because a
#: whole-value match on a list is always wrong — see ``tokenize_values``.
#:
#: ``\`` is included because some source columns are backslash-delimited
#: ("Nu Metal\\Alternative Rock") and no genre name contains one.
_HARD_DELIMITERS = re.compile(r"[;,|\\]+")

#: ⭐ THE SOFT JOINERS: they separate genres in a list ("Funk / Soul") AND occur
#: inside real names ("death/doom", "r&b", "drum & bass"). Only split when the
#: whole value does not resolve.
_SOFT_JOINERS = re.compile(r"[/&+]+")

#: Values that are GENUINELY one name containing a hard delimiter. Kept in the
#: vocabulary JSON (``tokenizer.protected_values``) so they are editable rather
#: than hardcoded here; this is the fallback when the block is absent.
_DEFAULT_PROTECTED_VALUES = (
    "Folk, World, & Country",
    "Stage & Screen",
    "Brass & Military",
    "Children's",
)

#: A serialized array (``['Doom Metal', 'Rock']``). Inside one, commas ARE
#: separators — that is one context where splitting on ``,`` is safe outright.
_ARRAY_LIKE = re.compile(r"^\s*[\[{]")
_ALL_SPLIT = re.compile(r"[,;|\\/]+")
_STRIP_CHARS = " \t\r\n[]{}'\"\u2018\u2019\u201c\u201d"


def _flatten(raw: Any) -> list[str]:
    """Lists/dicts/JSON strings -> raw strings, WITHOUT splitting anything."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        for item in raw:
            out.extend(_flatten(item))
        return out
    if isinstance(raw, dict):
        out = []
        for value in raw.values():
            out.extend(_flatten(value))
        return out
    text = str(raw).strip()
    if not text or text.lower() in ("[]", "{}", "null", "none"):
        return []
    if text[:1] in "[{":
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
        if isinstance(parsed, (list, dict)):
            return _flatten(parsed)
    return [text]


def _tokenizer_config(vocab: "Vocabulary") -> tuple[frozenset[str], tuple[str, ...]]:
    """``(protected_normalised, soft_joiners)`` from the vocabulary's tokenizer block.

    ⭐ THE PROTECTED LIST LIVES IN THE JSON so it is editable, not hardcoded. The
    module constant is only the fallback for a vocabulary written before the
    block existed.
    """
    protected = _DEFAULT_PROTECTED_VALUES
    raw = getattr(vocab, "tokenizer", None) or {}
    listed = raw.get("protected_values") if isinstance(raw, dict) else None
    if isinstance(listed, list) and listed:
        protected = tuple(str(v) for v in listed if str(v or "").strip())
    return frozenset(normalize_token(v) for v in protected), protected


def _split_on_separators(text: str) -> list[str]:
    """Split on the separator hierarchy, most reliable first."""
    parts = _SAFE_SPLIT.split(text)
    if len(parts) == 1:
        parts = _COMMA_SPLIT.split(text)
    if len(parts) == 1:
        parts = _UNSAFE_SPLIT.split(text)
    return parts


def _all_parts_are_known(parts: list[str], vocab: "Vocabulary") -> bool:
    """Every part resolves to something the vocabulary knows.

    ⭐ THIS IS WHAT SEPARATES A LIST FROM A NAME. "Rock, Pop" splits into two
    genres, so it was a list. "death/doom" splits into ``death`` (unknown) and
    ``doom``, so it is one name and must stay whole.
    """
    candidates = [p.strip() for p in parts if p and p.strip()]
    if len(candidates) < 2:
        return False
    return all(vocab.classify(p).kind != KIND_UNKNOWN for p in candidates)


def tokenize_values(raw: Any, vocab: "Vocabulary") -> list[str]:
    """Split a raw source value into candidate tokens.

    ⭐⭐ HARD DELIMITERS SPLIT FIRST, WITHOUT A WHOLE-VALUE MATCH.

    ``;`` ``,`` ``|`` are how a source SEPARATES genres; they never appear inside
    one. Matching the whole value first made "Rock, Pop" resolve to ``pop_rock``,
    because ``normalize_token`` deleted the comma and produced the same key as
    "Pop Rock" — and that is not a Pop Rock edge case:

        Pop, Metal   -> Glam Metal (via the "pop metal" alias)   <- worst case
        Punk, Rock   -> Punk (the Rock reading was lost)
        Folk, Rock   -> Folk Rock          Industrial, Metal -> Industrial Metal
        Alternative, Rock -> Alternative Rock     Emo, Pop -> Emo Pop

    Any two genre names that together spell a compound genre collided, so the
    list had to be split before anything else was considered.

    ⭐ PROTECTED VALUES ARE THE ONE EXCEPTION. A handful of real names DO contain
    a comma ("Folk, World, & Country"). They are listed in the vocabulary under
    ``tokenizer.protected_values`` and matched whole, before splitting.

    ⭐ SOFT JOINERS (``/`` ``&`` ``+``) MATCH THE WHOLE VALUE FIRST. They separate
    genres in "Funk / Soul" but occur inside real names — ``death/doom``, ``r&b``,
    ``drum & bass`` — so they only split once the whole value fails to resolve.

    Duplicates are collapsed, so a value listed twice by one source counts once.
    """
    tokens: list[str] = []
    protected, _ = _tokenizer_config(vocab)

    for item in _flatten(raw):
        text = item.strip()
        if not text:
            continue

        parts: list[str]
        if _ARRAY_LIKE.match(text):
            # Inside a serialized array every separator is unambiguous.
            parts = _ALL_SPLIT.split(text.strip("[]{}"))
        elif normalize_token(text) in protected:
            # ⭐ A REAL NAME CONTAINING A COMMA — "Folk, World, & Country".
            tokens.append(text)
            continue
        elif _HARD_DELIMITERS.search(text):
            # ⭐ HARD DELIMITERS SPLIT UNCONDITIONALLY.
            parts = _HARD_DELIMITERS.split(text)
            # A soft joiner inside one part is still ambiguous, so each part
            # gets the whole-first treatment below.
            expanded: list[str] = []
            for part in parts:
                piece = part.strip()
                if not piece:
                    continue
                if _SOFT_JOINERS.search(piece) and (
                    vocab.classify(piece).kind == KIND_UNKNOWN
                ):
                    expanded.extend(
                        p.strip() for p in _SOFT_JOINERS.split(piece) if p.strip()
                    )
                else:
                    expanded.append(piece)
            parts = expanded
        elif _SOFT_JOINERS.search(text):
            # ⭐ SOFT JOINERS MATCH WHOLE FIRST: death/doom, r&b, drum & bass.
            if vocab.classify(text).kind != KIND_UNKNOWN:
                parts = [text]
            else:
                parts = [
                    p.strip() for p in _SOFT_JOINERS.split(text) if p.strip()
                ]
        elif vocab.classify(text).kind != KIND_UNKNOWN:
            parts = [text]
        else:
            parts = [text]

        for part in parts:
            cleaned = part.strip(_STRIP_CHARS)
            if cleaned and cleaned.lower() not in ("null", "none"):
                tokens.append(cleaned)

    seen: set[str] = set()
    unique: list[str] = []
    for token in tokens:
        key = normalize_token(token)
        if key and key not in seen:
            seen.add(key)
            unique.append(token)
    return unique


# ---------------------------------------------------------------------------
# Saving (the Config page)
# ---------------------------------------------------------------------------

def read_override_text() -> str:
    """The effective vocabulary as JSON text for the Config page.

    The editor always shows the merged result (shipped base + user diff), so a
    save can be diffed against the shipped base again.
    """
    try:
        get_vocabulary()
        if _CACHE_DATA is not None:
            return json.dumps(_CACHE_DATA, ensure_ascii=False, indent=2)
    except Exception:
        pass
    path = override_vocabulary_path()
    if not os.path.isfile(path):
        path = DEFAULT_VOCABULARY_PATH
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except Exception as exc:
        logger.warning("Could not read the genre vocabulary", path=path, error=str(exc))
        return ""


def save_vocabulary_text(text: str) -> dict[str, Any]:
    """Validate *text* and write it as a base-versioned override diff.

    The Config page edits the effective vocabulary. Saving stores only the
    difference from the shipped base, so future shipped updates still reach
    untouched entries while user edits are preserved.
    """
    try:
        data = json.loads(text or "")
    except Exception as exc:
        return {"success": False, "error": f"invalid JSON: {exc}"}

    errors = validate_vocabulary(data)
    if errors:
        return {
            "success": False,
            "error": "the vocabulary is not valid",
            "problems": errors[:20],
            "problem_count": len(errors),
        }

    shipped_data, shipped_errors = _load_shipped_data()
    if shipped_errors:
        return {
            "success": False,
            "error": "the shipped vocabulary is not valid",
            "problems": shipped_errors[:20],
            "problem_count": len(shipped_errors),
        }

    override_doc = _diff_override(shipped_data, data)
    override_errors = _validate_diff_override(override_doc)
    if override_errors:
        return {
            "success": False,
            "error": "the override could not be built",
            "problems": override_errors[:20],
            "problem_count": len(override_errors),
        }
    merged, _conflicts = _merge_override(shipped_data, override_doc)
    merged_errors = validate_vocabulary(merged)
    if merged_errors:
        return {
            "success": False,
            "error": "the merged vocabulary is not valid",
            "problems": merged_errors[:20],
            "problem_count": len(merged_errors),
        }

    path = override_vocabulary_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Write-then-rename: the scan may be reading this file concurrently, and
        # a truncated read would look like an empty vocabulary.
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(override_doc, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as exc:
        logger.error("Could not save the genre vocabulary", path=path, error=str(exc))
        return {"success": False, "error": str(exc)}

    clear_vocabulary_cache()
    vocab = get_vocabulary()
    logger.info(
        "Genre vocabulary saved",
        path=path,
        genres=len(vocab.genres),
        moods=len(vocab.moods),
        base_version=vocab.base_version,
        conflicts=len(vocab.conflicts),
    )
    return {
        "success": True,
        "path": path,
        "genres": len(vocab.genres),
        "moods": len(vocab.moods),
        "countries": len(vocab.countries),
        "base_version": vocab.base_version,
        "shipped_version": vocab.shipped_version,
        "override_format": vocab.override_format,
        "conflicts": list(vocab.conflicts),
    }


def migrate_legacy_override(*, write: bool = False) -> dict[str, Any]:
    """Convert a stale legacy FULL override into a base-versioned diff override.

    ⭐ WHY THIS EXISTS.

    A legacy full override whose ``version`` differs from the shipped version is
    IGNORED (shipped vN wins) and reported as a conflict — the user's edits are
    silently inactive. Saving from the Config page does not bring them back
    either: the editor shows the effective (shipped) vocabulary, so the save
    writes an empty diff and replaces the legacy file.

    This diffs the legacy document against the CURRENT shipped vocabulary and
    writes the result as a base-versioned override:
      * entries present in both and different -> the legacy value is carried over;
      * entries added by the legacy -> carried over;
      * entries only in the shipped vocabulary (newer shipped additions) -> NOT
        removed.

    ⚠️ The legacy file cannot tell a user edit apart from a v6→v7 shipped change:
    every entry that differs is carried over. Review the returned ``changed`` /
    ``added`` lists before using ``write=True``. With ``write=True`` the legacy
    file is backed up to ``<path>.legacy-v<N>.bak`` before being replaced.
    """
    path = override_vocabulary_path()
    if not os.path.isfile(path):
        return {"success": False, "error": "no vocabulary override file to migrate"}
    try:
        with open(path, encoding="utf-8") as handle:
            legacy = json.load(handle)
    except Exception as exc:
        return {"success": False, "error": f"override unreadable: {exc}"}
    if not isinstance(legacy, dict):
        return {"success": False, "error": "override must be a JSON object"}
    if _is_diff_override(legacy):
        return {"success": False, "error": "override is already a base-versioned diff"}

    legacy_version = legacy.get("version")
    shipped_data, shipped_errors = _load_shipped_data()
    if shipped_errors:
        return {
            "success": False,
            "error": "the shipped vocabulary is not valid",
            "problems": shipped_errors[:20],
            "problem_count": len(shipped_errors),
        }
    shipped_version = shipped_data.get("version")
    if legacy_version == shipped_version:
        return {
            "success": False,
            "error": (
                f"the legacy override already matches the shipped version "
                f"(v{shipped_version}); nothing to migrate"
            ),
        }

    effective = copy.deepcopy(shipped_data)
    added: list[str] = []
    changed: list[str] = []

    def _merge_section(section: str) -> None:
        shipped_entries = {
            str(entry.get("id")): entry
            for entry in (shipped_data.get(section) or [])
            if isinstance(entry, dict) and entry.get("id")
        }
        effective_list = [
            dict(entry)
            for entry in (shipped_data.get(section) or [])
            if isinstance(entry, dict)
        ]
        positions = {
            str(entry.get("id")): index
            for index, entry in enumerate(effective_list)
            if entry.get("id")
        }
        for entry in legacy.get(section) or []:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            entry_id = str(entry.get("id"))
            if entry_id not in shipped_entries:
                effective_list.append(copy.deepcopy(entry))
                added.append(entry_id)
            elif _canonical_json(entry) != _canonical_json(shipped_entries[entry_id]):
                effective_list[positions[entry_id]] = copy.deepcopy(entry)
                changed.append(entry_id)
        effective[section] = effective_list

    _merge_section("genres")
    _merge_section("moods")

    shipped_geo = (
        shipped_data.get("geography")
        if isinstance(shipped_data.get("geography"), dict)
        else {}
    )
    legacy_geo = (
        legacy.get("geography") if isinstance(legacy.get("geography"), dict) else {}
    )
    effective_geo = copy.deepcopy(shipped_geo)
    for section in ("countries", "regions"):
        shipped_map = (
            shipped_geo.get(section) if isinstance(shipped_geo.get(section), dict) else {}
        )
        legacy_map = (
            legacy_geo.get(section) if isinstance(legacy_geo.get(section), dict) else {}
        )
        target = effective_geo.get(section)
        if not isinstance(target, dict):
            target = dict(shipped_map)
            effective_geo[section] = target
        for key, value in legacy_map.items():
            if key not in shipped_map or _canonical_json(value) != _canonical_json(
                shipped_map[key]
            ):
                target[key] = copy.deepcopy(value)
    effective["geography"] = effective_geo

    for key in ("attributes", "noise_values", "tokenizer", "evidence_policy"):
        if key in legacy and _canonical_json(legacy.get(key)) != _canonical_json(
            shipped_data.get(key)
        ):
            effective[key] = copy.deepcopy(legacy.get(key))

    override_doc = _diff_override(shipped_data, effective)
    override_errors = _validate_diff_override(override_doc)
    if override_errors:
        return {
            "success": False,
            "error": "the migrated override is not valid",
            "problems": override_errors[:20],
            "problem_count": len(override_errors),
        }
    merged, _conflicts = _merge_override(shipped_data, override_doc)
    merged_errors = validate_vocabulary(merged)
    if merged_errors:
        return {
            "success": False,
            "error": "the merged vocabulary is not valid",
            "problems": merged_errors[:20],
            "problem_count": len(merged_errors),
        }

    result: dict[str, Any] = {
        "success": True,
        "path": path,
        "legacy_version": legacy_version,
        "shipped_version": shipped_version,
        "changed": sorted(set(changed)),
        "added": sorted(set(added)),
        "wrote": False,
    }
    if write:
        backup = f"{path}.legacy-v{legacy_version}.bak"
        try:
            os.replace(path, backup)
        except Exception as exc:
            return {"success": False, "error": f"could not back up the legacy override: {exc}"}
        try:
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(override_doc, handle, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception as exc:
            try:
                os.replace(backup, path)
            except Exception:
                pass
            return {"success": False, "error": str(exc)}
        clear_vocabulary_cache()
        vocab = get_vocabulary()
        result.update({
            "wrote": True,
            "backup": backup,
            "override_format": vocab.override_format,
            "base_version": vocab.base_version,
            "conflicts": list(vocab.conflicts),
        })
    return result


def auto_migrate_legacy_override() -> dict[str, Any]:
    """Boot-time migration of a stale legacy FULL override into a diff override.

    ⭐ SHIPS THE OVERRIDE ON THE NEXT START. When the user's override file is a
    legacy FULL vocabulary whose ``version`` differs from the shipped
    vocabulary, the loader IGNORES it (shipped wins) and reports conflicts — so
    its edits stay inactive until someone runs
    ``tools/migrate_genre_vocabulary_override.py``. Startup calls this instead:
    the legacy edits are diffed against the shipped vocabulary and saved as a
    base-versioned diff override (the legacy file is backed up to
    ``<path>.legacy-v<N>.bak``), so the override takes effect on this start.

    Idempotent and never raises. A normal boot pays nothing: the cheap header
    check (two raw JSON reads, no validation) returns early when there is no
    override, it is already a diff, or its version matches the shipped one.
    """
    try:
        path = override_vocabulary_path()
        if not os.path.isfile(path):
            return {"success": True, "migrated": False, "reason": "no override file"}
        try:
            with open(path, encoding="utf-8") as handle:
                current = json.load(handle)
        except Exception as exc:
            return {
                "success": False,
                "migrated": False,
                "error": f"override unreadable: {exc}",
            }
        if not isinstance(current, dict):
            return {
                "success": False,
                "migrated": False,
                "error": "override must be a JSON object",
            }
        if _is_diff_override(current):
            return {
                "success": True,
                "migrated": False,
                "reason": "already a diff override",
            }
        try:
            with open(DEFAULT_VOCABULARY_PATH, encoding="utf-8") as handle:
                shipped_version = (json.load(handle) or {}).get("version")
        except Exception as exc:
            return {
                "success": False,
                "migrated": False,
                "error": f"shipped vocabulary unreadable: {exc}",
            }
        if current.get("version") == shipped_version:
            return {
                "success": True,
                "migrated": False,
                "reason": "override version matches shipped",
            }

        result = migrate_legacy_override(write=True)
        if not result.get("success"):
            logger.warning(
                "Legacy genre-vocabulary override auto-migration failed",
                path=path,
                error=result.get("error"),
            )
            return {**result, "migrated": False}

        logger.info(
            "Legacy genre-vocabulary override auto-migrated to a diff override",
            path=path,
            legacy_version=result.get("legacy_version"),
            shipped_version=result.get("shipped_version"),
            changed=len(result.get("changed") or []),
            added=len(result.get("added") or []),
            backup=result.get("backup"),
        )
        try:
            from helpers.logging_config import log_unified

            log_unified(
                f"[GENRE] Legacy genre vocabulary override "
                f"v{result.get('legacy_version')} auto-migrated to a "
                f"v{result.get('shipped_version')} diff "
                f"({len(result.get('changed') or [])} changed, "
                f"{len(result.get('added') or [])} added); "
                f"legacy file backed up to {result.get('backup')}"
            )
        except Exception:
            pass
        return {**result, "migrated": True}
    except Exception as exc:
        logger.warning(
            "Legacy genre-vocabulary override auto-migration failed",
            error=str(exc),
        )
        return {"success": False, "migrated": False, "error": str(exc)}


def reset_vocabulary() -> dict[str, Any]:
    """Delete the override, falling back to the shipped default."""
    path = override_vocabulary_path()
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception as exc:
        return {"success": False, "error": str(exc)}
    clear_vocabulary_cache()
    vocab = get_vocabulary()
    return {
        "success": True,
        "reset": True,
        "genres": len(vocab.genres),
        "source_path": vocab.source_path,
        "base_version": vocab.base_version,
        "shipped_version": vocab.shipped_version,
        "override_format": vocab.override_format,
    }

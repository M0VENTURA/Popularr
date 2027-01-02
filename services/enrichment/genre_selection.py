"""Genre selection: score canonical candidates, condense the hierarchy, select.

The reported problem
--------------------
> Your current "top three genres" approach is sensible, but the selection stage is
> happening too early. The main issue is not the limit of three. It is that broad
> parents, precise subgenres, moods, geography, formats, and malformed source tags
> are all competing for the same three positions.

``genre_vocabulary`` answers "what kind of value is this?". This module is the
rest of the pipeline, in the order the report specifies:

    parse -> normalize -> classify -> canonicalize -> score
          -> condense hierarchy -> select -> write

Scoring NEVER runs on raw values. That ordering is the whole point: scoring first
is what let ``rock`` outrank ``melodic death metal`` and let a German artist's
nationality occupy a genre slot.

Entity levels (the part that was missing entirely)
--------------------------------------------------
Evidence is aggregated by ``canonical genre × source × entity level``, because the
three levels are not equally reliable:

| entity | weight | why |
|---|---|---|
| track | 1.00 | the recording's own tags — the most specific evidence |
| album | 0.70 | the release's tags — more specific than the artist, less than the track |
| artist | 0.35 | an artist spans styles; this is SUPPORT, not a verdict |

The old engine flattened all three into one map keyed only by source, so an
artist-level ``rock`` tag carried the same authority as a track-level
``melodic death metal`` one. Callers declare a level with the ``source@entity``
key convention; a bare ``source`` key is treated as ``track``.

Thresholds are on CONFIDENCE, not raw score
-------------------------------------------
``score`` is a weighted sum and can exceed 1 (the report's own worked example
reaches 2.54), so the report's "must exceed 0.70" cannot be applied to it
directly. Confidence is therefore ``score / reference``, where ``reference`` is
what ONE strong track-level source at rank 0 produces — i.e. confidence 1.0 means
"as well supported as a single authoritative source can make it". That
calibration reproduces the report's stated outcomes for its own examples, and
every number is configurable.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

import structlog

from services.enrichment.genre_gates import independent_source_groups
from services.enrichment.genre_vocabulary import (
    KIND_GENRE,
    Vocabulary,
    get_vocabulary,
    normalize_token,
)

logger = structlog.get_logger(__name__)

#: Entity levels, most to least specific.
ENTITY_TRACK = "track"
ENTITY_ALBUM = "album"
ENTITY_ARTIST = "artist"

ENTITY_ORDER: tuple[str, ...] = (ENTITY_TRACK, ENTITY_ALBUM, ENTITY_ARTIST)

#: A source key may carry its entity level as ``source@entity``.
ENTITY_SEPARATOR = "@"

#: Rank decay: the k-th tag a source lists is weaker evidence than its first.
#: Kept from the existing engine — it is the "source popularity" term.
def _rank_decay(rank: int) -> float:
    import math

    return 1.0 / math.log2(rank + 2)


@dataclass
class Contribution:
    """One source's assertion of one canonical genre."""

    source: str
    entity: str
    weight: float
    raw: str


@dataclass
class Candidate:
    """A canonical genre, with everything known about its support."""

    genre_id: str
    display: str
    family: str
    specificity: int
    score: float = 0.0
    confidence: float = 0.0
    sources: set[str] = field(default_factory=set)
    entities: set[str] = field(default_factory=set)
    contributions: list[Contribution] = field(default_factory=list)
    manual: bool = False
    #: Kept by the corroboration gate's last-resort rescue. Such a candidate is
    #: the ONLY answer left when the providers disagreed, so the confidence
    #: floors must not discard it and blank the track — see
    #: ``require_source_corroboration``.
    rescued: bool = False
    #: Named by BOTH MusicBrainz and ListenBrainz at track level — the
    #: position-3 concession. See ``select_genres``.
    metabrainz_pair: bool = False
    #: True when its evidence came only from a source declared root-only
    #: (Discogs top-level genre). Such a candidate can support a root fallback
    #: but must not occupy a slot while a non-root genre qualifies.
    root_only: bool = False
    #: Derived from its declared parents by ``compose_component_genres``. Such a
    #: candidate is a REFINEMENT of evidence the selection already accepted, not
    #: a weak independent genre, so the confidence/relative floors must not drop
    #: it back to its components — see ``select_genres``.
    composed: bool = False
    #: Composed from components in DIFFERENT families (Hip-Hop + Funk Metal ->
    #: Rap Metal, Hardcore Punk + Thrash Metal -> Crossover Thrash). The
    #: providers named the parents, not this cross-family hybrid, so its
    #: inherited ``sources`` are not independent corroboration — the
    #: album-majority safeguard must not treat it as one.
    cross_family_composed: bool = False

    @property
    def entity_count(self) -> int:
        return len(self.entities)

    def has_entity(self, entity: str) -> bool:
        return entity in self.entities

    def best_entity(self) -> str:
        for entity in ENTITY_ORDER:
            if entity in self.entities:
                return entity
        return ENTITY_ARTIST

    def to_dict(self) -> dict[str, Any]:
        return {
            "genre": self.display,
            "id": self.genre_id,
            "score": round(self.score, 3),
            "confidence": round(self.confidence, 3),
            "sources": sorted(self.sources),
            "entities": sorted(self.entities),
            "specificity": self.specificity,
            "family": self.family,
            "manual": self.manual,
            "parent_support_score": round(
                float(getattr(self, "parent_support_score", 0.0) or 0.0), 3
            ),
            "rescue_route": getattr(self, "rescue_route", None),
            "rescued": self.rescued,
            "composed": self.composed,
            "evidence": [
                {
                    "provider": c.source,
                    "entity": c.entity,
                    "raw_value": c.raw,
                    "weight": round(c.weight, 3),
                }
                for c in self.contributions
            ],
        }


@dataclass(frozen=True)
class SelectionSettings:
    """Every tunable, with the report's recommended starting values."""

    #: How many MUSICAL genres survive cleanup and reach the tag. This is the
    #: stored cardinality, not the pool — see :attr:`selection_pool`.
    max_genres: int = 4
    #: How many candidates are taken from the ranking BEFORE the collection
    #: policy runs. The policy needs a few alternatives to choose between: with
    #: only the final count in hand, suppressing a rock genre leaves an empty
    #: slot that cannot be back-filled by the next-best candidate.
    selection_pool: int = 6
    #: ── Candidate clamp (the "clamp AFTER classification" boundaries) ──────
    #: Per-source raw values considered, before classification. A provider that
    #: returns a whole chart list cannot flood the pool.
    raw_values_per_source: int = 20
    #: Distinct canonical GENRE candidates kept, by score, before selection.
    canonical_genres_total: int = 12
    #: Maximum final CORE genres (markers excluded); the hard cap on cardinality.
    final_core_genres: int = 3
    #: Maximum performance/seasonal markers appended beside the core genres.
    #: ``None`` keeps every marker the vocabulary declares.
    marker_limit: int | None = 2
    #: The collection policy: an accepted metal genre (other than Nu Metal)
    #: removes rock-family genres from the final set.
    metal_suppresses_rock: bool = True
    #: How much metal evidence the policy needs before it may overrule a STRONGER
    #: rock body of evidence. Metal must reach this fraction of the rock side's
    #: total score, or the policy declines and both sides stand.
    #:
    #: Without this the rule fired on the mere PRESENCE of a metal tag, so a
    #: post-hardcore/emo track carrying two stray metal tags lost Alternative
    #: Rock, Emo and Pop Rock — the genres that actually describe it — and came
    #: out "Post-Hardcore, Alternative Metal, Heavy Metal".
    #:
    #: 0.8, not 1.0: the intended cases (Gothic Rock + Gothic Metal, Folk Rock +
    #: Folk Metal) are close calls where the metal side is usually the LOWER
    #: score, and requiring parity would switch the policy off for exactly the
    #: pairs it exists to settle. Measured against the reported track, whose
    #: metal/rock ratio is 0.62.
    metal_over_rock_min_ratio: float = 0.8
    #: HOW the policy decides: ``"share"`` (default) or ``"pair"``.
    #:
    #: * ``"share"`` — the metal family's SHARE of the combined rock+metal
    #:   evidence, with roots excluded. Rock survives whenever metal is a
    #:   minority reading. This is the measured rule: over the reported library it
    #:   cut wrongly-stripped rock from 3.4% of tracks to 0.8%, and 0.55 / 0.60 /
    #:   0.67 gave nearly identical results, so the middle value is safe.
    #: * ``"pair"`` — the previous per-pair ratio (``metal_over_rock_min_ratio``).
    #:   Kept because it is the only way to reproduce the old outcome exactly;
    #:   it is NOT the default.
    metal_over_rock_mode: str = "share"
    #: With ``mode="share"``: the metal family must be at least this share of the
    #: rock+metal evidence before rock-family genres are removed.
    metal_over_rock_min_share: float = 0.6
    #: Exclude ``specificity == 0`` roots from that share.
    #:
    #: ⚠️ NOT OPTIONAL IN PRACTICE. A bare ``Rock`` tag scores highly BECAUSE it
    #: is generic (Discogs "Rock" + MusicBrainz "rock" outscore most subgenres),
    #: so counting it would let the umbrella decide the very question it is
    #: supposed to be excluded from.
    metal_over_rock_exclude_roots: bool = True
    #: Bare family genres ("Rock", "Punk", "Electronic", "Pop") are a FALLBACK:
    #: they only take a slot when nothing more specific qualifies.
    #:
    #: ⭐ 12% of genre slots were these generic names. Because a root is the
    #: highest-scoring tag, it also SET the relative floor — and then knocked out
    #: the real subgenre that scored below it. Making them fallback-only cut
    #: generic slots to 3.4% and raised the share of acceptable genres on the
    #: labelled tracks from 86% to 93%.
    root_fallback_only: bool = True
    #: Whether the root fallback is limited to the SAME family.
    #:
    #: ⭐ ``true`` (the requested rule): a specificity-0 root is ordered last only
    #: against a more specific genre OF ITS OWN FAMILY. "Rock + Hard Rock" -> Hard
    #: Rock, but "Punk" beside "Hard Rock" is KEPT — punk is its own family, so the
    #: hard rock tells us nothing about whether the punk root is redundant.
    #:
    #: ⚠️ ``false`` restores the older, blunter reading: every root is ordered
    #: last whenever ANY specific genre exists. That is what the first
    #: implementation did, and it dropped ``Pop`` beside ``Synthpop`` (electronic
    #: family) and a lone ``Reggae`` beside an unrelated metal genre.
    root_fallback_same_family_only: bool = True
    #: ``{0-based position: (allowed evidence levels)}``.
    #:
    #: Read from the vocabulary's ``evidence_policy.positions[].requires_levels_any``,
    #: which the loader previously discarded — so positions 2 and 3 could be filled
    #: by ARTIST-only evidence, and the same genre then appeared on every track of
    #: every album by that artist.
    position_levels: dict[int, tuple[str, ...]] = field(default_factory=dict)
    #: If condensing would leave NO genre at position 1, re-select without it.
    #:
    #: ⚠️ THIS IS A BUG IN THE CURRENT DESIGN, not a preference. On The Trooper,
    #: Heavy Metal (1.68) is condensed into a narrower genre that scores 0.59 on
    #: one source; that narrower genre then fails the 0.60 floor for position 1,
    #: and the track comes out with NO genre at all despite having had a
    #: well-supported one.
    restore_parent_if_empty: bool = True
    #: Artist-only evidence may only add a genre whose family ALREADY appears in
    #: track/album evidence.
    #:
    #: Aimed at Nu Metal arriving on a rock track purely from the artist's own
    #: tags ("Even Flow" by Pearl Jam): the artist genre describes the act, so it
    #: may confirm a family the recording already belongs to but must not
    #: introduce a different one.
    artist_only_same_family: bool = True
    #: Honour each vocabulary entry's ``redundant_with`` list after the slots are
    #: decided. Freed slots are refilled conservatively from eligible candidates.
    declared_redundancy: bool = True
    #: Position 3 may accept ONE source group when the genre is named by both
    #: MusicBrainz and ListenBrainz at track level AND its family is not already
    #: represented in positions 1-2.
    #:
    #: ⚠️ The ordinary rule needs two INDEPENDENT source groups. MusicBrainz and
    #: ListenBrainz both resolve through MetaBrainz, so they count as ONE group —
    #: which is why a genre corroborated by exactly those two still failed the
    #: gate and left the third slot empty on tracks with a thin but real third
    #: reading.
    position3_new_family: bool = True
    #: Nu Metal on its own is a metal/rock crossover, so it does NOT suppress
    #: the approved rock companions below.
    nu_metal_exception: bool = True
    #: Genres kept beside Nu Metal. Deliberately a short list: extending it to
    #: every rock genre would make the exception swallow the whole policy.
    #:
    #: ⚠️ ``alternative_rock`` WAS REMOVED from this list. The collection's rule
    #: is "Nu Metal should be able to be aligned with Hard Rock, but not
    #: Alternative Rock" — Nu Metal descends from Alternative Rock, so pairing
    #: them restated the same identity at two specificities rather than naming
    #: the crossover. Hard Rock is the genuine companion.
    nu_metal_rock_companions: tuple[str, ...] = ("hard_rock", "post_grunge")
    #: Drop a specificity-0 family root ("Metal", "Rock") when a more specific
    #: genre of the same family is also selected.
    remove_generic_parents: bool = True
    #: source -> weight (the report's "recommended starting weights").
    source_weights: dict[str, float] = field(default_factory=dict)
    #: entity level -> weight.
    entity_weights: dict[str, float] = field(default_factory=dict)
    #: Bonus for corroboration across INDEPENDENT sources.
    agreement_2: float = 0.30
    agreement_3: float = 0.20
    #: Per-point bonus for a more specific genre.
    specificity_bonus: float = 0.05
    #: Subtracted when every contribution is artist-level.
    artist_only_penalty: float = 0.15
    #: Subtracted from a microgenre (specificity 3) with a single source.
    microgenre_single_source_penalty: float = 0.10
    #: Confidence floors, by position (1-based). The fourth entry exists because
    #: the final count is now up to four; a position beyond this tuple reuses the
    #: last value rather than dropping its requirement entirely.
    thresholds: tuple[float, ...] = (0.60, 0.45, 0.35, 0.35)
    #: Each position must also reach this fraction of the position ABOVE it,
    #: measured on raw score.
    #:
    #: ⚠️ The report's prose says 45% for position 2 and 55% for position 3, but
    #: its own worked example has position 3 at 45% of position 2 (0.74 / 1.66)
    #: — the prose rule would reject the trio the example says to save. The
    #: example is the checkable statement, so ~45% is used for both and the value
    #: is configurable. The rule's JOB is to stop a much weaker candidate taking
    #: a slot, and 45% does that; 55% additionally rejects the report's own case.
    relative_floors: tuple[float, ...] = (0.0, 0.45, 0.45, 0.45)
    #: At most this many genres from one family branch...
    family_slot_limit: int = 2
    #: ...unless the extra one has track-level evidence from this many sources.
    family_override_sources: int = 2
    #: A family whose total score is below this share of the strongest family
    #: is treated as an outlier and removed before slots are filled.
    family_consensus_min_share: float = 0.30
    #: Pairs that must NOT be collapsed to their ancestor.
    keep_together: frozenset[tuple[str, str]] = frozenset()
    #: Pairs collapsed to the broader one ONLY when the narrower is unsupported.
    conditional_keep: frozenset[tuple[str, str]] = frozenset()
    #: Pairs that must NEVER both survive. The broader ancestor is dropped even
    #: when it scores higher, so a track carries ONE identity from the pair.
    mutually_exclusive: frozenset[tuple[str, str]] = frozenset()
    #: A more specific descendant replaces its ancestor only when it reaches
    #: this fraction of the ancestor's score. A weaker ``synthpop`` must not
    #: delete the better-supported ``pop`` tag.
    ancestor_replace_min_ratio: float = 0.80
    #: Prefer a more specific DESCENDANT over its ancestor only when the child is
    #: genuinely supported. A weakly supported child (below
    #: :attr:`minimum_child_score_ratio` of the parent's score) must not delete a
    #: better-supported parent — e.g. a stray "Power Metal" tag must not erase a
    #: strong "Heavy Metal" result. At 0.86 of the parent's support the child
    #: survives (the reported Power Metal vs Heavy Metal case).
    prefer_specific_descendant: bool = True
    #: The child's minimum share of the parent's score for the ancestor rule to
    #: apply.
    minimum_child_score_ratio: float = 0.70
    #: Prefer a DIRECTLY EVIDENCED specific genre over the generic ancestor that
    #: was selected instead. Track/album evidence for a specific child must not
    #: lose to a broad parent (Traditional Doom Metal vs Doom Metal, Melodic
    #: Metalcore vs Metalcore, Progressive Death Metal vs its two components).
    prefer_specific_evidence: bool = True
    #: The existing Final Genres are never evidence; they may only break a tie
    #: within this score epsilon, to avoid pointless churn.
    existing_tie_break_epsilon: float = 0.03
    #: A directly evidenced specific genre is helped by its generic parent's
    #: evidence: the parent supports the child, but the child never supports the
    #: parent. This is asymmetric on purpose — a broad provider tag must not beat
    #: the specific genre it merely subsumes.
    parent_support_enabled: bool = True
    #: How much of a parent contribution is credited to a specific child
    #: (Discogs Metalcore 0.75 × 0.35 = 0.2625 added to Melodic Metalcore).
    parent_support_compatibility: float = 0.35
    #: How much support a narrower metal genre needs before it may absorb the
    #: ``heavy_metal`` umbrella. The rule exists so "Heavy Metal is the Same as
    #: Metal" keeps working beside Thrash/Death/Power Metal, but it must not let
    #: a STRAY tag delete the best-supported answer:
    #:
    #:     Judas Priest - Redeemer of Souls
    #:         Heavy Metal   3 sources, score 2.87
    #:         Nu Metal      1 source,  score 0.95   <- ratio 0.33
    #:
    #: Absorbing on mere presence made that track "Nu Metal". Measured across
    #: the collection, legitimate absorptions have a median ratio of 1.35 and a
    #: 10th percentile of 0.53, so 0.60 removes the weak tail without disabling
    #: the rule: Heavy Metal beside Thrash/Death/Black/Power still condenses,
    #: and so does the album-level "Heavy Metal + Nu Metal" case (ratio 0.75).
    umbrella_absorb_min_ratio: float = 0.60
    #: When NOTHING else produced a genre, accept the best local audio-derived
    #: candidate (Essentia) even though its weight cannot clear the first-slot
    #: floor on its own.
    #:
    #: 0.45 (Essentia's weight) can never reach 0.60, so as pure corroboration it
    #: only ever reinforces or fills later slots — correct when provider evidence
    #: exists, useless when it does not. A track whose ONLY evidence is acoustic
    #: analysis would get no genres at all, which is what "stored, scanned and
    #: pooled but never used" looked like on the library.
    #:
    #: ⭐ THIS IS A FALLBACK, NOT A PROMOTION. It fires exclusively when the
    #: provider pool produced nothing, so it cannot displace or outrank a
    #: MusicBrainz/Last.fm/Discogs result.
    essentia_fallback: bool = True
    #: A genre must be backed by at least this many INDEPENDENT sources to take
    #: a final slot.
    #:
    #: ⭐⭐ THE SINGLE-SOURCE PROBLEM.
    #:
    #: A lone MusicBrainz release tag scores ``1.00 × 0.70`` = 0.70, which clears
    #: the 0.60 first-slot floor on its own. So one odd tag on one release was
    #: enough to become a track's genre — the reported Green Day "Rock; Jazz;
    #: Trance", Lacuna Coil "Gothic Metal; Blues", Arch Enemy "…; Black Metal",
    #: and Avenged Sevenfold "…; Symphonic Metal". In each case MusicBrainz said
    #: it and NOTHING else did.
    #:
    #: ``agreement_2`` already REWARDED corroboration but never required it.
    #: This makes it a gate.
    #:
    #: ⚠️ MANUAL IS EXEMPT — a user correction must never be second-guessed.
    #: ⚠️ Set to 1 to restore the old "trust any single source" behaviour.
    min_independent_sources: int = 2
    #: Source key the fallback may rescue from. Only LOCAL audio analysis is
    #: eligible: a provider is never "nothing else exists" in the same sense,
    #: because a lone provider tag is exactly the weak evidence the floors exist
    #: to reject.
    fallback_source: str = "essentia"


#: The report's "recommended starting values" for provider trust. Deliberately
#: NOT the legacy ``genres.weights`` block: that one was tuned for the old
#: vote-counting engine and puts Last.fm above ListenBrainz, which the report
#: reverses. Both blocks coexist so switching engines switches the whole model.
DEFAULT_SOURCE_WEIGHTS: dict[str, float] = {
    "musicbrainz": 1.00,   # proper genres: the strongest controlled signal
    "musicbrainz_tags": 0.65,  # free-form folksonomy: must pass classification
    "wikidata": 0.80,
    "listenbrainz": 0.85,
    "lastfm": 0.00,          # SPEC §25: Last.fm is not genre evidence
    "discogs": 0.75,
    "discogs_genre": 0.75,
    "discogs_style": 0.75,
    "audiodb": 0.55,
    "essentia": 0.45,
    "navidrome": 0.0,      # ⭐ NEVER EVIDENCE. Navidrome's genre is Popularr's
                           # own previous file-tag write read back — using it
                           # reinforces past output and suppresses specific
                           # children. Provenance lives on the track, not here.
    "spotify": 0.40,
    "library": 0.55,
    "context": 0.50,
    "manual": 1.25,        # an intentional correction outranks everything
}

DEFAULT_ENTITY_WEIGHTS: dict[str, float] = {
    ENTITY_TRACK: 1.00,
    ENTITY_ALBUM: 0.70,
    ENTITY_ARTIST: 0.35,
}

#: Pairs that describe different aspects of a sound, so the ancestor rule must
#: not collapse them even where the hierarchy makes one a parent.
#:
#: ⚠️ ``alternative_metal`` + ``alternative_rock`` is deliberately NOT here.
#: ``alternative_metal`` descends from BOTH ``metal`` and ``alternative_rock``,
#: and the pair is ``mutually_exclusive``, so a track keeps ONE "Alternative *"
#: genre: the more specific alternative metal replaces its alternative-rock
#: ancestor even when the rock tag scores higher. The reported "Alternative
#: Rock, Alternative Metal, Cover" is the regression this prevents.
#:
#: ⚠️ ``gothic_rock`` + ``gothic_metal`` was REMOVED deliberately. It used to be
#: kept as "different aspects of a sound", but the collection policy is that an
#: accepted metal genre suppresses its rock counterpart, and Gothic Metal /
#: Gothic Rock is exactly that case. ``keep_together`` would have exempted it
#: from the policy and preserved both.
#:
#: ⚠️ ``industrial`` + ``industrial_metal`` was REMOVED for the same reason. With
#: the vocabulary's missing ``industrial`` parent edge added to
#: ``industrial_metal``, ``Industrial`` IS its ancestor again — and an umbrella
#: kept beside every one of its children is the reported violation ("industrial
#: should be removed by industrial metal", 673 tracks in the export). It is not
#: two aspects of one sound; the metal one names it precisely.
DEFAULT_KEEP_TOGETHER: frozenset[tuple[str, str]] = frozenset({
    ("pop_punk", "emo"),
    ("metalcore", "melodic_death_metal"),
    ("folk_metal", "power_metal"),
    ("progressive_metal", "djent"),
    ("shoegaze", "dream_pop"),
    ("post_punk", "gothic_rock"),
    ("hard_rock", "blues_rock"),
    ("nu_metal", "alternative_metal"),
    ("a_cappella", "pop"),
})

#: The report's "conditionally condense" list: collapse to the broader genre
#: unless the narrower one has independent track/album evidence.
DEFAULT_CONDITIONAL_KEEP: frozenset[tuple[str, str]] = frozenset({
    ("hard_rock", "heavy_metal"),
    ("metalcore", "hardcore_punk"),
})

#: Pairs where only ONE may appear on a track. ``alternative_metal`` descends
#: from ``alternative_rock``, so the ancestor is dropped UNCONDITIONALLY: a
#: track must not carry both "Alternative Rock" and "Alternative Metal" even
#: when the rock tag has more sources (the reported regression).
#:
#: ``rock`` + ``punk`` is here because Punk Rock is now the SAME genre as Punk
#: (one canonical id, "punk rock" an alias). The rock umbrella was previously
#: absorbed by "Punk Rock" naming "Rock"; with one identity that name test no
#: longer fires, so the pair is stated explicitly rather than left to a naming
#: coincidence. Punk is the more specific identity, so the umbrella goes.
#:
#: ⚠️ ``hardcore`` and ``hardcore_punk`` are deliberately NOT a pair — they are
#: different genres in different families (Hardcore is metal, Hardcore Punk is
#: punk). Collapsing them is what put metal Hardcore tracks in the Hardcore Punk
#: playlist.
DEFAULT_MUTUALLY_EXCLUSIVE: frozenset[tuple[str, str]] = frozenset({
    ("alternative_metal", "alternative_rock"),
    ("punk", "rock"),
})


def parse_source_key(key: str) -> tuple[str, str]:
    """Split ``source@entity`` into its parts. A bare key is TRACK-level.

    Backwards compatible on purpose: every existing caller passes a bare source
    name, and treating those as track-level is both the previous behaviour and
    the most common truth (they are a track's own columns).
    """
    text = str(key or "").strip()
    if not text:
        return ("", ENTITY_TRACK)
    if ENTITY_SEPARATOR in text:
        source, _, entity = text.partition(ENTITY_SEPARATOR)
        source = source.strip()
        entity = entity.strip().lower()
        if entity not in ENTITY_ORDER:
            entity = ENTITY_TRACK
        return (source, entity)
    return (text, ENTITY_TRACK)


def _settings_from_config(settings: SelectionSettings | None) -> SelectionSettings:
    if settings is not None:
        return settings
    try:
        from helpers.config_helpers import get_genre_selection_config

        raw = get_genre_selection_config()
    except Exception:
        raw = {}

    source_weights = dict(DEFAULT_SOURCE_WEIGHTS)
    source_weights.update(
        {k: float(v) for k, v in (raw.get("source_weights") or {}).items() if v is not None}
    )
    # ⭐⭐ NAVIDROME AND LAST.FM ARE NON-CONFIGURABLE ZERO. FORCED HERE, NOT MERELY
    # DEFAULTED.
    #
    # Reported: the Playlists page showed Navidrome 0.3 / Last.fm 0.7 and the
    # resync text said the engine reads both. A saved ``source_weights`` block
    # therefore re-enabled two sources the SPEC forbids, and the update above
    # would have honoured it:
    #   * NAVidrome's genre is Popularr's OWN previous file-tag write read back,
    #     so using it reinforces past output and suppresses specific children.
    #   * Last.fm is not genre evidence at all (SPEC §25).
    # The defaults were already 0.00 — the leak was that config could override
    # them. This is an invariant, so it is applied after the merge and no config
    # value can restore it.
    for _never in ("navidrome", "lastfm"):
        source_weights[_never] = 0.0
    entity_weights = dict(DEFAULT_ENTITY_WEIGHTS)
    entity_weights.update(
        {k: float(v) for k, v in (raw.get("entity_weights") or {}).items() if v is not None}
    )

    thresholds = raw.get("thresholds") or {}
    try:
        t1 = float(thresholds.get("first", 0.60))
        t2 = float(thresholds.get("second", 0.45))
        t3 = float(thresholds.get("third", 0.35))
        # A fourth floor exists because the final count is up to four now.
        # Defaulting it to the third's value keeps a three-entry config working
        # unchanged while still requiring the fourth slot to earn itself.
        t4 = float(thresholds.get("fourth", t3))
    except (TypeError, ValueError):
        t1, t2, t3, t4 = 0.60, 0.45, 0.35, 0.35

    def _pairs(key: str, default: frozenset[tuple[str, str]]) -> frozenset[tuple[str, str]]:
        listed = raw.get(key)
        if not isinstance(listed, list):
            return default
        out: set[tuple[str, str]] = set()
        for item in listed:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                out.add((str(item[0]).strip(), str(item[1]).strip()))
            elif isinstance(item, str) and "|" in item:
                a, _, b = item.partition("|")
                out.add((a.strip(), b.strip()))
        return frozenset(out) if out else default

    def _num(key: str, default: float) -> float:
        try:
            return float(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    def _int(key: str, default: int) -> int:
        try:
            return int(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    #: The ``candidate_clamp`` block bounds a polluted candidate pool. Accepts
    #: both the nested form (``candidate_clamp: {…}``) and a flat key so an
    #: existing config keeps working.
    _clamp_block = raw.get("candidate_clamp")
    if not isinstance(_clamp_block, dict):
        _clamp_block = {}

    def _clamp_raw(key: str, default: Any) -> Any:
        if key in _clamp_block:
            return _clamp_block.get(key)
        return raw.get(f"candidate_clamp_{key}", raw.get(key, default))

    def _clamp_int(key: str, default: int) -> int:
        try:
            return int(_clamp_raw(key, default))
        except (TypeError, ValueError):
            return default

    def _ratio(key: str, default: float) -> float:
        """A 0..1 share, CLAMPED.

        An out-of-range value (1.5, -1) would silently disable the rule it tunes
        — a share above 1 can never be reached, and a negative one always can —
        so it is clamped rather than trusted.
        """
        try:
            return max(0.0, min(1.0, float(raw.get(key, default))))
        except (TypeError, ValueError):
            return default

    def _mode(key: str, default: str) -> str:
        """One of a small set of strategy names, case-insensitively."""
        text = str(raw.get(key) or default).strip().casefold()
        return text if text in ("share", "pair") else default

    def _bool(key: str, default: bool) -> bool:
        """A config flag, accepting the YAML spellings the Config page writes.

        ``bool("false")`` is True, so a string value written by the page must be
        interpreted rather than coerced — otherwise switching the policy OFF in
        the UI would silently leave it ON.

        ⚠️ A POLICY OBJECT IS ALSO ACCEPTED. ``root_fallback_only`` became
        ``{"enabled": true, "same_family_only": true}`` in the vocabulary, and a
        plain ``bool(dict)`` is True for ANY non-empty dict — including
        ``{"enabled": false}``, which would silently leave the rule ON. The
        ``enabled`` key is therefore read explicitly when the value is a mapping.
        """
        value = raw.get(key, default)
        if isinstance(value, dict):
            return _coerce_flag(value.get("enabled", default), default)
        return _coerce_flag(value, default)

    def _coerce_flag(value: Any, default: bool) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        text = str(value).strip().casefold()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        return default

    def _sub_flag(key: str, sub: str, default: bool) -> bool:
        """A flag nested inside a policy object, e.g. ``same_family_only``.

        Reads the VOCABULARY's object first (that is where the rule is declared),
        then config.yaml, so a file edit is honoured without a config copy.
        """
        block = _policy_block.get(key)
        if isinstance(block, dict) and sub in block:
            return _coerce_flag(block.get(sub, default), default)
        value = raw.get(key)
        if not isinstance(value, dict):
            return default
        return _coerce_flag(value.get(sub, default), default)

    def _vocab_policy() -> dict[str, Any]:
        """The vocabulary's ``evidence_policy.collection_policy`` block.

        ⭐ FALLBACK SOURCE FOR THE COLLECTION-POLICY FLAGS. config.yaml wins where
        it sets a key (an operator override), but the vocabulary's own statement
        must not be silently ignored — which is what happened before: the file
        declared these rules and the loader discarded the block.
        """
        try:
            policy = get_vocabulary().evidence_policy or {}
            block = policy.get("collection_policy") or {}
            return block if isinstance(block, dict) else {}
        except Exception:  # pragma: no cover - defensive
            return {}

    _policy_block = _vocab_policy()

    def _policy_or(sub: str, key: str, default: bool) -> bool:
        """``collection_policy[sub]`` if the vocabulary states it, else config."""
        if sub in _policy_block:
            value = _policy_block[sub]
            if isinstance(value, dict):
                return _coerce_flag(value.get("enabled", default), default)
            return _coerce_flag(value, default)
        return _bool(key, default)

    def _position_levels() -> dict[int, tuple[str, ...]]:
        """``{0-based position: allowed levels}`` from ``evidence_policy.positions``.

        ⚠️ THIS RULE WAS DOCUMENTED AND NEVER IMPLEMENTED. ``requires_levels_any``
        is what stops artist-only evidence filling slots 2 and 3, and without it
        the same artist tags repeat on every track of every album.
        """
        try:
            policy = get_vocabulary().evidence_policy or {}
            listed = policy.get("positions") or []
        except Exception:  # pragma: no cover - defensive
            return {}
        out: dict[int, tuple[str, ...]] = {}
        for entry in listed:
            if not isinstance(entry, dict):
                continue
            try:
                position = int(entry.get("position")) - 1
            except (TypeError, ValueError):
                continue
            levels = entry.get("requires_levels_any")
            if isinstance(levels, list) and levels and position >= 0:
                out[position] = tuple(str(v).strip().lower() for v in levels if str(v).strip())
        return out

    def _companions() -> tuple[str, ...]:
        """The genres kept beside Nu Metal, canonicalised through the vocabulary.

        Accepts ids ("hard_rock") or display names ("Hard Rock"), so a
        hand-edited config cannot quietly disable the exception by writing the
        readable spelling.
        """
        listed = raw.get("nu_metal_rock_companions")
        if not isinstance(listed, list):
            return DEFAULT_NU_METAL_COMPANIONS
        vocab = get_vocabulary()
        out: list[str] = []
        for item in listed:
            text = str(item or "").strip()
            if not text:
                continue
            key = text.casefold().replace(" ", "_")
            gid = key if key in vocab.genres else vocab.genre_lookup.get(
                normalize_token(text), ""
            )
            # An unknown spelling is kept as an id: the policy simply will not
            # match a genre that is not in the vocabulary, which is the safe
            # direction (it cannot permit an unintended genre).
            gid = gid or key
            if gid not in out:
                out.append(gid)
        return tuple(out) if out else DEFAULT_NU_METAL_COMPANIONS

    return SelectionSettings(
        max_genres=max(1, _int("max_genres", 3)),
        selection_pool=max(1, _int("selection_pool", 6)),
        raw_values_per_source=max(1, _clamp_int("raw_values_per_source", 20)),
        canonical_genres_total=max(1, _clamp_int("canonical_genres_total", 12)),
        final_core_genres=max(1, _clamp_int("final_core_genres", 3)),
        marker_limit=(
            None if _clamp_raw("markers", 2) is None
            else max(0, _clamp_int("markers", 2))
        ),
        metal_suppresses_rock=_bool("metal_suppresses_rock", True),
        nu_metal_exception=_bool("nu_metal_exception", True),
        nu_metal_rock_companions=_companions(),
        remove_generic_parents=_bool("remove_generic_parents", True),
        source_weights=source_weights,
        entity_weights=entity_weights,
        agreement_2=_num("agreement_2", 0.30),
        agreement_3=_num("agreement_3", 0.20),
        specificity_bonus=_num("specificity_bonus", 0.05),
        artist_only_penalty=_num("artist_only_penalty", 0.15),
        microgenre_single_source_penalty=_num("microgenre_single_source_penalty", 0.10),
        thresholds=(t1, t2, t3, t4),
        relative_floors=(0.0, 0.45, 0.45, 0.45),
        family_slot_limit=max(1, _int("family_slot_limit", 2)),
        family_override_sources=max(1, _int("family_override_sources", 2)),
        family_consensus_min_share=_num("family_consensus_min_share", 0.30),
        # How much metal evidence is needed before the metal-over-rock policy may
        # overrule a stronger rock body of evidence.
        metal_over_rock_min_ratio=_num("metal_over_rock_min_ratio", 0.80),
        metal_over_rock_mode=_mode("metal_over_rock_mode", "share"),
        metal_over_rock_min_share=_ratio("metal_over_rock_min_share", 0.60),
        metal_over_rock_exclude_roots=_bool("metal_over_rock_exclude_roots", True),
        root_fallback_only=_policy_or("root_fallback_only", "root_fallback_only", True),
        root_fallback_same_family_only=_sub_flag(
            "root_fallback_only", "same_family_only", True
        ),
        position_levels=_position_levels(),
        restore_parent_if_empty=_policy_or(
            "restore_parent_if_empty", "restore_parent_if_empty", True
        ),
        artist_only_same_family=_policy_or(
            "artist_only_same_family", "artist_only_same_family", True
        ),
        declared_redundancy=_bool("declared_redundancy", True),
        position3_new_family=_policy_or(
            "position3_new_family", "position3_new_family", True
        ),
        ancestor_replace_min_ratio=_num("ancestor_replace_min_ratio", 0.80),
        prefer_specific_descendant=_bool("prefer_specific_descendant", True),
        minimum_child_score_ratio=_num("minimum_child_score_ratio", 0.70),
        prefer_specific_evidence=_bool("prefer_specific_evidence", True),
        existing_tie_break_epsilon=_num("existing_tie_break_epsilon", 0.03),
        parent_support_enabled=_bool("parent_support_enabled", True),
        parent_support_compatibility=_num("parent_support_compatibility", 0.35),
        umbrella_absorb_min_ratio=_num("umbrella_absorb_min_ratio", 0.60),
        essentia_fallback=_bool("essentia_fallback", True),
        fallback_source=str(raw.get("fallback_source") or "essentia").strip(),
        # ⭐ 2 by default. A lone provider tag cannot take a slot on its own —
        # see ``min_independent_sources``. Set 1 to restore the old behaviour.
        min_independent_sources=max(1, _int("min_independent_sources", 2)),
        keep_together=_pairs("keep_together", DEFAULT_KEEP_TOGETHER),
        conditional_keep=_pairs("conditional_keep", DEFAULT_CONDITIONAL_KEEP),
        mutually_exclusive=_pairs(
            "mutually_exclusive", DEFAULT_MUTUALLY_EXCLUSIVE
        ),
    )


# ---------------------------------------------------------------------------
# Candidate collection
# ---------------------------------------------------------------------------

def _hardcore_is_punk_in_context(
    raw_values: Iterable[Any],
    vocab: Vocabulary,
    existing_genres: Any = None,
) -> bool:
    """A bare "Hardcore" value in explicit PUNK context means HARDCORE PUNK.

    The bare vocabulary token ``Hardcore`` is the metallic-hardcore genre in
    the METAL family. Some providers use it for punk bands, but Discogs files
    metal styles under Rock too, so a generic "Rock" value is not punk
    evidence. Only an explicit punk-family value (Punk, Hardcore Punk, …) with
    no competing metal-family value selects the punk reading.

    Existing Final Genres are used only to disambiguate an otherwise ambiguous
    bare token: a row already classified as Hardcore Punk (and not Hardcore)
    keeps that reading when a provider says only "Hardcore".
    """
    tokens = [
        str(value or "").strip()
        for value in raw_values
        if str(value or "").strip()
    ]
    if not any(token.casefold() == "hardcore" for token in tokens):
        return False

    has_punk_context = False
    has_other_metal = False
    for token in tokens:
        try:
            classification = vocab.classify(token)
        except Exception:
            continue
        canonical = str(classification.canonical or "").casefold()
        family = str(classification.family or "").casefold()
        if canonical and canonical != "hardcore" and family == "metal":
            has_other_metal = True
        # Generic "Rock" is NOT proof of the punk sense. Discogs files both
        # punk and metallic hardcore under Rock, so treating bare Rock as
        # context rewrote metal Hardcore tracks into Hardcore Punk. Require an
        # explicit punk-family value ("Punk", "Hardcore Punk", etc.).
        if canonical and canonical != "hardcore" and (
            family == "punk" or canonical in {"punk", "hardcore_punk"}
        ):
            has_punk_context = True

    if not has_punk_context and existing_genres:
        existing_tokens = (
            re.split(r"[,;]", existing_genres)
            if isinstance(existing_genres, str)
            else [str(value) for value in existing_genres]
        )
        existing_ids: set[str] = set()
        for token in existing_tokens:
            try:
                classification = vocab.classify(str(token or "").strip())
            except Exception:
                continue
            canonical = str(classification.canonical or "").casefold()
            if canonical:
                existing_ids.add(canonical)
        if "hardcore_punk" in existing_ids and "hardcore" not in existing_ids:
            has_punk_context = True
    return has_punk_context and not has_other_metal


def _tokens_name_punk(values: Iterable[Any], vocab: Vocabulary) -> bool:
    """True when the list names an explicit punk-family genre (not bare "Hardcore")."""
    for value in values:
        try:
            classification = vocab.classify(str(value or "").strip())
        except Exception:
            continue
        canonical = str(classification.canonical or "").casefold()
        if not canonical or canonical == "hardcore":
            continue
        if str(classification.family or "").casefold() == "punk" or canonical in {
            "punk",
            "hardcore_punk",
        }:
            return True
    return False


def _tokens_name_metal(values: Iterable[Any], vocab: Vocabulary) -> bool:
    """True when the list names a metal-family genre other than bare "Hardcore"."""
    for value in values:
        try:
            classification = vocab.classify(str(value or "").strip())
        except Exception:
            continue
        canonical = str(classification.canonical or "").casefold()
        if (
            canonical
            and canonical != "hardcore"
            and str(classification.family or "").casefold() == "metal"
        ):
            return True
    return False


def _remap_hardcore_in_context(
    values: list[str],
    vocab: Vocabulary,
    existing_genres: Any = None,
    *,
    punk_context: bool | None = None,
) -> list[str]:
    """Replace an ambiguous bare "Hardcore" token with "Hardcore Punk" when the
    provider's own list says punk (see :func:`_hardcore_is_punk_in_context`).

    ``punk_context`` lets the caller decide the context on the WHOLE row: a
    provider naming only "Hardcore" (Discogs' style, ListenBrainz's tag) cannot
    see the punk evidence another provider gave in the same row, so per-list
    context left Discogs "Rock; Hardcore" beside MusicBrainz "Hardcore Punk"
    as the metal-family genre.
    """
    is_punk = (
        _hardcore_is_punk_in_context(values, vocab, existing_genres)
        if punk_context is None
        else bool(punk_context)
    )
    if not is_punk:
        return values
    # ⭐ A LIST THAT NAMES BOTH FORMS IS DISTINGUISHING THEM.
    #
    # "Hardcore Punk and Hardcore are different genres. Hardcore Punk is Punk,
    # Hardcore is Metal." A provider that lists both in one list has made that
    # distinction itself, so its bare token stays the metallic genre — the
    # context rule exists for the provider that names only the bare word.
    has_bare = any(
        str(value or "").strip().casefold() == "hardcore" for value in values
    )
    has_explicit_punk = any(
        str(value or "").strip().casefold() in {"hardcore punk", "hc punk"}
        for value in values
    )
    if has_bare and has_explicit_punk:
        return values
    return [
        "Hardcore Punk" if str(value or "").strip().casefold() == "hardcore" else value
        for value in values
    ]


def collect_candidates(
    source_map: dict[str, Any],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
    album_title: str = "",
    track_title: str = "",
    release_types: Iterable[str] = (),
    existing_genres: Any = None,
) -> tuple[list[Candidate], dict[str, list[str]]]:
    """Classify every value and score the GENRE candidates.

    Returns ``(candidates, moved)``, where ``moved`` names the values that were
    recognised but are not genres — the moods, geography, attributes and junk
    that used to compete for a genre slot. Returned so a caller can report what
    was set aside rather than silently dropping it.

    ⚠️ One contribution per ``(source, entity, genre)``. A source that lists
    ``rock``, ``alternative rock`` and ``alt rock`` has made ONE statement about
    ``alternative_rock``, not three — without the cap a single provider's
    vocabulary quirks would outweigh genuine cross-source agreement.

    ⭐ ``album_title`` / ``track_title`` / ``release_types`` are what a genre's
    ``scope`` is judged against. They used to be unavailable here — the album
    title never reached the selector at all — so ``confirm_album_title_patterns``
    and ``confirm_release_types`` could not fire.
    """
    vocab = vocab or get_vocabulary()
    settings = settings or _settings_from_config(None)

    from services.enrichment.genre_aggregation_service import (
        is_admin_genre,
        is_junk_genre,
    )
    from services.enrichment.genre_scope import reject_reason
    from services.enrichment.genre_vocabulary import (
        tokenize_values,
        values_are_alphabetical,
    )
    from services.enrichment.genre_finalise import record_unmapped_values

    candidates: dict[str, Candidate] = {}
    moved: dict[str, list[str]] = {}
    seen_pairs: set[tuple[str, str, str]] = set()

    policy = (getattr(vocab, "evidence_policy", {}) or {})
    _position_4 = policy.get("position_4")
    source_value_levels = {
        str(k).strip().casefold(): str(v).strip().casefold()
        for k, v in (policy.get("source_value_level") or {}).items()
        if not str(k).startswith("_")
    }
    release_type_weights = {
        str(k).strip().casefold(): float(v)
        for k, v in (policy.get("release_type_weights") or {}).items()
        if not str(k).startswith("_")
    }
    if not release_type_weights:
        release_type_weights = {
            "compilation": 0.3,
            "live": 1.0,
            "soundtrack": 0.7,
        }
    release_type_multiplier = 1.0
    for rtype in release_types or ():
        weight = release_type_weights.get(str(rtype).strip().casefold())
        if weight is not None:
            release_type_multiplier = min(release_type_multiplier, max(0.0, weight))
    if re.match(
        r"^\s*spotify\b|release\s+radar|discover\s+weekly",
        str(album_title or ""),
        re.IGNORECASE,
    ):
        release_type_multiplier = min(release_type_multiplier, 0.3)

    def _discogs_style_values(raw_items: list[Any]) -> list[str]:
        out: list[str] = []
        contexts = getattr(vocab, "discogs_style_contexts", {}) or {}
        expanded: list[Any] = []
        for item in raw_items:
            if isinstance(item, str):
                text = item.strip()
                if text.startswith("[") or text.startswith("{"):
                    try:
                        parsed_item = json.loads(text)
                        if isinstance(parsed_item, list):
                            expanded.extend(parsed_item)
                        else:
                            expanded.append(parsed_item)
                        continue
                    except Exception:
                        pass
            expanded.append(item)
        # Determine whether this Discogs style list also names a metal style
        # (e.g. Hatebreed: Hardcore style beside Metalcore/Heavy Metal); in that
        # context, Rock-parented Hardcore resolves to metallic Hardcore, not
        # Hardcore Punk.
        _flat_style_names: list[str] = []
        for _item in expanded:
            if isinstance(_item, dict):
                _n = _item.get("name") or _item.get("names") or _item.get("style") or []
                _flat_style_names.extend([_n] if isinstance(_n, str) else list(_n or []))
            else:
                _flat_style_names.append(str(_item))
        _has_metal_style = False
        for _style_name in _flat_style_names:
            if normalize_token(_style_name) in contexts:
                continue
            _classification = vocab.classify(_style_name)
            if _classification.kind == KIND_GENRE and _classification.family == "metal":
                _has_metal_style = True
                break

        for item in expanded:
            if isinstance(item, dict):
                names_raw = item.get("name") or item.get("names") or item.get("style") or []
                names = [names_raw] if isinstance(names_raw, str) else list(names_raw or [])
                parent_raw = item.get("genres") or item.get("parent_genres") or []
                parents = [parent_raw] if isinstance(parent_raw, str) else list(parent_raw or [])
            else:
                names = [str(item)]
                parents = []
            for name in names:
                text = str(name or "").strip()
                if not text:
                    continue
                ctx = contexts.get(normalize_token(text))
                if ctx:
                    target = ""
                    for parent in parents:
                        target = ctx.get(normalize_token(parent), "")
                        if target:
                            break
                    target = target or ctx.get("default", "")
                    if (
                        _has_metal_style
                        and normalize_token(text) == "hardcore"
                        and target == "hardcore_punk"
                        and any(normalize_token(p) == "rock" for p in parents)
                        and "hardcore" in vocab.genres
                    ):
                        target = "hardcore"
                    if target:
                        entry = vocab.genres.get(target)
                        out.append(entry.display if entry else target)
                        continue
                out.append(text)
        return out

    # ⭐ THE BARE "HARDCORE" TOKEN IS DECIDED ON THE WHOLE ROW, NOT ONE SOURCE.
    #
    # ``_remap_hardcore_in_context`` used to look only at the current source's
    # list, so a provider that names a bare "Hardcore" (Discogs' style,
    # ListenBrainz's tag) could not see the punk evidence another provider
    # supplied for the same track: Discogs "Rock; Hardcore" beside MusicBrainz
    # "Hardcore Punk" stayed the METAL-family genre (Comeback Kid, Afi, Toxpack).
    # The context is now decided once over all sources. A metal-family value
    # anywhere still vetoes it (Hatebreed: Metalcore + Hardcore is metallic
    # hardcore).
    _row_tokens: list[str] = []
    for _key, _raw in (source_map or {}).items():
        _source, _entity = parse_source_key(_key)
        if not _source or _source == "spotify":
            continue
        _items = [_raw] if isinstance(_raw, str) else list(_raw or [])
        if _source == "discogs_style":
            _items = _discogs_style_values(_items)
        for _item in _items:
            if isinstance(_item, dict):
                _name = _item.get("name") or _item.get("names") or _item.get("style")
                if isinstance(_name, str) and _name.strip():
                    _row_tokens.append(_name.strip())
                elif isinstance(_name, (list, tuple)):
                    _row_tokens.extend(
                        str(n).strip() for n in _name if str(n or "").strip()
                    )
            elif str(_item or "").strip():
                _row_tokens.append(str(_item).strip())
    row_hardcore_is_punk = bool(
        _row_tokens
        and _tokens_name_punk(_row_tokens, vocab)
        and not _tokens_name_metal(_row_tokens, vocab)
    )

    for key, raw_values in (source_map or {}).items():
        source, entity = parse_source_key(key)
        if not source:
            continue
        # SPEC §25: configured-but-not-collected sources are inactive. Their
        # presence must not add evidence, source groups or confidence.
        if source == "spotify":
            continue

        raw_list = (
            [raw_values] if isinstance(raw_values, str)
            else list(raw_values or [])
        )
        if source == "discogs_style":
            raw_list = _discogs_style_values(raw_list)
        kept_raw: list[Any] = []
        for raw_item in raw_list:
            if vocab.is_noise_value(raw_item):
                moved.setdefault("noise", []).append(str(raw_item))
            else:
                kept_raw.append(raw_item)

        parsed = tokenize_values(kept_raw, vocab)
        if source in {"discogs", "musicbrainz", "musicbrainz_tags", "listenbrainz"}:
            local_punk = _hardcore_is_punk_in_context(parsed, vocab, existing_genres)
            if not local_punk and not _tokens_name_metal(parsed, vocab):
                # ⭐ CROSS-SOURCE CONTEXT: this list names only the bare
                # "Hardcore" (Discogs "Rock; Hardcore") but another provider in
                # the same row says punk — and nothing in the row says metal.
                local_punk = row_hardcore_is_punk
            parsed = _remap_hardcore_in_context(
                parsed,
                vocab,
                existing_genres=existing_genres,
                punk_context=local_punk,
            )
        alphabetically_sorted = values_are_alphabetical(parsed)
        entity_weight = settings.entity_weights.get(entity, DEFAULT_ENTITY_WEIGHTS[ENTITY_TRACK])
        source_weight = settings.source_weights.get(source, 0.10)
        if entity == ENTITY_ALBUM:
            entity_weight *= release_type_multiplier

        for rank, value in enumerate(parsed):
            if not value:
                continue

            # Per-token check as well: a delimited list ("Rock; vocal") splits
            # into tokens that were never seen as whole values.
            if vocab.is_noise_value(value):
                moved.setdefault("noise", []).append(value)
                continue

            classification = vocab.classify(value)

            if classification.kind != KIND_GENRE:
                # Junk is noise; everything else is real metadata that simply
                # does not belong in a genre slot. Both are recorded so the
                # caller can say what happened to them.
                if classification.kind == "unknown" and (is_junk_genre(value) or is_admin_genre(value)):
                    moved.setdefault("junk", []).append(value)
                elif classification.kind == "unknown":
                    moved.setdefault("unknown", []).append(value)
                    record_unmapped_values([value])
                else:
                    moved.setdefault(classification.kind, []).append(value)
                continue

            # ⭐ ``scope.levels``: evidence at a disallowed level must not even
            # reach the ranking. Checked here, before the candidate exists, so a
            # genre that requires album evidence cannot be created by a stray
            # track tag and then merely rank low.
            entry = vocab.genres.get(classification.canonical)
            if entry is not None and entry.scope.levels:
                from services.enrichment.genre_scope import evidence_levels_allowed

                if entity not in evidence_levels_allowed(entry.scope):
                    moved.setdefault("level_not_allowed", []).append(value)
                    continue

            # Discogs top-level genres can only support a family root; they
            # never create a specific subgenre slot.
            source_level = source_value_levels.get(source, "slot")
            if source_level == "root_only" and int(entry.specificity if entry else 0) > 0:
                moved.setdefault("root_only_source", []).append(value)
                continue

            # A track's own "rock" and its album's "rock" are two contributions
            # (different evidence); the same source at the same level twice is not.
            dedupe = (source, entity, classification.canonical)
            if dedupe in seen_pairs:
                continue
            seen_pairs.add(dedupe)

            weight = source_weight * entity_weight * (
                1.0 if alphabetically_sorted else _rank_decay(rank)
            )
            candidate = candidates.get(classification.canonical)
            if candidate is None:
                candidate = Candidate(
                    genre_id=classification.canonical,
                    display=classification.display,
                    family=classification.family,
                    specificity=classification.specificity,
                )
                candidates[classification.canonical] = candidate

            candidate.score += weight
            candidate.sources.add(source)
            candidate.entities.add(entity)
            candidate.contributions.append(
                Contribution(source=source, entity=entity, weight=weight, raw=str(value))
            )
            if source == "manual":
                candidate.manual = True

    for candidate in candidates.values():
        candidate.root_only = bool(
            candidate.contributions
            and all(
                source_value_levels.get(str(c.source or "").casefold()) == "root_only"
                for c in candidate.contributions
            )
        )

    # ⭐ ``require_confirmation`` / ``artist_requires_min_sources`` are judged on
    # the COMPLETE evidence for a genre, not one contribution at a time, so they
    # run once the candidate is whole. ``source_groups`` counts INDEPENDENT
    # voices (ListenBrainz derives from MusicBrainz, so those are one group).
    if candidates:
        from services.enrichment.genre_scope import reject_reason
        from services.enrichment.genre_vocabulary import source_group_count

        for genre_id in list(candidates):
            entry = vocab.genres.get(genre_id)
            if entry is None or entry.scope.is_default:
                continue
            candidate = candidates[genre_id]
            reason = reject_reason(
                entry.scope,
                entities=candidate.entities,
                source_groups=source_group_count(candidate.sources),
                album_title=album_title,
                track_title=track_title,
                release_types=release_types,
            )
            if reason:
                moved.setdefault(reason, []).append(candidate.display)
                del candidates[genre_id]

    return list(candidates.values()), moved


def score_candidates(
    candidates: Iterable[Candidate],
    *,
    settings: SelectionSettings | None = None,
) -> None:
    """Apply the bonuses and penalties, then compute confidence. In place."""
    settings = settings or _settings_from_config(None)
    reference = settings.source_weights.get("musicbrainz", 1.0) * settings.entity_weights.get(
        ENTITY_TRACK, 1.0
    )
    reference = reference or 1.0

    for candidate in candidates:
        independent = len(candidate.sources)

        if independent >= 3:
            candidate.score += settings.agreement_2 + settings.agreement_3
        elif independent >= 2:
            candidate.score += settings.agreement_2

        candidate.score += candidate.specificity * settings.specificity_bonus

        # Artist-only evidence is SUPPORT, not a verdict. §6: artist values
        # "should not routinely override track and album data".
        if candidate.entities == {ENTITY_ARTIST}:
            candidate.score -= settings.artist_only_penalty

        # §11: a very narrow microgenre needs two independent sources.
        if candidate.specificity >= 3 and independent < 2:
            candidate.score -= settings.microgenre_single_source_penalty

        candidate.score = max(0.0, candidate.score)
        candidate.confidence = min(1.0, candidate.score / reference)


def apply_parent_support(
    candidates: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
) -> None:
    """Credit a specific child with part of its generic parent's evidence.

    ASYMMETRIC BY DESIGN. If Discogs says ``Metalcore`` and MusicBrainz says
    ``Melodic Metalcore``, the parent (0.75) supports the child at
    ``0.75 × compatibility`` (0.35), while the child's evidence does NOT flow
    back to the parent. That keeps a broad tag from defeating the specific genre
    it subsumes.

    Only candidates that ALREADY have direct evidence are helped — this never
    invents a genre no provider named — and a contribution from a source the
    child already cites directly is not double-counted. In place.
    """
    settings = settings or _settings_from_config(None)
    if not settings.parent_support_enabled:
        return
    compatibility = max(0.0, float(settings.parent_support_compatibility))
    if compatibility <= 0:
        return
    vocab = vocab or get_vocabulary()

    # Snapshot DIRECT contributions: a child must not inherit support that was
    # itself inherited (no chaining up the hierarchy).
    direct = {c.genre_id: list(c.contributions) for c in candidates}
    reference = (
        settings.source_weights.get("musicbrainz", 1.0)
        * settings.entity_weights.get(ENTITY_TRACK, 1.0)
    ) or 1.0

    for child in candidates:
        if child.specificity <= 0:
            continue
        cited = {(c.source, c.entity) for c in child.contributions}
        added = False
        for parent in candidates:
            if parent is child or parent.specificity >= child.specificity:
                continue
            if not _is_ancestor(parent.genre_id, child.genre_id, vocab):
                continue
            for contribution in direct.get(parent.genre_id, ()):
                pair = (contribution.source, contribution.entity)
                if pair in cited:
                    continue  # the provider already named the child directly
                bonus = float(contribution.weight) * compatibility
                if bonus <= 0:
                    continue
                child.score += bonus
                child.parent_support_score = float(
                    getattr(child, "parent_support_score", 0.0) or 0.0
                ) + bonus
                # ⚠️ The inherited contribution must NOT look like an
                # independent provider assertion: a source of "listenbrainz"
                # here would let ``_named_by_metabrainz_at_track`` treat the
                # child as a MetaBrainz pair and bypass the corroboration gate.
                child.contributions.append(
                    Contribution(
                        source=f"parent:{parent.genre_id}",
                        entity=contribution.entity,
                        weight=bonus,
                        raw=f"parent:{parent.display} via {contribution.source}",
                    )
                )
                cited.add(pair)
                added = True
        if added:
            child.confidence = min(1.0, child.score / reference)


def dominant_evidence_family(
    source_map: dict[str, Any],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
    album_title: str = "",
    track_title: str = "",
    release_types: Iterable[str] = (),
) -> str:
    """The family a track's own evidence favours, scored like the selector.

    ⭐ THE ALBUM-MAJORITY UNIT OF ACCOUNT. The album-first safeguard asks which
    family a MAJORITY OF TRACKS favours, but the first implementation counted
    raw provider tokens equally: an album whose generic tags said "Rock" more
    often than "Heavy Metal" read as a ROCK album (Black Label Society → Heavy
    Metal/Southern Metal dropped), and Folk Punk was dropped from an album whose
    tracks all had "Rock" in long tag lists. This computes the same weighted
    candidates the selector sees, prefers a directly evidenced SPECIFIC genre
    over a bare family root, and returns that candidate's family.
    """
    settings = settings or _settings_from_config(None)
    vocab = vocab or get_vocabulary()
    candidates, _moved = collect_candidates(
        source_map,
        vocab=vocab,
        settings=settings,
        album_title=album_title,
        track_title=track_title,
        release_types=release_types,
    )
    if not candidates:
        return ""
    score_candidates(candidates, settings=settings)
    apply_parent_support(candidates, vocab=vocab, settings=settings)

    marker_ids = _marker_genre_ids(vocab)
    usable = [
        candidate
        for candidate in candidates
        if candidate.genre_id not in marker_ids and float(candidate.score or 0.0) > 0.0
    ]
    specific = [candidate for candidate in usable if candidate.specificity > 0 or candidate.manual]
    pool = specific or usable
    if not pool:
        return ""
    best = max(
        pool,
        key=lambda candidate: (
            float(candidate.score or 0.0),
            int(candidate.specificity),
            candidate.genre_id,
        ),
    )
    return best.family or best.genre_id


def compose_component_genres(
    candidates: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
    min_specificity: int = 3,
    max_passes: int = 3,
) -> list[Candidate]:
    """Synthesize a hybrid from component evidence.

    Entries with ``compose_from`` declare explicit recipes: if every member of a
    recipe is selected (as itself or an ancestor of a selected genre), the hybrid
    replaces the members and inherits the SUM of their evidence. Entries without
    ``compose_from`` keep the legacy all-parents composition rule.
    """
    settings = settings or _settings_from_config(None)
    vocab = vocab or get_vocabulary()
    if not candidates:
        return candidates

    reference = (
        settings.source_weights.get("musicbrainz", 1.0)
        * settings.entity_weights.get(ENTITY_TRACK, 1.0)
    ) or 1.0
    ordered = sorted(vocab.genres.values(), key=lambda entry: entry.specificity)
    work = list(candidates)
    # Pooled album/artist evidence is a fallback blend, not a single track's
    # component pair; do not fuse unrelated performers' album tags into a hybrid.
    if work and all(
        c.entities and ENTITY_TRACK not in c.entities for c in work
    ):
        return candidates

    def _resolve_component(value: str) -> str:
        if value in vocab.genres:
            return value
        classification = vocab.classify(value)
        return classification.canonical if classification.kind == KIND_GENRE else ""

    def _member_matches(
        member_id: str, candidate: Candidate, target_family: str = ""
    ) -> bool:
        if candidate.genre_id == member_id:
            return True
        entry = vocab.genres.get(candidate.genre_id)
        if entry is None or member_id not in entry.ancestors(vocab.genres):
            return False
        if target_family and (entry.family or "").casefold() != target_family.casefold():
            return False
        return True

    for _ in range(max(1, int(max_passes))):
        current = {candidate.genre_id: candidate for candidate in work}
        added = 0
        for entry in ordered:
            if entry.id in current:
                continue
            composed_from: list[Candidate] = []
            recipes = entry.compose_from or ()
            if recipes:
                for recipe in recipes:
                    resolved = [_resolve_component(member) for member in recipe]
                    if not all(resolved):
                        continue
                    members: list[Candidate] = []
                    for member_id in resolved:
                        matched = [
                            c for c in work
                            if not c.manual
                            and _member_matches(member_id, c, entry.family or "")
                        ]
                        if not matched:
                            members = []
                            break
                        # one strongest matching candidate per component
                        members.append(max(matched, key=lambda c: float(c.score or 0.0)))
                    if len(members) == len(resolved) and len(
                        {m.genre_id for m in members}
                    ) == len(resolved):
                        composed_from = members
                        break
            elif entry.compose and entry.specificity >= int(min_specificity):
                parents = [parent for parent in entry.parents if parent]
                if len(parents) >= 2:
                    parent_candidates = [current.get(parent) for parent in parents]
                    if parent_candidates and not any(
                        parent is None or float(parent.score or 0.0) <= 0.0
                        for parent in parent_candidates
                    ):
                        composed_from = [p for p in parent_candidates if p is not None]
            if not composed_from:
                continue
            if any(float(parent.score or 0.0) <= 0.0 for parent in composed_from):
                continue
            if recipes:
                score = sum(float(parent.score or 0.0) for parent in composed_from)
                confidence = min(
                    [float(parent.confidence or 0.0) for parent in composed_from]
                    or [min(1.0, score / reference)]
                )
            else:
                score = min(float(parent.score or 0.0) for parent in composed_from)
                confidence = min(float(parent.confidence or 0.0) for parent in composed_from)
            if score <= 0:
                continue
            _target_family = (
                entry.family or entry.family_of(vocab.genres) or ""
            ).casefold()
            _member_families = {
                (parent.family or "").casefold()
                for parent in composed_from
                if parent.family
            }
            candidate = Candidate(
                genre_id=entry.id,
                display=entry.display,
                family=entry.family or entry.family_of(vocab.genres),
                specificity=entry.specificity,
                score=score,
                confidence=confidence or min(1.0, score / reference),
                sources=set().union(*(parent.sources for parent in composed_from)),
                entities=set().union(*(parent.entities for parent in composed_from)),
                composed=True,
                cross_family_composed=bool(
                    _member_families
                    and any(f != _target_family for f in _member_families)
                ),
            )
            if recipes:
                # The hybrid REPLACES its components in the pool.
                replace_ids = {p.genre_id for p in composed_from}
                work = [c for c in work if c.genre_id not in replace_ids]
            work.append(candidate)
            current[entry.id] = candidate
            added += 1
        if not added:
            break

    candidates[:] = work
    return candidates


# ---------------------------------------------------------------------------
# Removal reasons
# ---------------------------------------------------------------------------
# Every dropped candidate carries ONE reason code, so "why is my genre missing?"
# is answerable without re-running the engine. The code is the stable contract;
# the trigger names the genre that caused the removal.

REASON_OUTSIDE_FINAL_LIMIT = "OUTSIDE_FINAL_LIMIT"
REASON_LOW_CONFIDENCE = "LOW_CONFIDENCE"
#: A candidate that cleared every gate but lost its slot to the RELATIVE floor
#: (0.45 of the leader by default). Distinguished from LOW_CONFIDENCE so the
#: audit can answer "is the ratio suppressing subgenres?" directly.
REASON_RELATIVE_FLOOR = "BELOW_RELATIVE_FLOOR"
REASON_FAMILY_OUTLIER = "INCOMPATIBLE_OUTLIER"
REASON_REDUNDANT_GENERIC_PARENT = "REDUNDANT_GENERIC_PARENT"
REASON_REDUNDANT_ANCESTOR = "REDUNDANT_ANCESTOR"
REASON_ROCK_SUPPRESSED_BY_METAL = "ROCK_SUPPRESSED_BY_METAL"
#: The mirror: rock carried more evidence, so the metal side is removed.
#: Needed because the policy is MUTUAL — see ``apply_metal_over_rock_policy``.
REASON_METAL_SUPPRESSED_BY_ROCK = "METAL_SUPPRESSED_BY_ROCK"
REASON_ROCK_NOT_ALLOWED_BY_NU_METAL = "ROCK_NOT_ALLOWED_BY_NU_METAL_EXCEPTION"
REASON_EXCLUSIVE_CONFLICT = "EXCLUSIVE_CONFLICT"
REASON_MANUAL_OVERRIDE_LIMIT = "MANUAL_GENRE_KEPT"
#: Only ONE provider claimed this genre. A lone MusicBrainz release tag (or a
#: lone Discogs broad category) is exactly the weak evidence the corroboration
#: gate exists to reject — see ``SelectionSettings.min_independent_sources``.
REASON_SINGLE_SOURCE = "SINGLE_SOURCE"
#: A bare family genre ("Rock", "Punk", "Electronic", "Pop") that was held back
#: because a more specific genre could take the slot instead.
REASON_ROOT_FALLBACK_ONLY = "ROOT_FALLBACK_ONLY"
#: Artist-only evidence tried to introduce a family the recording itself has no
#: track/album evidence for.
REASON_ARTIST_ONLY_FOREIGN_FAMILY = "ARTIST_ONLY_FOREIGN_FAMILY"
#: The vocabulary's own ``redundant_with`` list replaced this genre with a
#: narrower one that was also selected.
REASON_DECLARED_REDUNDANT = "DECLARED_REDUNDANT"


FAMILY_METAL = "metal"
FAMILY_ROCK = "rock"

#: The one metal genre that does NOT suppress rock: it is a metal/rock
#: crossover by definition, so removing its rock companion would strip the
#: identity the tag is describing.
NU_METAL_ID = "nu_metal"

#: Rock genres that survive alongside Nu Metal. Kept short on purpose — see
#: ``SelectionSettings.nu_metal_rock_companions``.
DEFAULT_NU_METAL_COMPANIONS: tuple[str, ...] = ("hard_rock", "post_grunge")

#: Metal genres that are really metal/rock HYBRIDS. They never count as a
#: "conflicting rock counterpart", because the crossover IS their identity:
#:
#: * Nu Metal — a metal/rock hybrid; stripping its rock side deletes the
#:   crossover the tag exists to name.
#: * Alternative Metal — descends from BOTH ``metal`` and ``alternative_rock``.
#:
#: Used by ``apply_metal_over_rock_policy``: when one of these is the ONLY metal
#: genre present there is no rock/metal conflict to arbitrate, so neither side is
#: removed.
_CROSSOVER_METAL_IDS: frozenset[str] = frozenset({NU_METAL_ID, "alternative_metal"})


def _removal(candidate: Candidate, reason: str, trigger: str = "") -> dict[str, Any]:
    """One removal record — what was dropped, why, and by what."""
    return {
        "genre": candidate.display,
        "id": candidate.genre_id,
        "reason": reason,
        "trigger": trigger,
    }


def _family_members(
    candidates: Iterable[Candidate], family: str
) -> list[Candidate]:
    return [c for c in candidates if (c.family or "") == family]


def apply_metal_over_rock_policy(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    album_family_majority: Mapping[str, float] | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """The collection policy: metal outranks rock. Returns ``(kept, removed)``.

    This is deliberately NOT a majority-family rule. Once an accepted metal
    genre is present, the rock side of the same track is redundant — that is the
    requested outcome:

        Folk Metal + Folk Rock      -> Folk Metal
        Gothic Metal + Gothic Rock  -> Gothic Metal
        Progressive Metal + Prog Rock -> Progressive Metal

    ⭐ TWO BOUNDARIES THAT MUST NOT MOVE.

    1. **Nu Metal alone is exempt.** Nu Metal is a metal/rock hybrid; stripping
       ``Hard Rock`` from a Nu Metal track deletes the crossover the tag exists
       to name. When Nu Metal is the ONLY accepted metal genre, the approved
       companions in ``settings.nu_metal_rock_companions`` survive.
    2. **Only ROCK-family genres are removed.** The policy says nothing about
       punk, post-hardcore, electronic, hip-hop, pop or R&B — a metalcore track
       keeps its ``Post-Hardcore`` tag, and a nu-metal/electronic track keeps
       ``Hardstyle``. Suppressing those would turn a metal-preference into a
       metal-only filter.

    A MANUAL genre is never removed: an explicit user correction outranks the
    collection policy, which is the whole point of it being manual.
    """
    settings = settings or _settings_from_config(None)

    #: ⭐ ALBUM-LEVEL GATE (rule 2). ``album_family_majority`` is the share of
    #: the album's TRACKS whose own evidence favours each family. When it is
    #: supplied, a family may only strip its rival if a MAJORITY of the tracks
    #: favour it; ``None`` (the per-track call, and every existing caller) leaves
    #: today's behaviour untouched.
    def _majority_allows(family: str) -> bool | None:
        if album_family_majority is None:
            return None
        try:
            return float(album_family_majority.get(family, 0.0)) > 0.5
        except (TypeError, ValueError):
            return False

    def _winner_credible(side: list[Candidate]) -> bool:
        """A family may suppress its rival only if its best genre clears the floor."""
        if not side:
            return False
        best = max(side, key=lambda c: (c.confidence, c.score))
        if best.manual:
            return True
        try:
            floor = _floor_for(settings, 0)
        except Exception:
            floor = 0.0
        return float(best.confidence or 0.0) >= floor

    if not settings.metal_suppresses_rock:
        return candidates, []

    metal = [c for c in _family_members(candidates, FAMILY_METAL)]
    rock = [c for c in _family_members(candidates, FAMILY_ROCK)]
    if not metal or not rock:
        return candidates, []

    # ⭐ THE SHARE RULE — the family holding MOST of the evidence wins.
    #
    # "Any accepted metal genre drops rock" wrongly stripped rock from 3.4% of
    # tracks, including Kiss, Red Hot Chili Peppers, Godsmack, Staind and
    # Bloodhound Gang. Requiring a 0.6 SHARE of the rock+metal evidence took that
    # to 0.8% — and 0.55 / 0.60 / 0.67 measured almost identically, so the value
    # is not a knife edge.
    #
    # ⚠️ IT IS SYMMETRIC, AND IT HAS TO BE. The first cut only ever removed ROCK
    # when metal won; when metal lost, both sides stayed. That resurrected the
    # opposite defect — a lone low-weight metal tag (an Essentia guess at 0.45
    # against a full-weight MusicBrainz rock tag) sat beside the rock genre it
    # should have lost to, and "rock wins on stronger evidence" stopped removing
    # anything. Arbitration means ONE side goes, so the losing family is removed
    # too. Between the two thresholds neither side has a majority and both stay —
    # which is exactly the reported "a few borderline tracks whose primary becomes
    # the rock genre".
    #
    # ⚠️ ROOTS ARE EXCLUDED FROM THE SHARE, and that is what makes it work: a
    # bare ``Rock`` tag scores highest precisely because it is generic, so
    # including it would let the umbrella outvote the subgenres on the question
    # the umbrella should not be answering.
    _same_sound_rock: set[str] = set()
    if settings.metal_over_rock_mode == "share":
        _probe_vocab = get_vocabulary()

        def _qualifier_of(genre_id: str) -> str:
            entry = _probe_vocab.genres.get(genre_id)
            if entry is None:
                return genre_id
            words = entry.display.casefold().replace("-", " ").split()
            if len(words) > 1 and words[-1] in (FAMILY_METAL, FAMILY_ROCK):
                words = words[:-1]
            return " ".join(words)

        # A rock/metal pair with the SAME qualifier is one sound named twice, so
        # the narrower name (metal) is the answer whatever the support says. That
        # is REDUNDANCY, not arbitration, and it is decided before the share so
        # the share is measured on genuine rivals only.
        for _rock_candidate in rock:
            for _metal_candidate in metal:
                _is_same = _is_ancestor(
                    _rock_candidate.genre_id, _metal_candidate.genre_id, _probe_vocab
                ) or (
                    _qualifier_of(_rock_candidate.genre_id)
                    and _qualifier_of(_rock_candidate.genre_id)
                    == _qualifier_of(_metal_candidate.genre_id)
                )
                if _is_same:
                    _same_sound_rock.add(_rock_candidate.genre_id)
                    break

        _metal_pool = [
            c for c in metal
            if not (settings.metal_over_rock_exclude_roots and c.specificity == 0)
        ]
        _rivals = [c for c in rock if c.genre_id not in _same_sound_rock]
        _metal_total = sum(float(c.score or 0.0) for c in _metal_pool)
        _rock_total = sum(float(c.score or 0.0) for c in _rivals)
        _combined = _metal_total + _rock_total
        _share = (_metal_total / _combined) if _combined > 0 else 0.0
        _threshold = settings.metal_over_rock_min_share

        def _decline(reason: str, **fields: Any):
            """Keep BOTH readings; only same-sound duplicates are redundant."""
            logger.debug(reason, **fields)
            if not _same_sound_rock:
                return candidates, []
            _trigger = max(metal, key=lambda c: (c.confidence, c.score)).display
            _removed_same = [
                _removal(c, REASON_ROCK_SUPPRESSED_BY_METAL, _trigger)
                for c in rock
                if c.genre_id in _same_sound_rock and not c.manual
            ]
            _drop_same = {r["id"] for r in _removed_same}
            return [
                c for c in candidates if c.genre_id not in _drop_same
            ], _removed_same

        if _combined > 0 and _share < _threshold and (1.0 - _share) < _threshold:
            # NO MAJORITY EITHER WAY — the evidence does not settle it, so both
            # readings stand. Only the same-sound duplicates are still redundant.
            return _decline(
                "Genre metal-over-rock policy declined — neither side holds a "
                "majority of the evidence",
                metal_share=round(_share, 3),
                required=_threshold,
                metal=[c.display for c in _metal_pool],
                rival_rock=[c.display for c in _rivals],
            )

        if _combined > 0 and _share < _threshold:
            # ALBUM MAJORITY GATE: rock only wins on an album whose TRACKS
            # individually favour rock. Without this, one strong rock tag on one
            # track could swing the whole album (the Bad Religion / Misfits
            # "punk -> metal" misfire is the mirror image).
            if _majority_allows(FAMILY_ROCK) is False:
                return _decline(
                    "Genre rock-over-metal policy declined — the ALBUM's tracks do "
                    "not majority-favour rock",
                    album_rock_majority=(album_family_majority or {}).get(FAMILY_ROCK),
                    metal=[c.display for c in _metal_pool],
                    rival_rock=[c.display for c in _rivals],
                )
            if not _winner_credible(_rivals):
                return _decline(
                    "Genre rock-over-metal policy declined — the rock winner is "
                    "below the confidence floor",
                    rock_confidence=round(
                        max((float(c.confidence or 0.0) for c in _rivals), default=0.0),
                        3,
                    ),
                    metal=[c.display for c in _metal_pool],
                    rival_rock=[c.display for c in _rivals],
                )
            # ROCK holds the majority: the metal side loses.
            logger.debug(
                "Genre rock-over-metal policy applied — rock holds most of the "
                "evidence",
                rock_share=round(1.0 - _share, 3),
                winner_confidence=round(
                    max((float(c.confidence or 0.0) for c in _rivals), default=0.0),
                    3,
                ),
                metal=[c.display for c in _metal_pool],
                rival_rock=[c.display for c in _rivals],
            )
            _trigger = max(_rivals, key=lambda c: (c.confidence, c.score)).display
            _removed_metal: list[dict[str, Any]] = []
            _drop_metal: set[str] = set()
            for candidate in metal:
                if candidate.manual:
                    continue
                _drop_metal.add(candidate.genre_id)
                _removed_metal.append(
                    _removal(candidate, REASON_METAL_SUPPRESSED_BY_ROCK, _trigger)
                )
            # A same-sound duplicate is redundant in its own right, and metal has
            # just lost the arbitration, so the ROCK member of the pair stays.
            _removed_same_rock = [
                _removal(c, REASON_ROCK_SUPPRESSED_BY_METAL, _trigger)
                for c in rock
                if c.genre_id in _same_sound_rock and not c.manual
            ]
            _drop_metal |= {r["id"] for r in _removed_same_rock}
            return [
                c for c in candidates if c.genre_id not in _drop_metal
            ], _removed_metal + _removed_same_rock

    # ⭐ ALBUM MAJORITY GATE (metal side). Reached only when the share gate above
    # let metal win (or no share could be computed). Metal may replace rock on an
    # album only when a MAJORITY of the album's TRACKS individually favour metal.
    if (
        settings.metal_over_rock_mode == "share"
        and _majority_allows(FAMILY_METAL) is False
    ):
        return _decline(
            "Genre metal-over-rock policy declined — the ALBUM's tracks do not "
            "majority-favour metal",
            album_metal_majority=(album_family_majority or {}).get(FAMILY_METAL),
        )

    # ⭐⭐ THE POLICY IS MUTUAL, BUT ARBITRATED PER PAIR — NOT ON FAMILY TOTALS.
    #
    # It used to be one-directional: metal present meant rock was deleted, with a
    # guard that DECLINED when rock out-scored metal. Declining kept BOTH, which
    # is the reported "894 collection rows ... containing both Alternative Rock
    # and Alternative Metal in final genres".
    #
    # ⚠️ COMPARING FAMILY TOTALS IS THE WRONG SIGNAL. A rock FAMILY total sums
    # every rock candidate, so it beats a single metal candidate almost always —
    # not because the rock reading is better supported, but because the rock side
    # has more siblings in the pool. Measured on an evidence-EQUAL pair
    # (``gothic rock`` + ``gothic metal``, three identical sources each) the totals
    # were rock 2.85 vs metal 2.02, purely because ``gothic rock`` happened to be
    # listed first and kept its rank-decay advantage. A family-total rule would
    # therefore have made rock win nearly every pair and delete the metal genre
    # from exactly the cases this policy exists for.
    #
    # So the question asked here is PER PAIR and about SUPPORT:
    #   * a metal genre that a rock genre is an ANCESTOR of is the SAME SOUND at a
    #     narrower specificity, so metal wins (Gothic Rock -> Gothic Metal);
    #   * otherwise the two are RIVAL genres and the better-supported side wins.
    # "Better supported" is the candidate's own score, not the family's.
    _vocab_for_pairs = get_vocabulary()

    def _qualifier(genre_id: str) -> str:
        """The distinguishing words of a genre, without its family word.

        ``gothic metal`` -> ``gothic``; ``alternative rock`` -> ``alternative``;
        ``grunge`` -> ``grunge``.

        ⚠️ THIS IS HOW "SAME SOUND" IS DECIDED, NOT ANCESTRY.
        The vocabulary does not model the rock counterpart as a parent:
        ``gothic_metal.parents`` is ``('heavy_metal',)`` and
        ``gothic_rock.parents`` is ``('post_punk',)``, so
        ``_is_ancestor('gothic_rock', 'gothic_metal')`` is False even though the
        two describe one sound at two specificities. The shared QUALIFIER is the
        evidence the data actually carries, and it separates the two groups
        cleanly (measured over 14 pairs):
            gothic/folk/progressive/stoner/industrial/symphonic/alternative
                rock+metal  -> same qualifier
            grunge vs alternative metal, math rock vs alternative metal,
            post-grunge vs nu metal, hard rock vs thrash metal
                            -> different qualifier
        """
        entry = _vocab_for_pairs.genres.get(genre_id)
        if entry is None:
            return genre_id
        words = entry.display.casefold().replace("-", " ").split()
        if len(words) > 1 and words[-1] in (FAMILY_METAL, FAMILY_ROCK):
            words = words[:-1]
        return " ".join(words)

    def _pair_verdict(rock_candidate: Candidate, metal_candidate: Candidate) -> bool:
        """True when METAL wins this pair."""
        if _is_ancestor(rock_candidate.genre_id, metal_candidate.genre_id, _vocab_for_pairs):
            # Same sound, narrower name. Metal is the answer by definition.
            return True
        _rq = _qualifier(rock_candidate.genre_id)
        _mq = _qualifier(metal_candidate.genre_id)
        if _rq and _rq == _mq:
            # "Gothic Rock" beside "Gothic Metal": one sound, two specificities.
            # Metal is the narrower name, so metal wins — no support contest.
            return True
        # Genuine rivals (grunge vs alternative metal, math rock vs alternative
        # metal, hard rock vs heavy metal). Metal wins UNLESS it is clearly the
        # weaker reading — the original ratio, applied per pair.
        #
        # ⚠️ THE RATIO IS PER PAIR, NOT ON FAMILY TOTALS. A rock FAMILY total sums
        # every rock candidate, so it beats a single metal candidate almost
        # always — not because the rock reading is better supported, but because
        # the rock side has more siblings in the pool. Comparing the two
        # candidates' own scores keeps the question honest.
        _rock_support = float(rock_candidate.score or 0.0)
        _metal_support = float(metal_candidate.score or 0.0)
        if _rock_support <= 0:
            return True
        return _metal_support >= _rock_support * settings.metal_over_rock_min_ratio

    blocked: set[str] = set()
    _rock_wins_pairs = 0
    # ⚠️ THE PER-PAIR ARBITRATION IS THE ``pair`` MODE ONLY.
    #
    # In ``share`` mode the question is already settled by the gate above: metal
    # holds most of the evidence, so it wins and rock goes. Running the pair loop
    # afterwards would re-litigate that on individual scores and could block the
    # very metal genre the share just endorsed — the two rules would disagree and
    # the outcome would depend on which ran last.
    for metal_candidate in (metal if settings.metal_over_rock_mode == "pair" else []):
        if metal_candidate.manual:
            continue
        winners_for_metal = [
            r for r in rock
            if _pair_verdict(r, metal_candidate)
        ]
        if winners_for_metal:
            continue
        # Every rock counterpart beat this metal genre, so it is removed.
        blocked.add(metal_candidate.genre_id)
        _rock_wins_pairs += 1

    if blocked:
        logger.debug(
            "Genre rock-over-metal policy applied — unrelated rival genres, and "
            "the rock side is better supported",
            removed=[c.display for c in metal if c.genre_id in blocked],
        )
        removed_rock_wins: list[dict[str, Any]] = []
        keep: list[Candidate] = []
        _trigger = max(rock, key=lambda c: (c.confidence, c.score)).display
        for candidate in candidates:
            if candidate.genre_id in blocked:
                removed_rock_wins.append(
                    _removal(candidate, REASON_METAL_SUPPRESSED_BY_ROCK, _trigger)
                )
                continue
            keep.append(candidate)
        return keep, removed_rock_wins

    metal_ids = {c.genre_id for c in metal}
    non_nu_metal = [c for c in metal if c.genre_id != NU_METAL_ID]

    metal_ids = {c.genre_id for c in metal}
    non_nu_metal = [c for c in metal if c.genre_id != NU_METAL_ID]

    removed: list[dict[str, Any]] = []

    # ⚠️ THE COMPANIONS BELONG TO THE CROSSOVER METAL GENRES, NOT TO EVERY METAL.
    #
    # They used to apply ONLY when Nu Metal was the sole metal genre: adding
    # ``Alternative Metal`` switched the exemption off, so ``Hard Rock`` was kept
    # beside Nu Metal but deleted beside Alternative Metal. The collection
    # reported that asymmetry directly — "other than Nu Metal and Hard Rock, most
    # other rock genres wouldn't cross over with Alternative Metal" — and there is
    # no musical reason for it.
    #
    # ⚠️ BUT WIDENING IT TO ALL METAL WOULD BE A REGRESSION. ``Death Metal`` and
    # ``Thrash Metal`` must still suppress ``Alternative Rock``: that is the
    # policy working as intended, not a crossover. So the exemption is scoped to
    # the metal genres that ARE hybrids — see ``_CROSSOVER_METAL_IDS``.
    _metal_is_crossover = bool(metal_ids & _CROSSOVER_METAL_IDS)

    permitted = (
        frozenset(settings.nu_metal_rock_companions)
        if _metal_is_crossover and settings.nu_metal_exception
        else frozenset()
    )

    if non_nu_metal:
        # Strongest metal genre names the trigger, so the reason explains which
        # genre actually won the conflict.
        trigger = max(non_nu_metal, key=lambda c: (c.confidence, c.score)).display
        reason = REASON_ROCK_SUPPRESSED_BY_METAL
    elif NU_METAL_ID in metal_ids and settings.nu_metal_exception:
        trigger = next(c.display for c in metal if c.genre_id == NU_METAL_ID)
        reason = REASON_ROCK_NOT_ALLOWED_BY_NU_METAL
    else:
        # Only Nu Metal, but the exception is switched off: the policy applies.
        trigger = next(c.display for c in metal if c.genre_id == NU_METAL_ID)
        reason = REASON_ROCK_SUPPRESSED_BY_METAL

    if not _winner_credible(non_nu_metal or metal):
        return candidates, []

    drop: set[str] = set()
    for candidate in rock:
        if candidate.manual:
            continue
        if candidate.genre_id in permitted:
            continue
        drop.add(candidate.genre_id)
        removed.append(_removal(candidate, reason, trigger))

    if not drop:
        return candidates, []

    logger.debug(
        "Genre metal-over-rock policy applied",
        removed=sorted(r["id"] for r in removed),
        reason=reason,
        trigger=trigger,
        winner_confidence=round(
            max(
                (float(c.confidence or 0.0) for c in (non_nu_metal or metal)),
                default=0.0,
            ),
            3,
        ),
    )
    return [c for c in candidates if c.genre_id not in drop], removed


def apply_root_fallback(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """NO LONGER DROPS ANYTHING — the rule lives in :func:`select_genres`.

    ⭐ WHY THE RULE IS NOT HERE. Bare family genres ("Rock", "Punk", "Electronic",
    "Pop") are a FALLBACK: they should take a slot only when nothing more specific
    does. The first attempt at that dropped every root whenever ANY specific genre
    was present, which was wrong twice over:

    * ``Pop`` beside ``Synthpop`` — synthpop is ELECTRONIC-family, so it cannot
      replace the pop root. Folding them cost the track its only pop-family genre.
    * ``Death Metal`` + ``Bebop`` + ``Reggae`` — the reggae root was dropped in
      favour of an unrelated metal genre, leaving a reggae track with no reggae
      genre and a slot short of the configured count.

    A root is only redundant against its OWN family (that is
    :func:`remove_generic_parents`); the "fallback" half is an ORDERING problem —
    do not let a root set the relative floor or take a slot a specific genre could
    have filled. That belongs in the selection order, so it lives in
    :func:`select_genres`.

    Kept as a no-op so existing callers and tests that import it keep working.
    """
    return candidates


def filter_artist_only_families(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Artist-only evidence may CONFIRM a family, never INTRODUCE one.

    An artist's genre tags describe the act across its whole career. Letting them
    add a family the recording itself has no track/album evidence for is how Pearl
    Jam's "Even Flow" acquires Nu Metal: the act has touched the genre somewhere,
    so the recording inherits it.

    The rule therefore allows an artist-only candidate whose family already appears
    in TRACK or ALBUM evidence (it corroborates what the recording says) and drops
    one whose family appears nowhere else (it invents a reading).

    ⚠️ IF THERE IS NO TRACK/ALBUM EVIDENCE AT ALL the rule cannot judge anything —
    every candidate would be "foreign" and the track would come out empty. An
    untagged recording whose only evidence is the artist's own tags must keep
    them.
    """
    settings = settings or _settings_from_config(None)
    if not settings.artist_only_same_family or not candidates:
        return candidates

    supported_families = {
        (c.family or c.genre_id)
        for c in candidates
        if c.has_entity(ENTITY_TRACK) or c.has_entity(ENTITY_ALBUM)
    }
    if not supported_families:
        return candidates

    kept: list[Candidate] = []
    dropped: list[Candidate] = []
    for candidate in candidates:
        if candidate.manual or candidate.entities != {ENTITY_ARTIST}:
            kept.append(candidate)
            continue
        if (candidate.family or candidate.genre_id) in supported_families:
            kept.append(candidate)
            continue
        dropped.append(candidate)
        if reasons is not None:
            reasons.append(
                _removal(
                    candidate,
                    REASON_ARTIST_ONLY_FOREIGN_FAMILY,
                    "no track or album evidence for its family",
                )
            )
    if dropped:
        logger.debug(
            "Genre artist-only foreign family dropped",
            dropped=[c.display for c in dropped],
            supported_families=sorted(supported_families),
        )
    return kept


def _named_by_metabrainz_at_track(candidate: Candidate) -> bool:
    """Both MusicBrainz AND ListenBrainz named this at TRACK level.

    ⭐ THE POINT OF THIS TEST. MusicBrainz and ListenBrainz resolve through the
    same MetaBrainz identity, so ``source_group_count`` counts them as ONE
    independent group — correct in general, but it means a genre corroborated by
    exactly those two still fails a two-group gate. For position 3 that is too
    strict: two track-level providers naming the genre is real evidence, however
    they are grouped.
    """
    sources = {
        c.source
        for c in candidate.contributions
        if c.entity == ENTITY_TRACK
    }
    return "musicbrainz" in sources and "listenbrainz" in sources


def apply_declared_redundancy(
    candidates: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Drop a genre whose vocabulary entry lists a selected genre as redundant.

    ⭐ WHY THIS IS DATA AND NOT A HIERARCHY WALK. ``redundant_with`` states
    relationships the parent graph cannot: ``Nu Metal`` beside ``Heavy Metal`` is
    redundant (both describe the same metal umbrella), but ``heavy_metal`` is not
    an ANCESTOR of ``nu_metal`` — they meet at ``metal``. ``Alternative Rock``
    beside ``Emo Pop`` is the same story.

    ⚠️ IT RUNS AFTER THE SLOTS ARE DECIDED. The pipeline then refills any freed
    slot conservatively (see ``_refill_after_declared_redundancy``): the
    replacement must still clear the floors, position levels, family limit and
    redundancy checks, so the rule cannot promote an ineligible candidate.

    ⚠️ IT NEVER EMPTIES A TRACK. If every candidate is lost to a redundant pair the
    first one is kept, because a track with no genre is worse than a track with a
    redundant one — the playlist builders filter on ``genres``.

    ⚠️ ``keep_together`` OVERRIDES A DECLARED LIST — ALWAYS. That setting is the
    collection's explicit statement that two genres belong side by side, and it is
    a deliberate human decision recorded against a specific pair. A data-driven
    redundancy list must not silently reverse it. The v5.2 patch, for instance,
    declares ``alternative_metal`` redundant with ``nu_metal`` while
    ``keep_together`` declares the same pair a valid combination; without this
    guard the patch won, which is the wrong precedence for a generated list.

    Direction is the ENTRY's: a genre is dropped when one of ITS listed ids is
    present.
    """
    settings = settings or _settings_from_config(None)
    if not settings.declared_redundancy or not candidates:
        return candidates

    vocab = vocab or get_vocabulary()
    present = {c.genre_id for c in candidates}

    def _kept_together(first: str, second: str) -> bool:
        return _pair_is_kept(first, second, settings.keep_together)

    drop: set[str] = set()
    for candidate in candidates:
        if candidate.manual:
            continue
        entry = vocab.genres.get(candidate.genre_id)
        if entry is None or not entry.redundant_with:
            continue
        rivals = sorted(
            rid for rid in entry.redundant_with
            if rid in present
            and rid != candidate.genre_id
            and not _kept_together(candidate.genre_id, rid)
        )
        if not rivals:
            continue
        drop.add(candidate.genre_id)
        if reasons is not None:
            display = vocab.genres[rivals[0]].display if rivals[0] in vocab.genres else rivals[0]
            reasons.append(
                _removal(candidate, REASON_DECLARED_REDUNDANT, display)
            )

    if not drop:
        return candidates

    kept = [c for c in candidates if c.genre_id not in drop]
    if not kept:
        # ⚠️ REFUSE TO EMPTY THE TRACK. Restore the single best survivor.
        best = max(candidates, key=lambda c: (c.confidence, c.score))
        logger.debug(
            "Declared redundancy would have emptied the track — keeping the best",
            kept=best.display,
            would_drop=sorted(drop),
        )
        return [best]
    logger.debug(
        "Declared redundancy applied",
        dropped=sorted(drop),
        kept=[c.display for c in kept],
    )
    return kept


def _refill_after_declared_redundancy(
    selected: list[Candidate],
    pool: list[Candidate],
    *,
    vocab: Vocabulary,
    settings: SelectionSettings,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Refill slots freed by ``apply_declared_redundancy``.

    The refill is deliberately conservative: a candidate must still clear the
    confidence/relative floors for the new position, satisfy its position's
    evidence levels, respect the family-slot limit, and not be redundant with
    any already-selected genre (in either direction).
    """
    if not selected or len(selected) >= settings.max_genres:
        return selected
    out = list(selected)
    selected_ids = {c.genre_id for c in out}
    family_counts: dict[str, int] = {}
    for candidate in out:
        family = candidate.family or candidate.genre_id
        family_counts[family] = family_counts.get(family, 0) + 1
    top_score = float(out[0].score or 0.0)

    for candidate in _ranked(pool):
        if len(out) >= settings.max_genres:
            break
        if candidate.genre_id in selected_ids:
            continue
        position = len(out)
        if not (candidate.manual or candidate.rescued or candidate.composed):
            if candidate.confidence < _floor_for(settings, position):
                continue
            relative = _relative_floor_for(settings, position)
            if top_score > 0 and relative and (candidate.score / top_score) < relative:
                continue
            required_levels = (
                settings.position_levels.get(position)
                if settings.position_levels
                else None
            )
            if required_levels and not (candidate.entities & set(required_levels)):
                continue

        entry = vocab.genres.get(candidate.genre_id)
        if entry and not candidate.manual:
            if any(
                rid in selected_ids
                and not _pair_is_kept(candidate.genre_id, rid, settings.keep_together)
                for rid in entry.redundant_with
            ):
                continue
        if any(
            candidate.genre_id in (vocab.genres.get(chosen.genre_id).redundant_with if vocab.genres.get(chosen.genre_id) else ())
            and not _pair_is_kept(chosen.genre_id, candidate.genre_id, settings.keep_together)
            for chosen in out
        ):
            continue

        family = candidate.family or candidate.genre_id
        if family_counts.get(family, 0) >= settings.family_slot_limit:
            track_sources = {
                c.source for c in candidate.contributions if c.entity == ENTITY_TRACK
            }
            if len(track_sources) < settings.family_override_sources:
                continue

        out.append(candidate)
        selected_ids.add(candidate.genre_id)
        family_counts[family] = family_counts.get(family, 0) + 1
        if reasons is not None:
            reasons[:] = [r for r in reasons if r.get("id") != candidate.genre_id]
    return out


def _condense_pool(
    pool: list[Candidate],
    *,
    vocab: Vocabulary,
    settings: SelectionSettings,
    reasons: list[dict[str, Any]],
) -> list[Candidate]:
    """The redundancy stage, in its required order. Appends its own reasons.

    Extracted so :func:`select_album_or_track_genres` can re-run the selection on
    the UNCONDENSED pool when condensing turns out to have emptied it — see
    ``settings.restore_parent_if_empty``.
    """
    pool, generic_removed = remove_generic_parents(pool, settings=settings)
    reasons.extend(generic_removed)

    # ⭐ Heavy Metal is absorbed by any narrower metal genre — the "Heavy Metal is
    # the Same as Metal" rule, kept separate from the specificity-0 mechanism that
    # used to implement it (see ``UMBRELLA_METAL_GENRES``).
    pool = _absorb_umbrella_genres(pool, settings=settings, reasons=reasons)

    pool = remove_redundant_ancestors(
        pool, vocab=vocab, settings=settings, reasons=reasons
    )
    return enforce_family_diversity(pool, settings=settings)


def remove_generic_parents(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Drop a family ROOT when a more specific genre of that family is present.

    ``Metal`` beside ``Melodic Death Metal`` (or ``Death Metal``) spends a slot
    restating the family name: once the evidence names a concrete subgenre, the
    umbrella adds no information. This is the plan's confirmed rule —

        Metal; Death Metal          -> Death Metal
        Rock; Alternative Rock      -> Alternative Rock
        Punk; Hardcore Punk         -> Hardcore Punk
        Electronic; House           -> House

    ⚠️ DELIBERATELY UNCONDITIONAL — the ratio does NOT apply here. The generic
    root usually SCORES HIGHER than its child (``metal`` often leads the list),
    so a "the child must be at least as well supported" guard would keep the
    umbrella almost every time and the rule would never fire. The ratio exists
    for :func:`remove_redundant_ancestors`, where the question is whether a
    NARROWER genre genuinely replaces a different, still-meaningful one. Here
    the pair is a set and its own subset, so support is not the question.

    A child is NEVER inferred from the root, and manual genres are untouched.
    """
    settings = settings or _settings_from_config(None)
    if not settings.remove_generic_parents:
        return candidates, []

    vocab = get_vocabulary()

    drop: set[str] = set()
    removed: list[dict[str, Any]] = []

    for candidate in candidates:
        if candidate.specificity != 0 or candidate.manual:
            continue
        family = candidate.family or candidate.genre_id
        more_specific = [
            other
            for other in candidates
            if other.genre_id != candidate.genre_id
            and other.specificity > 0
            # ⚠️ SAME FAMILY ONLY — deliberately.
            #
            # Families are the collection's own branches: ``metal`` sits under
            # ``rock`` but is its own family, and ``punk`` likewise. Treating a
            # hierarchy walk as the authority would let ``Synthpop`` (declared
            # electronic-family) delete ``Pop`` (pop-family), because synthpop
            # lists ``pop`` as a secondary parent — the reported "the final
            # genres don't really match up" in reverse, and
            # ``test_an_unrelated_family_child_does_not_remove_the_root`` plus
            # ``test_a_generic_root_survives_when_only_an_unrelated_child_is_present``
            # pin it.
            and (other.family or other.genre_id) == family
        ]
        if not more_specific:
            continue
        drop.add(candidate.genre_id)
        trigger = max(more_specific, key=lambda c: (c.confidence, c.score)).display
        removed.append(_removal(candidate, REASON_REDUNDANT_GENERIC_PARENT, trigger))

    if not drop:
        return candidates, []
    return [c for c in candidates if c.genre_id not in drop], removed


#: Genres that act as an UMBRELLA for their family: any more specific member of
#: the same family replaces them, even when the ancestry graph does not say so.
#:
#: ⭐ WHY THIS EXISTS SEPARATELY FROM ANCESTRY.
#:
#: ``heavy_metal`` was once declared specificity 0 so that
#: ``remove_generic_parents`` would absorb it into any narrower metal genre —
#: the request "Heavy Metal is the Same as Metal too". But specificity 0 ALSO
#: handed Hard Rock a 0.05 head start in the metal-vs-rock pair verdict and let
#: the generic-parent rule delete Heavy Metal from metal albums, which is the
#: reported Judas Priest case (every source says Heavy Metal; the result was
#: "Hard Rock").
#:
#: Heavy Metal is now specificity 1 so it competes on evidence, and this set
#: keeps the umbrella behaviour explicitly. It must be a NAMED SET rather than
#: ancestry because Nu Metal and Alternative Metal descend from
#: ``alternative_metal`` -> ``metal``, NOT from ``heavy_metal`` — the ancestry
#: walk never reached them, which is why specificity 0 was doing that work.
UMBRELLA_METAL_GENRES: frozenset[str] = frozenset({"heavy_metal"})


def _absorb_umbrella_genres(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Drop an umbrella genre when a more specific genre of its family is present.

    "Heavy Metal is the Same as Metal": beside Thrash/Death/Black/Power Metal,
    or beside the alternative-metal branch (Nu Metal, Alternative Metal), the
    narrower name is the answer and "Heavy Metal" adds nothing.

    ⚠️ SAME FAMILY ONLY. This must not reach across to ``hard_rock``: that pair
    is a genuine rock-vs-metal rivalry settled on evidence by
    ``apply_metal_over_rock_policy``, and absorbing Heavy Metal there would
    reinstate the exact Judas Priest bug this exists to prevent.

    ⚠️⚠️ PRESENCE IS NOT ENOUGH — the narrower genre must carry comparable
    support (``settings.umbrella_absorb_min_ratio``). Absorbing on mere presence
    let ONE stray ``nu metal`` tag delete a three-source Heavy Metal reading:

        Judas Priest - Redeemer of Souls
            Heavy Metal   (MusicBrainz + Discogs + ListenBrainz)  -> "Nu Metal"

    The rule's own cases (Heavy Metal beside Thrash/Death/Power Metal) are
    close calls on evidence, so the floor is 0.60 — low enough to keep them,
    high enough to reject the weak tail that caused the misassignment.
    """
    settings = settings or _settings_from_config(None)
    if not candidates:
        return candidates

    family_of = {c.genre_id: (c.family or c.genre_id) for c in candidates}

    drop: set[str] = set()
    for candidate in candidates:
        if candidate.manual or candidate.genre_id not in UMBRELLA_METAL_GENRES:
            continue
        family = family_of.get(candidate.genre_id)
        threshold = float(candidate.score or 0.0) * settings.umbrella_absorb_min_ratio
        narrower = [
            other
            for other in candidates
            if other.genre_id != candidate.genre_id
            and other.specificity > candidate.specificity
            and (other.family or other.genre_id) == family
            and float(other.score or 0.0) >= threshold
        ]
        if not narrower:
            continue
        drop.add(candidate.genre_id)
        if reasons is not None:
            trigger = max(narrower, key=lambda c: (c.confidence, c.score)).display
            reasons.append(
                _removal(candidate, REASON_REDUNDANT_GENERIC_PARENT, trigger)
            )
    if not drop:
        return candidates
    return [c for c in candidates if c.genre_id not in drop]


#: Minimum specificity for the CORROBORATED-ANCESTRY exemption: a single-source
#: child at or above this specificity may ride a parent/ancestor that another
#: independent source group corroborates.
#:
#: It was 3 (microgenres only — Traditional Doom Metal, Progressive Death
#: Metal …). At 2 it also covers the specificity-2 children that were still
#: being lost to a corroborated parent — Indie Rock → Alternative Rock, Pop
#: Punk → Punk, Nu Metal → Alternative Metal, Pop Rock → Rock. Measured on the
#: album-first dry run: 87% of the remaining specific-child losses have an
#: ancestor named by a second source group.
CORROBORATED_ANCESTRY_MIN_SPECIFICITY = 2


def require_source_corroboration(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
    vocab: "Vocabulary | None" = None,
) -> list[Candidate]:
    """Drop genres that only ONE independent source claims.

    ⭐⭐ THE SINGLE-SOURCE GATE.

    Every reported "clearly wrong" genre in the collection had the same shape:
    one provider said it, and nothing else did.

        Green Day     Rock; Jazz; Trance        <- MusicBrainz release tags
        Lacuna Coil   Gothic Metal; Blues       <- MusicBrainz "blues, new age"
        Arch Enemy    ...; Black Metal          <- a minor MusicBrainz tag
        A7X           ...; Symphonic Metal      <- no source supports it

    ``score_candidates`` already BONUSED agreement across sources but never
    REQUIRED it, and a lone ``musicbrainz@album`` tag scores 0.70 — above the
    0.60 first-slot floor. Requiring corroboration is what the collection asked
    for: "requiring a genre to appear in at least two sources would remove most
    of these."

    MANUAL genres are never dropped: an explicit user correction outranks the
    gate by definition.

    ⚠️ RUNS AFTER family-outlier rejection and BEFORE the collection policy and
    hierarchy condensation. That order is deliberate:

    * Earlier would let a rejected lone tag influence the family totals.
    * Later — the original placement, between condensation and the trim — let a
      lone tag DELETE a well-supported ancestor before being dropped itself:

          The Offspring - Want You Bad
              Punk (MusicBrainz + ListenBrainz, also tagged "punk rock")
              removed as Pop Punk's ancestor; Pop Punk (MusicBrainz only) then
              gated out. Neither survived, so the track kept only
              "Alternative Rock".

    Validating the evidence first means an uncorroborated child can no longer
    take its corroborated parent down with it.
    """
    settings = settings or _settings_from_config(None)
    minimum = max(1, int(settings.min_independent_sources or 1))
    if minimum <= 1:
        return candidates

    # ⭐ SEASONAL MARKERS ARE EXEMPT.
    #
    # The holiday family is not a CLAIMED genre — it is a property of the album
    # or track ("this is a Christmas record") and the playlist builder keys off
    # it. One source naming Christmas is the normal case, and gating it removed
    # the token entirely, which would drop every seasonal album out of its
    # playlist. Same reasoning as MANUAL: it is not evidence to be corroborated.
    try:
        from services.enrichment.genre_aggregation_service import (
            is_holiday_family_token,
        )
    except Exception:  # pragma: no cover - defensive
        is_holiday_family_token = lambda _v: False  # noqa: E731

    # ⭐ A GENRE IS ONLY "UNCORROBORATED" WHEN SOMETHING ELSE COULD HAVE AGREED.
    #
    # Corroboration needs a second voice. If only ONE provider supplied any
    # genre at all, there is nothing to corroborate against and the gate must
    # not fire — otherwise a track whose only evidence is Discogs (or only
    # Last.fm) is blanked completely, which is strictly worse than the single
    # tag it started with. Same reasoning as ``essentia_fallback`` and the
    # ``navidrome`` exemption: a lone source is not a contradiction.
    #
    # ⚠️ THE GATE STILL FIRES WHEN SOURCES GENUINELY DISAGREE. Two providers
    # that both speak, where only one names a genre, is exactly the reported
    # case (MusicBrainz "Jazz" beside Discogs "Pop Punk").
    #
    # ⭐⭐ A HOLIDAY-ONLY PROVIDER IS NOT A VOICE ABOUT THE MUSIC.
    #
    # Reported: a genuinely seasonal album ("Rock" from MusicBrainz, "Christmas"
    # from Discogs) was emptied of its musical genres — Rock was then the only
    # candidate with a single source, so the gate dropped it and the track ended
    # up Christmas-only. "Christmas" describes the album's OCCASION; a provider
    # that said nothing but that has not corroborated anything musical, and must
    # not count as the second voice that lets the gate reject the music.
    def _is_holiday_only_source(source: str) -> bool:
        named = [
            candidate
            for candidate in candidates
            if source in candidate.sources
            and not candidate.manual
        ]
        return bool(named) and all(
            is_holiday_family_token(candidate.genre_id)
            or is_holiday_family_token(candidate.display)
            for candidate in named
        )

    provider_sources: set[str] = set()
    for candidate in candidates:
        for source in candidate.sources:
            base = str(source or "").split("@", 1)[0].strip().casefold()
            if base in ("navidrome", "essentia", "manual", "context", "library"):
                continue
            if _is_holiday_only_source(source):
                continue
            provider_sources.update(independent_source_groups([source]))
    if len(provider_sources) < 2:
        return candidates

    # ⭐ THE ``single_source_ok`` EXEMPTION — see ``GenreEntry.single_source_ok``.
    #
    # Built ONCE from the whole candidate set: the point of the rule is that
    # DIFFERENT source groups agreed about the genre's BROADER identity (Doom
    # Metal, Folk Metal, Metalcore) even though only one named the narrow one.
    # That support lives on the parent/family candidates, not on this one, so it
    # cannot be read off the candidate being judged.
    try:
        # ⚠️ THE CALLER'S VOCABULARY, not ``get_vocabulary()``. Reading the global
        # here would ignore the ``vocab=`` the caller passed and make the rule
        # impossible to test — the first version did exactly that, and a
        # before/after measurement compared the exemption against itself.
        by_id = (vocab or get_vocabulary()).genres
    except Exception:  # pragma: no cover - defensive
        by_id = {}

    supported_genres: dict[str, set[str]] = {}
    if any(
        by_id.get(c.genre_id) and by_id[c.genre_id].single_source_ok
        for c in candidates
    ):
        for candidate in candidates:
            if candidate.manual:
                continue
            # ⚠️ ONE GROUP IS ENOUGH HERE. The requirement is that the support
            # comes from a group DIFFERENT from the candidate's own — not that
            # the parent was itself corroborated. Requiring two groups made the
            # rule unreachable for the exact case it exists for (Discogs says
            # Doom Metal, MusicBrainz says Traditional Doom Metal), since Discogs
            # alone is a single group.
            groups = independent_source_groups(candidate.sources)
            if not groups:
                continue
            supported_genres.setdefault(candidate.genre_id, set()).update(groups)

    def _exempt(candidate: "Candidate") -> bool:
        """A narrow genre backed by a second group's support for its ANCESTRY.

        ⚠️ ARTIST-ONLY EVIDENCE NEVER QUALIFIES. An artist tag is one value for a
        whole act, so it is exactly what the gate exists to suppress — exempting
        it would put the same genre on every track of every album again.

        ⚠️ ANCESTRY, NOT BARE FAMILY. Keying on the family alone made ANY metal
        tag corroborate ANY metal microgenre — Discogs "Death Metal" would have
        revived Pagan Metal, which it says nothing about. The support must name
        the genre's parent or a broader genre of the same branch.
        """
        if not by_id:
            return False
        entry = by_id.get(candidate.genre_id)
        if entry is None or not entry.single_source_ok:
            return False
        if not (candidate.has_entity(ENTITY_TRACK) or candidate.has_entity(ENTITY_ALBUM)):
            return False
        own = independent_source_groups(candidate.sources)
        for key in (*entry.parents, *entry.ancestors(by_id)):
            if not key:
                continue
            if supported_genres.get(key, set()) - own:
                return True
        return False

    def _has_corroborated_ancestor(candidate: "Candidate") -> bool:
        """A single-source child may ride a corroborated parent/ancestor.

        This is the general form of the ``single_source_ok`` exemption: a
        provider naming a narrow subgenre (Traditional Doom Metal) should not
        lose it when another source independently corroborates the broader
        parent (Doom Metal). The parent must itself have the required number of
        independent source groups, so a lone sibling or a same-group echo does
        not qualify.

        ⚠️ AT SPECIFICITY 2 ONLY THE DIRECT PARENT COUNTS.

        Walking every ancestor reaches the family root ("rock", "metal", "pop"),
        which two groups corroborate on nearly every album — so a lone
        "Nu Metal" tag would ride the album's "Rock" and the reported Judas
        Priest / Redeemer of Souls regression returns ("the stray tag deleted
        Heavy Metal"). The direct parent is the claim the child refines; at
        specificity 3+ the deeper walk is kept as it was.
        """
        if not by_id:
            return False
        entry = by_id.get(candidate.genre_id)
        if entry is None or entry.specificity < CORROBORATED_ANCESTRY_MIN_SPECIFICITY:
            return False
        if not (candidate.has_entity(ENTITY_TRACK) or candidate.has_entity(ENTITY_ALBUM)):
            return False
        ancestry = (
            tuple(entry.parents)
            if entry.specificity < 3
            else (*entry.parents, *entry.ancestors(by_id))
        )
        for key in ancestry:
            if not key:
                continue
            parent = next(
                (c for c in candidates if c.genre_id == key and c is not candidate),
                None,
            )
            if parent is None:
                continue
            if parent.manual:
                return True
            if len(independent_source_groups(parent.sources)) >= minimum:
                return True
        return False

    kept: list[Candidate] = []
    for candidate in candidates:
        if candidate.manual:
            kept.append(candidate)
            continue
        if is_holiday_family_token(candidate.genre_id) or is_holiday_family_token(
            candidate.display
        ):
            kept.append(candidate)
            continue
        if len(independent_source_groups(candidate.sources)) >= minimum:
            kept.append(candidate)
            continue
        # ⭐ A NARROW GENRE WITH CORROBORATED ANCESTRY — see ``single_source_ok``.
        #
        # Checked BEFORE the position-3 MetaBrainz concession: a child named by
        # MusicBrainz + ListenBrainz at track level but whose parent another
        # group also corroborates is a normal specific candidate, not a
        # last-slot-only pair. The old order marked it ``metabrainz_pair`` and
        # ``select_genres`` then refused it at position 1, so condensation had
        # already dropped the parent and the parent was restored as the answer
        # (Melodic Metalcore -> Metalcore, Traditional Doom Metal -> Doom Metal).
        if _exempt(candidate):
            logger.debug(
                "Genre kept on single-source exemption — its parent or family "
                "is corroborated by another source group",
                genre=candidate.display,
                sources=sorted(candidate.sources),
            )
            candidate.rescue_route = "SINGLE_SOURCE_OK"
            kept.append(candidate)
            continue
        if _has_corroborated_ancestor(candidate):
            logger.debug(
                "Genre kept on single-source exemption — its parent/ancestor "
                "is corroborated by another source group",
                genre=candidate.display,
                sources=sorted(candidate.sources),
            )
            candidate.rescue_route = "SINGLE_SOURCE_ANCESTOR"
            kept.append(candidate)
            continue
        # ⭐ POSITION-3 CONCESSION: MusicBrainz AND ListenBrainz, both at TRACK
        # level, is a real second voice — they simply share a source GROUP, so the
        # ordinary two-group test cannot see them as two. Rescuing the candidate
        # here lets the selection place it at position 3 under its own rule (see
        # ``select_genres``), which is the only position this may fill.
        if settings.position3_new_family and _named_by_metabrainz_at_track(candidate):
            candidate.metabrainz_pair = True
            kept.append(candidate)
            continue
        if reasons is not None:
            lone = ", ".join(sorted(candidate.sources)) or "no source"
            reasons.append(
                _removal(
                    candidate,
                    REASON_SINGLE_SOURCE,
                    f"only {lone} (needs {minimum})",
                )
            )

    # ⭐ A GATE THAT EMPTIES THE SET IS WORSE THAN THE BUG IT FIXES — but ONLY
    # WHEN THE SOURCES GENUINELY DISAGREED.
    #
    # Green Day's Demolicious is that case: MusicBrainz supplied "Rock; Jazz;
    # Trance" and Discogs "Pop Punk; Punk", and EVERY one of those is
    # single-source — MusicBrainz never said Pop Punk, Discogs never said Rock.
    # Strictly applied, the gate blanks the album and loses the CORRECT genre
    # with the wrong ones, which is worse than what it started with.
    #
    # ⚠️ THIS DOES NOT RESCUE A LONE-SOURCE TRACK. ``provider_sources`` above
    # returns early when fewer than two providers spoke, so this branch is only
    # reachable when at least two providers were heard and every candidate was
    # uncorroborated — a genuine disagreement, not one tag on its own.
    #
    # The ONE kept candidate is the MOST SPECIFIC, not the highest-scoring.
    # MusicBrainz's generic "Rock" outscores Discogs' "Pop Punk", but "Pop Punk"
    # is what the album actually is (the report's own answer) and a generic
    # parent says less. Score breaks the tie inside a specificity band.
    if not kept and candidates:
        best = max(
            candidates,
            key=lambda c: (c.specificity, c.confidence, c.score),
        )
        # ⚠️ The rescue must survive the CONFIDENCE FLOORS too. Rescuing it here
        # and then letting ``trim_to_final`` reject it (a lone provider tag
        # usually scores below the 0.60 first floor) blanked the track anyway —
        # the exact outcome this safeguard exists to prevent.
        best.rescued = True
        kept.append(best)
        if reasons is not None:
            for entry in list(reasons):
                if entry.get("genre") == best.display:
                    reasons.remove(entry)

    return kept


def trim_to_final(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    limit: int | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Keep up to ``limit`` of the CLEANED set. Returns ``(kept, removed)``.

    ⚠️ DELEGATES to :func:`select_genres` — the ONE implementation of "each
    position must earn its place". It is not a plain top-N slice: every position
    keeps its confidence floor and its relative floor against the leader.
    Without that, raising the final count from 3 to 4 filled the extra slot with
    whatever happened to be next — a lone ``Bebop`` beside a well-supported
    Death Metal track.

    This function only adds the REMOVAL RECORDS, working out which candidates
    ``select_genres`` dropped and why, so a result stays explainable. It must
    not re-implement the selection itself: two copies of these floors would
    drift, and the verbose one always wins by accident.
    """
    settings = settings or _settings_from_config(None)
    if limit is not None:
        settings = SelectionSettings(
            **{**settings.__dict__, "max_genres": max(1, int(limit))}
        )

    selected = select_genres(candidates, settings=settings)
    kept_ids = {c.genre_id for c in selected}
    cap = settings.max_genres

    ranked = _ranked(candidates)
    leader = ranked[0] if ranked else None
    leader_score = leader.score if leader else 0.0

    removed: list[dict[str, Any]] = []
    for candidate in ranked:
        if candidate.genre_id in kept_ids:
            continue
        # The reason is REPORTING only — ``select_genres`` already decided.
        # Reporting the most specific explanation available keeps the preview
        # useful without letting it influence the outcome.
        position = len(kept_ids)
        if position >= cap:
            removed.append(
                _removal(candidate, REASON_OUTSIDE_FINAL_LIMIT, f"top {cap}")
            )
        elif not candidate.manual and candidate.confidence < _floor_for(settings, position):
            removed.append(
                _removal(
                    candidate,
                    REASON_LOW_CONFIDENCE,
                    f"floor {_floor_for(settings, position):.2f}",
                )
            )
        elif (
            leader is not None
            and leader_score > 0
            and (candidate.score / leader_score) < _relative_floor_for(settings, position)
        ):
            # ⭐ THE RELATIVE FLOOR GETS ITS OWN REASON CODE (reported ask).
            #
            # This is the branch that decides whether the 0.45 ratio against the
            # leader is what keeps a subgenre out. It previously reported
            # LOW_CONFIDENCE, which is indistinguishable from failing the
            # confidence floor — two different questions, and the audit needs to
            # tell them apart to answer "is the ratio suppressing subgenres?".
            # THE FLOOR VALUE IS UNCHANGED.
            removed.append(
                _removal(
                    candidate,
                    REASON_RELATIVE_FLOOR,
                    f"below {_relative_floor_for(settings, position):.0%} of "
                    f"{leader.display if leader else 'the leader'} "
                    f"(slot {position + 1})",
                )
            )
        else:
            removed.append(_removal(candidate, REASON_LOW_CONFIDENCE, "not selected"))

    return selected, removed


# ---------------------------------------------------------------------------
# Condensation
# ---------------------------------------------------------------------------

def _is_ancestor(ancestor: str, descendant: str, vocab: Vocabulary) -> bool:
    entry = vocab.genres.get(descendant)
    if entry is None:
        return False
    return ancestor in entry.ancestors(vocab.genres)


def _child_of_selected(
    candidate: "Candidate",
    selected: list["Candidate"],
    settings: "SelectionSettings",
) -> bool:
    """True when a selected genre is *candidate*'s own ANCESTOR and the pair is
    declared ``keep_together`` — the collection's statement that both belong on
    the track, so the relative floor (measured against that ancestor's larger
    score) must not reject the narrower claim."""
    if not selected:
        return False
    try:
        vocab = get_vocabulary()
    except Exception:  # pragma: no cover - defensive
        return False
    by_id = vocab.genres
    entry = by_id.get(candidate.genre_id)
    if entry is None:
        return False
    ancestors = entry.ancestors(by_id)
    return any(
        other.genre_id in ancestors
        and _pair_is_kept(candidate.genre_id, other.genre_id, settings.keep_together)
        for other in selected
    )


def _pair_is_kept(a: str, b: str, keep: frozenset[tuple[str, str]]) -> bool:
    return (a, b) in keep or (b, a) in keep


def _names_parent(
    parent: Candidate, child: Candidate, vocab: Vocabulary
) -> bool:
    """Does *child*'s NAME literally contain *parent*'s name?

    Used only to decide whether a CROSS-FAMILY ancestor may be absorbed. The
    vocabulary files several rock-family genres under their own branch
    (``pop_rock`` -> rock family, ``folk_rock`` -> folk family), so a family
    comparison alone cannot tell "Pop Rock restates Pop" from "Synthpop reaches
    Pop through a secondary parent but is a different sound".

    The names settle it, which is exactly how the collection described it:
    "pop should be removed by pop rock", "folk should be removed by folk rock".
    Word-bounded on the parent's display name, so ``Pop Rock`` matches ``Pop``
    while ``Pop Punk`` (a punk genre, whose own display is "Pop Punk") matches
    on "Pop" too and is then judged by its own family — and ``Synthpop`` does
    not match at all.
    """
    parent_words = [w for w in parent.display.casefold().replace("-", " ").split() if w]
    if not parent_words:
        return False
    child_name = child.display.casefold().replace("-", " ")
    child_words = child_name.split()
    # The child must name EVERY word of the parent, in order, as whole words.
    for start in range(len(child_words) - len(parent_words) + 1):
        if child_words[start:start + len(parent_words)] == parent_words:
            return True
    return False


def remove_redundant_ancestors(
    candidates: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Drop a selected genre when a MORE SPECIFIC selected genre covers it.

    §9: "When one selected genre is an ancestor of another selected genre, remove
    the ancestor unless it adds meaningful independent information." ``rock``
    beside ``melodic death metal`` spends a slot on nothing.

    Exceptions:

    * ``keep_together`` — pairs that are NOT simple parent/child duplicates.
    * ``conditional_keep`` — collapse only when the narrower genre has no
      track/album evidence of its own.
    * ``mutually_exclusive`` — pairs where only ONE identity may survive. The
      broader ancestor is dropped even when it scores HIGHER, so a track never
      carries both ``alternative rock`` and ``alternative metal``.
    """
    vocab = vocab or get_vocabulary()
    settings = settings or _settings_from_config(None)

    # ⭐ An APPROVED Nu Metal companion is exempt from ancestor condensation.
    #
    # ``alternative_rock`` is an ancestor of ``nu_metal`` (through
    # ``alternative_metal``), so this rule deleted it before the metal-over-rock
    # policy ever saw it — the Nu Metal exception could therefore never keep the
    # very genre it exists to keep. If the exception is enabled and an accepted
    # Nu Metal genre is present, its approved companions stand.
    _nu_metal_companions: frozenset[str] = frozenset()
    if settings.nu_metal_exception:
        has_nu_metal = any(
            c.genre_id == NU_METAL_ID for c in candidates
        )
        if has_nu_metal:
            _nu_metal_companions = frozenset(settings.nu_metal_rock_companions)

    drop: set[str] = set()
    triggers: dict[str, tuple[str, str]] = {}

    # Family totals, used to decide WHICH side of an exclusive pair survives.
    _family_totals: dict[str, float] = {}
    for candidate in candidates:
        key = candidate.family or candidate.genre_id
        _family_totals[key] = _family_totals.get(key, 0.0) + float(candidate.score or 0.0)

    for candidate in candidates:
        _is_nu_companion = candidate.genre_id in _nu_metal_companions
        for other in candidates:
            if other.genre_id == candidate.genre_id:
                continue
            # Metal and Punk are independent family roots now, but the bare
            # Rock umbrella still adds no information beside either family.
            if candidate.genre_id == "rock" and (
                other.family or other.genre_id
            ) in {"metal", "punk"}:
                drop.add(candidate.genre_id)
                triggers[candidate.genre_id] = (
                    REASON_REDUNDANT_ANCESTOR, other.display,
                )
                break
            if not _is_ancestor(candidate.genre_id, other.genre_id, vocab):
                continue
            # ⚠️ THE EXPLICIT PAIR RULES COME FIRST — they are statements about
            # these two genres specifically, so no general heuristic may skip
            # past them. The cross-family guard below is a heuristic; a
            # ``mutually_exclusive`` pair is a decision.
            #
            # ⭐ THE Nu METAL COMPANION EXEMPTION MUST NOT REACH THIS BRANCH.
            #
            # ``alternative_rock`` is an approved Nu Metal companion, and the
            # exemption below exists so the metal-over-rock policy can still SEE
            # it. But the exemption used to ``continue`` before this check ran,
            # so a track carrying Nu Metal kept BOTH Alternative Rock and
            # Alternative Metal — the reported 894 rows ("Deftones – Please
            # Please Please Let Me Get What I Want: Alternative Rock; Nu Metal;
            # Alternative Metal; Cover").
            #
            # Being an approved companion is permission to survive the METAL
            # policy; it is not permission to contradict the exclusive pair.
            # Those are different questions and only the first is exempt.
            if _pair_is_kept(
                candidate.genre_id, other.genre_id, settings.mutually_exclusive
            ):
                # Unconditional: the exclusive pair must not co-exist, even
                # when the broader ancestor has more support. A track keeps ONE
                # "Alternative *" identity — the reported "Alternative Rock,
                # Alternative Metal, Cover" is the regression this prevents.
                drop.add(candidate.genre_id)
                triggers[candidate.genre_id] = (
                    REASON_EXCLUSIVE_CONFLICT, other.display,
                )
                break
            if _is_nu_companion:
                # Kept for the Nu Metal exception; the policy makes the final
                # call. Only the ANCESTOR rules below are waived.
                continue
            if _pair_is_kept(candidate.genre_id, other.genre_id, settings.keep_together):
                continue
            if _pair_is_kept(candidate.genre_id, other.genre_id, settings.conditional_keep):
                # Keep both only when the narrower one stands on track/album
                # evidence rather than on the artist's own broad tags.
                if other.has_entity(ENTITY_TRACK) or other.has_entity(ENTITY_ALBUM):
                    continue

            # ⚠️ FAMILIES ARE THE TRACK'S BRANCHES — crossing one is not A
            # replacement, WITH ONE PRECISE EXCEPTION.
            #
            # ``synthpop`` lists ``pop`` as a secondary parent while being an
            # ELECTRONIC-family genre, so a raw hierarchy walk let Synthpop
            # delete Pop from a track whose pop evidence (3.05) outweighed it.
            # That is a different sound and must not collapse.
            #
            # But ``Pop Rock`` and ``Folk Rock`` also cross families (rock-family
            # children of pop/folk) and DO need to absorb their parent — the
            # reported "pop should be removed by pop rock", "folk should be
            # removed by folk rock". The distinction that separates them is the
            # one the request itself used: the child's NAME contains the parent's
            # name. "Pop Rock" names Pop; "Synthpop" does not.
            #
            # (``Punk Rock`` used to be the third example here. It is now the
            # same genre as ``Punk``, so there is no pair left to absorb.)
            _cross_family = (
                (other.family or other.genre_id)
                != (candidate.family or candidate.genre_id)
            )
            if _cross_family and not _names_parent(candidate, other, vocab):
                continue
            # ⭐ PREFER THE SPECIFIC DESCENDANT ONLY WHEN IT IS SUPPORTED. A
            # weakly supported child (e.g. a stray "Power Metal" tag) must not
            # delete a stronger parent ("Heavy Metal"). At/above the ratio the
            # child absorbs the parent as before (Power Metal at 0.86 survives).
            if settings.prefer_specific_descendant:
                _parent_score = float(candidate.score or 0.0)
                _child_score = float(other.score or 0.0)
                _child_entry = vocab.genres.get(other.genre_id)
                _narrow_enough = bool(
                    _child_entry is not None
                    and (
                        _child_entry.single_source_ok
                        or _child_entry.specificity
                        >= CORROBORATED_ANCESTRY_MIN_SPECIFICITY
                    )
                )
                # A narrow child whose ancestor is corroborated by ANOTHER
                # independent group is a refinement of accepted evidence, not a
                # stray tag — it may absorb the weaker ancestor regardless.
                _ancestry_corroborated = bool(
                    _narrow_enough
                    and other.has_entity(ENTITY_TRACK)
                    and (
                        independent_source_groups(candidate.sources)
                        - independent_source_groups(other.sources)
                    )
                )
                if (
                    _parent_score > 0
                    and _child_score
                    < settings.minimum_child_score_ratio * _parent_score
                    and not _ancestry_corroborated
                ):
                    continue
            # ⚠️ THE RATIO DOES NOT APPLY TO A TRUE ANCESTOR/DESCENDANT PAIR.
            #
            # ``ancestor_replace_min_ratio`` asks "is the narrower genre at least
            # as well supported as the one it would replace?" — the right
            # question for a candidate that shows up through the hierarchy but
            # means something separate. It is the WRONG question for a genre that
            # is literally a superset of the other: ``death metal`` contains
            # ``melodic death metal`` by definition, so support cannot decide
            # which of the two names the sound. Providers tag the umbrella more
            # often, so the umbrella wins the ratio and BOTH survive — which is
            # the reported "death metal should be removed by melodic death
            # metal" (749 tracks in the export) and "grunge should be removed by
            # post-grunge" (187).
            #
            # This matches ``remove_generic_parents``, which is already
            # deliberately unconditional for exactly the same reason.
            #
            # The ratio still governs the pair types that genuinely need it,
            # handled above: ``keep_together`` keeps distinct aspects together,
            # and ``conditional_keep`` requires independent evidence.
            drop.add(candidate.genre_id)
            triggers[candidate.genre_id] = (REASON_REDUNDANT_ANCESTOR, other.display)
            break

    if drop:
        if reasons is not None:
            for candidate in candidates:
                hit = triggers.get(candidate.genre_id)
                if hit is None:
                    continue
                reasons.append(_removal(candidate, hit[0], hit[1]))
        logger.debug("Genre hierarchy condensation", dropped=sorted(drop))
    return [c for c in candidates if c.genre_id not in drop]


def enforce_family_diversity(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
) -> list[Candidate]:
    """Cap how many genres come from one hierarchy branch.

    §10: "No more than two selected genres from the same immediate hierarchy
    branch unless the third has strong independent track-level support." Without
    it ``rock`` + ``alternative rock`` + ``indie rock`` can consume every slot
    merely because all three are common.

    Expects ``candidates`` sorted best-first; the weakest offender is dropped.
    """
    settings = settings or _settings_from_config(None)

    kept: list[Candidate] = []
    per_family: dict[str, int] = {}

    for candidate in candidates:
        family = candidate.family or candidate.genre_id
        used = per_family.get(family, 0)
        if used >= settings.family_slot_limit:
            track_sources = {
                c.source for c in candidate.contributions if c.entity == ENTITY_TRACK
            }
            if len(track_sources) < settings.family_override_sources:
                logger.debug(
                    "Family slot limit reached — dropping the weakest of the branch",
                    genre=candidate.display,
                    family=family,
                    used=used,
                )
                continue
        per_family[family] = used + 1
        kept.append(candidate)

    return kept


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------

def _rank_key(candidate: "Candidate") -> tuple:
    """The ONE ranking key. Score first, then the NAME for a deterministic tie.

    ⚠️ REPORTED: "Genre order changes between tracks". The key used to be
    ``(confidence, score, specificity)`` with ``reverse=True`` and no final
    discriminator, so two candidates scoring identically fell back to Python's
    stable sort — i.e. the INPUT order, which is the iteration order of
    ``source_map``. Two tracks with the same evidence could therefore list the
    same genres in different orders, and the order leaked all the way to the
    written tag.

    Sorting on the display name LAST makes the order a property of the data.
    ``reverse=True`` would invert it into a Z-descending sort, so the name is
    negated via a wrapper that sorts ascending on a descending list — see
    ``_ranked`` below, which sorts ascending on the negated numeric keys instead.
    """
    return (-float(candidate.confidence), -float(candidate.score),
            -int(candidate.specificity), str(candidate.display).casefold(),
            str(candidate.genre_id))


def _ranked(candidates: list["Candidate"]) -> list["Candidate"]:
    """Rank with ``_rank_key`` — the single implementation.

    ⭐ ONE PLACE. Four near-identical ``sorted(...)`` expressions drifted apart
    before; every one of them now calls this, so a change to the ranking (like
    the alphabetical tie-break) applies uniformly and cannot be half-applied.
    """
    return sorted(candidates, key=_rank_key)


def rank_and_condense(
    candidates: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    settings: SelectionSettings | None = None,
) -> list[Candidate]:
    """Score-order the candidates.

    Condensation and family diversity are applied by the caller AFTER outlier
    removal, so a family trimmed to two representatives cannot hide the full
    support it had before trimming. Split out from :func:`select_genres` so the
    FULL considered set stays available: the report's provenance requirement
    (§15) is that a result be explainable, and "why is my genre missing" is
    unanswerable if the losers are discarded before anyone can look at them.
    """
    return _ranked(candidates)


def remove_family_outliers(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
    reasons: list[dict[str, Any]] | None = None,
    vocab: Vocabulary | None = None,
) -> list[Candidate]:
    """Drop a genre family that is only a tiny minority of the evidence.

    Providers often return one long, alphabetically sorted tag list. After
    rank-decay is neutralised those tags are equal evidence, but an unrelated
    lone tag can still win a slot because it is more specific. A family whose
    total score is below ``family_consensus_min_share`` of the strongest
    family is an outlier — the reported ``alternative rock`` beside a large
    pop/dance-pop/synth-pop cluster — and is removed before selection.

    ⭐ ORDER IS LOAD-BEARING: this runs BEFORE the metal-over-rock policy. An
    isolated, weakly supported metal tag must be rejected as an outlier rather
    than being allowed to delete a well-supported rock cluster (the reported
    Offspring case: ``Punk Rock; Punk; Rock`` plus one weak ``Death Metal``).
    Suppressing on an outlier makes the outlier effect STRONGER than its own
    evidence, which is the opposite of validating the evidence first.
    """
    settings = settings or _settings_from_config(None)
    if not candidates:
        return []

    family_scores: dict[str, float] = {}
    for candidate in candidates:
        family = candidate.family or candidate.genre_id
        family_scores[family] = family_scores.get(family, 0.0) + max(candidate.score, 0.0)

    strongest = max(family_scores.values(), default=0.0)
    if strongest <= 0:
        return candidates

    floor = strongest * settings.family_consensus_min_share
    # ⭐ A ``slot: "marker"`` genre is EXEMPT from this test. A marker exists
    # precisely because its evidence is thin — one "Christmas" tag on a track
    # whose music is well supported — and a marker never competes for a slot, so
    # the outlier rule has nothing to protect here. Without this exemption the
    # only Christmas tag on a metal album was dropped as a lone family and the
    # playlist builder lost the marker it filters on.
    marker_ids = _marker_genre_ids(vocab)

    def _family_outlier_candidate(candidate: Candidate) -> bool:
        return bool(
            candidate.manual
            or candidate.genre_id in marker_ids
            or family_scores.get(candidate.family or candidate.genre_id, 0.0) >= floor
        )

    kept = [c for c in candidates if _family_outlier_candidate(c)]

    # ⭐ A HYBRID'S COMPONENT IS NOT AN OUTLIER. A genre that completes a
    # ``compose_from`` recipe with a surviving family is rescued so
    # composition can build the hybrid the evidence names together — Katatonia
    # (Dead Air): Discogs lists ``Prog Rock`` + ``Gothic Metal``; the metal
    # family is a minority beside four rock tags, so Gothic Metal was dropped
    # here and Prog Rock + Gothic Metal could never compose Progressive Metal.
    _kept_ids = {c.genre_id for c in kept}
    _rescue: set[str] = set()
    for _entry in (vocab.genres.values() if vocab else ()):
        _recipes = getattr(_entry, "compose_from", None) or ()
        if not _recipes or _entry.id in _kept_ids:
            continue
        _entry_family = (_entry.family or "").casefold()
        for _recipe in _recipes:
            _members = [str(m).strip() for m in _recipe if str(m).strip()]
            if len(_members) < 2:
                continue
            _matched: list[list[Candidate]] = []
            _ok = True
            for _member_id in _members:
                _hits: list[Candidate] = []
                for _cand in candidates:
                    if _cand.manual:
                        continue
                    if _cand.genre_id == _member_id:
                        _hits.append(_cand)
                        continue
                    _cand_entry = vocab.genres.get(_cand.genre_id) if vocab else None
                    if _cand_entry is None:
                        continue
                    if _member_id not in _cand_entry.ancestors(vocab.genres):
                        continue
                    if _entry_family and (
                        (_cand_entry.family or "").casefold() != _entry_family
                    ):
                        continue
                    _hits.append(_cand)
                if not _hits:
                    _ok = False
                    break
                _matched.append(_hits)
            if not _ok:
                continue
            if not any(
                any(c.genre_id in _kept_ids for c in hits) for hits in _matched
            ):
                continue
            for _hits in _matched:
                if any(c.genre_id in _kept_ids for c in _hits):
                    continue
                _best = max(_hits, key=lambda c: float(c.score or 0.0))
                _rescue.add(_best.genre_id)
    if _rescue:
        kept = [
            candidate for candidate in candidates
            if _family_outlier_candidate(candidate)
            or candidate.genre_id in _rescue
        ]
    dropped = [c for c in candidates if c not in kept]
    if dropped:
        if reasons is not None:
            for candidate in dropped:
                reasons.append(
                    _removal(
                        candidate,
                        REASON_FAMILY_OUTLIER,
                        f"family below {settings.family_consensus_min_share:.0%} of the strongest",
                    )
                )
        logger.debug(
            "Genre family outlier removed",
            dropped=[c.display for c in dropped],
            family_scores={k: round(v, 3) for k, v in family_scores.items()},
        )
    return kept


def _marker_genre_ids(vocab: Vocabulary | None = None) -> frozenset[str]:
    """Genre ids whose vocabulary scope says ``slot: "marker"``.

    ⚠️ Takes the CALLER's vocabulary. Re-reading the file here looked equivalent
    but was not: a caller that builds a vocabulary from an override (the resync,
    a test) then had its rules judged against the shipped default, which declares
    no markers at all — so the exemption silently never applied.
    """
    try:
        vocab = vocab or get_vocabulary()
        return frozenset(
            gid for gid, entry in vocab.genres.items() if entry.scope.is_marker
        )
    except Exception:
        return frozenset()


def _marker_limit() -> int | None:
    """How many ``slot: "marker"`` genres may be appended. ``None`` = no cap.

    Read from ``evidence_policy.markers.max_markers``. The block is not part of
    the parsed Vocabulary (the policy numbers live in config), so a missing or
    unreadable value simply means "no cap" rather than "zero markers" — dropping
    every marker would silently lose the Christmas/Soundtrack/Comedy tags the
    playlist builder depends on.
    """
    try:
        from helpers.config_helpers import get_config

        policy = (get_config() or {}).get("genres", {}).get("evidence_policy") or {}
        raw = (policy.get("markers") or {}).get("max_markers")
        return int(raw) if raw is not None else None
    except Exception:
        return None


def _floor_for(settings: SelectionSettings, position: int) -> float:
    """The confidence floor for a 1-based POSITION (clamped to the tuple).

    Shared by :func:`select_genres` and the removal-reporting in
    :func:`trim_to_final`, so the recorded reason always quotes the floor that
    actually applied.
    """
    floors = settings.thresholds
    if not floors:
        return 0.0
    return floors[position] if position < len(floors) else floors[-1]


def _relative_floor_for(settings: SelectionSettings, position: int) -> float:
    """The relative floor for a position (0.0 when the tuple does not cover it)."""
    floors = settings.relative_floors
    return floors[position] if position < len(floors) else 0.0


def select_genres(
    candidates: list[Candidate],
    *,
    settings: SelectionSettings | None = None,
) -> list[Candidate]:
    """Rank and select up to ``max_genres``, each position earning its place.

    THE COUNT IS A MAXIMUM, NOT A TARGET (§12). Each position has to EARN its
    place: a confidence floor plus a relative floor against the leader, so a
    weak artist-only fallback cannot fill a blank slot.

    A manual/locked genre is never subject to the thresholds — an explicit user
    choice outranks the model, which is the point of making it manual. A genre
    rescued by the corroboration gate is exempt for the same practical reason:
    it is the ONLY answer left, so applying the floors would blank the track
    instead of returning the best available reading.

    ``candidates`` should already be ranked and CLEANED (see the pipeline in
    :func:`select_album_or_track_genres`); they are re-sorted here so the
    function is safe to call on its own.
    """
    settings = settings or _settings_from_config(None)

    ranked = _ranked(candidates)

    # ⭐ BARE FAMILY GENRES ARE A FALLBACK — they are considered LAST.
    #
    # 12% of genre slots were generic: Rock, Punk, Electronic, Pop. A root is not
    # merely uninformative, it is the HIGHEST-SCORING tag (Discogs "Rock" and
    # MusicBrainz "rock" corroborate each other and outscore any real subgenre),
    # so it took a slot AND became the yardstick for the relative floor — which
    # then knocked out the subgenre it had just outscored.
    #
    # ⚠️ THIS IS AN ORDERING RULE, NOT A FILTER. A root is never deleted here; it
    # simply cannot take a slot while a specific genre can fill one. Deleting
    # instead broke two pinned decisions: ``Pop`` beside ``Synthpop`` (synthpop is
    # electronic-family, so it cannot replace the pop root) and a lone ``Reggae``
    # beside an unrelated metal genre. A root that is truly redundant against its
    # OWN family is removed by ``remove_generic_parents``, which runs before this
    # and names the reason.
    #
    # Consequence for the relative floor: it is measured against the first genre
    # actually SELECTED, so with this ordering that is the strongest SPECIFIC
    # genre wherever one exists — exactly the yardstick the rule wants.
    if settings.root_fallback_only:
        # ⭐ SAME-FAMILY UNLESS DISABLED, PLUS CROSS-FAMILY ROOT FALLBACK RULE.
        # A root also loses precedence when ANY non-root candidate of a different
        # family can pass the position-1 floor (e.g. Metalcore must not sit
        # beside a Discogs "Rock" root). Keyword causes:
        _families_with_specific = {
            (c.family or c.genre_id)
            for c in ranked
            if c.specificity > 0 and not c.manual
        }
        _floor1 = _floor_for(settings, 0)
        _qualified_other_family_specific = any(
            c.specificity > 0
            and not c.manual
            and not c.root_only
            and float(c.confidence or 0.0) >= _floor1
            for c in ranked
        )

        def _is_deferred_root(c: "Candidate") -> bool:
            if c.specificity != 0 or c.manual:
                return False
            if not settings.root_fallback_same_family_only:
                return True
            if (c.family or c.genre_id) in _families_with_specific:
                return True
            return _qualified_other_family_specific

        _roots = [c for c in ranked if _is_deferred_root(c)]
        _specific = [c for c in ranked if not _is_deferred_root(c)]
        ranked = _specific + _roots

    # A root-only source (Discogs top-level genre) can never fill a slot when
    # any non-root candidate qualifies; it remains available only as a fallback.
    _qualified_non_root = any(
        c.specificity > 0
        and not c.manual
        and not c.root_only
        and float(c.confidence or 0.0) >= _floor_for(settings, 0)
        for c in ranked
    )
    if _qualified_non_root:
        ranked = [c for c in ranked if not c.root_only] or ranked

    # ⭐⭐ WHEN EVERY CANDIDATE IS A METABRAINZ PAIR, THE POSITION-3 CONCESSION
    # MUST NOT EMPTY THE SELECTION.
    #
    # ``metabrainz_pair`` marks a candidate kept by the single-source gate only
    # through the MetaBrainz-pair concession (MusicBrainz + ListenBrainz, both
    # at track level) — and that concession may only fill slot 3, in a NEW
    # family. On a track whose metal evidence is MB+LB only (Discogs naming an
    # unrelated genre), EVERY metal candidate is a pair: none could take slot 1,
    # ``select_genres`` returned NOTHING, and the "never blank" fallback then
    # kept ONE arbitrary best candidate — dropping the specific child of a
    # keep_together pair (reported: Five Finger Death Punch "Lift Me Up" ->
    # Alternative Metal with Nu Metal dropped; 64 nu_metal -> alternative_metal
    # losses in the review's audit, the largest equal-vote pair).
    #
    # When the whole set is pairs there is no stronger candidate the concession
    # is protecting the slots from, so the ordinary floors (and the
    # keep_together relative-floor exemption) decide.
    _pair_only_set = bool(ranked) and all(
        c.metabrainz_pair and not (c.manual or c.rescued or c.composed)
        for c in ranked
    )

    selected: list[Candidate] = []
    for index, candidate in enumerate(ranked):
        if len(selected) >= settings.max_genres:
            break

        if candidate.manual or candidate.rescued or candidate.composed:
            # A COMPOSED hybrid is derived from parents the selection already
            # accepted, so it is not the weak independent genre the floors
            # exist to reject. Scoring it as its weakest parent (by design)
            # otherwise let a strong parent lead the list and knock the hybrid
            # back off it — the fixtures' "progressive_death_metal MISS".
            selected.append(candidate)
            continue

        position = len(selected)
        floor = _floor_for(settings, position)
        if candidate.confidence < floor:
            logger.debug(
                "Genre below the confidence floor — not filling the position",
                genre=candidate.display,
                confidence=round(candidate.confidence, 3),
                floor=floor,
            )
            break

        # ⭐ PER-POSITION EVIDENCE LEVEL — `positions[N].requires_levels_any`.
        #
        # ⚠️ REPORTED: "Hard Rock, Post-Rock and Alt Rock on EVERY TRACK of an
        # album". Artist-level evidence is one tag for the whole act, so when it is
        # allowed to fill slots 2 and 3 it repeats identically on every track of
        # every album. Positions 2+ require TRACK or ALBUM evidence — a fact about
        # the recording or the release — which is what makes a per-track list vary.
        #
        # Position 1 is exempt: ``positions[0].requires_levels_any`` includes
        # "artist", because a track with NO other evidence must still get a genre
        # (see ``artist_only.max_positions``).
        #
        # ⚠️ ``continue``, not ``break``: an artist-only candidate cannot take this
        # slot, but a properly evidenced candidate behind it can.
        required_levels = settings.position_levels.get(position) if settings.position_levels else None
        if required_levels and not candidate.manual:
            if not (candidate.entities & set(required_levels)):
                logger.debug(
                    "Genre lacks the evidence level this position requires",
                    genre=candidate.display,
                    position=position + 1,
                    entities=sorted(candidate.entities),
                    required=sorted(required_levels),
                )
                continue

        # ⭐ POSITION-3 CONCESSION — a MetaBrainz pair may fill the LAST slot.
        #
        # ⚠️ ONLY AT POSITION 3, AND ONLY FOR A NEW FAMILY. The gate let a
        # MetaBrainz-pair candidate through on one source GROUP, which is a weaker
        # claim than the other slots require, so it may not lead the list and may
        # not restate a family positions 1-2 already named. Those two conditions
        # are what keep the concession from becoming a general loosening — and the
        # ordinary confidence and relative floors still apply to it below.
        #
        # ⚠️ ``continue``, NOT ``break``. A pair candidate that cannot take the
        # third slot must not stop a properly corroborated candidate behind it
        # from trying — a ``break`` here would end the loop on its behalf.
        _pair_may_fill_third_slot = False
        if candidate.metabrainz_pair and not _pair_only_set:
            _pair_may_fill_third_slot = bool(
                settings.position3_new_family
                and position == 2
                and (candidate.family or candidate.genre_id) not in {
                    other.family or other.genre_id for other in selected
                }
            )
            if not _pair_may_fill_third_slot:
                continue

        if selected:
            relative = _relative_floor_for(settings, position)
            # ⚠️ The ratio uses RAW SCORES, not confidences. Confidence is
            # clamped at 1.0, so a leader at score 2.85 and a runner-up at 1.38
            # both read 1.0 — comparing those makes every relative floor
            # trivially pass, and comparing the NEXT candidate against a clamped
            # 1.0 makes it artificially harsh. The score ratio is the real
            # "how much weaker is this than the best" question.
            top_score = selected[0].score or 1.0
            if top_score > 0 and (candidate.score / top_score) < relative:
                # ⭐ A CHILD IS NOT WEAKER FOR BEING NAMED LESS OFTEN THAN ITS
                # OWN PARENT.
                #
                # The relative floor asks "is this as well supported as the
                # leader". When the leader IS the candidate's own ancestor the
                # question is malformed: the parent is named more often by
                # construction (MusicBrainz names Alternative Metal, Discogs
                # adds Nu Metal), so the ratio rejects the more specific claim
                # for the very reason it is more specific. A keep_together pair
                # is the collection's statement that both belong on the track
                # (American Head Charge — Can't Stop the Machine lost Nu Metal
                # at 40% of Alternative Metal).
                if _child_of_selected(candidate, selected, settings):
                    logger.debug(
                        "Genre is a child of an already-selected genre — the "
                        "relative floor does not apply",
                        genre=candidate.display,
                    )
                    selected.append(candidate)
                    continue
                logger.debug(
                    "Genre below the relative floor — not filling the position",
                    genre=candidate.display,
                    score=round(candidate.score, 3),
                    relative_floor=relative,
                )
                break

        selected.append(candidate)

    return selected


def _apply_local_fallback(
    pool: list[Candidate],
    *,
    settings: SelectionSettings,
    reasons: list[dict[str, Any]] | None = None,
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Rescue the best local-audio genre when no provider produced one.

    ⭐ WHY THIS EXISTS SEPARATELY FROM THE FLOORS.

    The confidence floors exist to stop weak evidence taking a slot, and a
    low-weight local source should never outvote MusicBrainz. But "weak relative
    to MusicBrainz" is not the same as "worthless": on a track nobody has tagged,
    acoustic analysis is the ONLY evidence there is, and applying the floor left
    it with no genres at all despite the file having been analysed and its result
    stored.

    So this runs only when the normal selection came back EMPTY. It cannot
    displace a provider genre, because there is nothing to displace — that is the
    whole guarantee, and the reason this is not just a lower floor.

    Signals carrying is restricted to ``settings.fallback_source``: a lone
    provider tag is exactly the weak evidence the floors are for, and rescuing it
    would quietly disable them for every under-tagged track in the library.
    """
    if not pool:
        return [], (reasons or [])

    fallback_source = (settings.fallback_source or "essentia").strip().lower()

    eligible = [
        candidate
        for candidate in pool
        if any(
            contribution.source == fallback_source
            for contribution in candidate.contributions
        )
    ]
    if not eligible:
        return [], (reasons or [])

    # Only bands that RESTATE another slot are dropped; the point is to keep the
    # rescue narrow, not to re-run the whole policy stack on one source.
    eligible = [
        candidate
        for candidate in eligible
        if candidate.specificity > 0 or len(eligible) == 1
    ] or eligible

    ranked = _ranked(eligible)
    kept = ranked[: max(1, settings.max_genres)]

    # The normal trim already recorded these as "below the floor" / "outside the
    # limit". Say the real reason instead, so an explanation does not read like a
    # failure for a track that was in fact rescued.
    kept_ids = {c.genre_id for c in kept}
    if reasons is not None:
        reasons[:] = [r for r in reasons if r.get("id") not in kept_ids]

    logger.debug(
        "Genre from local-audio fallback — no provider evidence",
        source=fallback_source,
        genres=[c.display for c in kept],
    )
    return kept, (reasons or [])


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

#: ``(path, mtime_ns, size) -> version``. This used to OPEN AND JSON-PARSE the
#: ~130 KB vocabulary file on EVERY ``select_album_or_track_genres`` call — the
#: selector runs once per track (twice for an album), so a 70k-track genre
#: resync paid ~70k file opens + JSON parses for a diagnostics-only value
#: (~1.7 ms per call in a warm profile). The stat key keeps edits live.
_VOCAB_VERSION_CACHE: dict[tuple[str, int, int], Any] = {}
_VOCAB_VERSION_LOCK = threading.Lock()


def _vocabulary_version(vocab: Vocabulary) -> Any:
    """The taxonomy version from the vocabulary file, or ``None``.

    Best-effort: a version is diagnostics, never a decision input, so an
    unreadable file must not fail a scan. Cached per (path, mtime_ns, size).
    """
    try:
        path = str(getattr(vocab, "source_path", "") or "")
        if not path:
            return None
        stat = os.stat(path)
        cache_key = (path, int(stat.st_mtime_ns), int(stat.st_size))
        with _VOCAB_VERSION_LOCK:
            if cache_key in _VOCAB_VERSION_CACHE:
                return _VOCAB_VERSION_CACHE[cache_key]
        with open(path, encoding="utf-8") as handle:
            version = json.load(handle).get("version")
        with _VOCAB_VERSION_LOCK:
            if len(_VOCAB_VERSION_CACHE) > 16:
                _VOCAB_VERSION_CACHE.clear()
            _VOCAB_VERSION_CACHE[cache_key] = version
        return version
    except Exception:
        return None


def _existing_genre_ids(existing: Any, vocab: Vocabulary) -> set[str]:
    """Canonical ids named by the existing Final Genres (tie-break only)."""
    if isinstance(existing, str):
        tokens = [p.strip() for p in re.split(r"[,;]", existing) if p.strip()]
    elif isinstance(existing, (list, tuple, set)):
        tokens = [str(p).strip() for p in existing if str(p or "").strip()]
    else:
        tokens = []
    ids: set[str] = set()
    for token in tokens:
        try:
            classification = vocab.classify(token)
            if classification.kind == KIND_GENRE and classification.genre_id:
                ids.add(classification.genre_id)
        except Exception:
            continue
    return ids


def _apply_existing_tie_break(
    ranked: list[Candidate], existing_ids: set[str], epsilon: float
) -> list[Candidate]:
    """Prefer the existing answer ONLY on a near-tie (never as evidence).

    A swap happens only when two adjacent candidates are within ``epsilon`` of
    each other: it prevents pointless churn without letting last run's output
    outrank fresh, better-supported evidence.
    """
    if not existing_ids or epsilon <= 0 or len(ranked) < 2:
        return ranked
    out = list(ranked)
    changed = True
    while changed:
        changed = False
        for index in range(len(out) - 1):
            current, nxt = out[index], out[index + 1]
            if (
                nxt.genre_id in existing_ids
                and current.genre_id not in existing_ids
                and abs(float(current.score) - float(nxt.score)) <= epsilon
            ):
                out[index], out[index + 1] = nxt, current
                changed = True
    return out


def rescue_specific_evidence(
    selected: list[Candidate],
    considered: list[Candidate],
    *,
    vocab: Vocabulary,
    settings: SelectionSettings,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Prefer a directly evidenced SPECIFIC genre over its generic ancestor.

    This is the reported hybrid/child loss: Doom Metal survives while Traditional
    Doom Metal is dropped, and Progressive Death Metal is split into Progressive
    Metal + Death Metal. The rescue only fires for a candidate with TRACK or
    ALBUM evidence (artist-only tags cannot introduce a genre), and it replaces
    the generic ancestor(s) with the specific child rather than adding a slot.
    """
    if not settings.prefer_specific_evidence or not selected:
        return selected

    selected_ids = {c.genre_id for c in selected}
    ordered = sorted(
        considered, key=lambda c: (c.specificity, c.score), reverse=True
    )
    for candidate in ordered:
        if candidate.genre_id in selected_ids:
            continue
        if candidate.specificity <= 0 or float(candidate.score or 0) <= 0:
            continue
        if not (
            candidate.has_entity(ENTITY_TRACK) or candidate.has_entity(ENTITY_ALBUM)
        ):
            continue
        covered = [
            chosen for chosen in selected
            if chosen.specificity < candidate.specificity
            and _is_ancestor(chosen.genre_id, candidate.genre_id, vocab)
        ]
        if not covered:
            continue
        # ⚠️ DO NOT BYPASS CORROBORATION. A lone provider tag must not delete a
        # corroborated parent (the reported "pop punk from one source removes
        # punk from two"). A single-group child is rescued when it is at least
        # AS STRONG as the parent it would replace, OR when it is a narrow
        # (specificity ≥ CORROBORATED_ANCESTRY_MIN_SPECIFICITY, or
        # single_source_ok) genre and ANOTHER independent group corroborates
        # the ancestor being replaced.
        _groups = independent_source_groups(candidate.sources)
        if len(_groups) < max(1, int(settings.min_independent_sources)):
            _parent_max = max(float(c.score or 0.0) for c in covered)
            # A single-group child may still replace a broader ancestor when
            # ANOTHER independent group names that ancestor: the narrow genre
            # is the only specific name, and the parent's cross-group support
            # corroborates the same branch. A lone tag with no such support
            # still has to beat the parent on score.
            _entry = vocab.genres.get(candidate.genre_id)
            _corroborated_ancestry = bool(
                _entry is not None
                and (
                    _entry.single_source_ok
                    or _entry.specificity
                    >= CORROBORATED_ANCESTRY_MIN_SPECIFICITY
                )
                and any(
                    independent_source_groups(c.sources) - _groups
                    for c in covered
                )
            )
            if not _corroborated_ancestry and float(candidate.score or 0.0) < _parent_max:
                continue
            _route = (
                "CORROBORATED_ANCESTRY"
                if _corroborated_ancestry
                else "STRONG_SINGLE_GROUP"
            )
        else:
            _route = "MULTI_GROUP"
        candidate.rescue_route = _route
        # Replace EVERY generic component (Progressive Death Metal stands in for
        # Progressive Metal + Death Metal), keeping the list no longer than before.
        covered_ids = {c.genre_id for c in covered}
        selected = [c for c in selected if c.genre_id not in covered_ids]
        selected.append(candidate)
        selected_ids -= covered_ids
        selected_ids.add(candidate.genre_id)
        if reasons is not None:
            reasons.append(
                _removal(
                    covered[0],
                    "REPLACED_BY_SPECIFIC_EVIDENCE",
                    candidate.display,
                )
            )
    # Keep rank order (score, then specificity) so position 1 stays primary.
    return sorted(
        selected, key=lambda c: (c.score, c.specificity), reverse=True
    )


def prefer_direct_specifics(
    selected: list[Candidate],
    considered: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    reasons: list[dict[str, Any]] | None = None,
) -> list[Candidate]:
    """Replace a SYNTHESIZED ancestor with a directly evidenced descendant.

    ⭐ REPORTED: ``pop_rock`` (31 source votes) came out as bare ``rock`` (no
    source named it); the same for ``electronic_rock``, ``celtic`` and
    ``acoustic_rock``. A selected ancestor with NO direct contribution is a
    family-root restoration, not evidence. If a directly evidenced specific
    descendant exists in the considered set, the specific must win.

    A NAMED parent is left alone: where the parent itself has source evidence,
    "which is better supported" is a real question (the reported 7 remaining
    losses). This guard is only about the 109 cases where the parent was never
    named by anything.
    """
    if not selected or not considered:
        return selected
    vocab = vocab or get_vocabulary()
    selected_ids = {c.genre_id for c in selected}
    direct = [
        c for c in considered
        if c.specificity > 0
        and c.contributions
        and c.genre_id not in selected_ids
    ]
    if not direct:
        return selected

    out = list(selected)
    for index, parent in enumerate(list(out)):
        if parent.manual or parent.contributions:
            continue
        candidates = [
            child for child in direct
            if child.specificity > parent.specificity
            and _is_ancestor(parent.genre_id, child.genre_id, vocab)
        ]
        if not candidates:
            continue
        best = max(
            candidates,
            key=lambda c: (float(c.score or 0.0), c.specificity, c.genre_id),
        )
        out[index] = best
        selected_ids.discard(parent.genre_id)
        selected_ids.add(best.genre_id)
        direct.remove(best)
        if reasons is not None:
            reasons.append(
                _removal(parent, "SYNTHETIC_ANCESTOR_REPLACED", best.genre_id)
            )
    return out


def prefer_specific_over_bare_root(
    selected: list[Candidate],
    considered: list[Candidate],
    *,
    vocab: Vocabulary | None = None,
    reasons: list[dict[str, Any]] | None = None,
    max_core: int = 3,
) -> list[Candidate]:
    """When ONLY a specificity-0 root survived, restore the specific it stands for.

    ⭐ REPORTED (Katatonia — *Dead Air*): a live album is not album-pooled, so a
    track's only detailed source can be one Discogs release (``Rock,
    Alternative Rock, Goth Rock, Prog Rock, Gothic Metal``; MusicBrainz says
    only "Live"). The confidence floor can reject every specific and leave
    ONLY the bare ``Rock`` root — which says nothing about the music. A
    directly evidenced specific under a selected root must take the slot.
    """
    if not selected or not considered:
        return selected
    vocab = vocab or get_vocabulary()
    if any(c.specificity > 0 for c in selected):
        return selected
    if any(c.manual for c in selected):
        return selected
    roots = [c for c in selected if c.specificity == 0]
    if not roots:
        return selected
    selected_ids = {c.genre_id for c in selected}

    out = list(selected)
    for root in roots:
        if len(out) > max_core:
            break
        children = [
            c for c in considered
            if c.specificity > 0
            and c.contributions
            and c.genre_id not in selected_ids
            and _is_ancestor(root.genre_id, c.genre_id, vocab)
        ]
        if not children:
            continue
        best = max(
            children,
            key=lambda c: (
                c.specificity,
                float(c.score or 0.0),
                c.confidence,
                c.genre_id,
            ),
        )
        if root in out:
            out.remove(root)
        out.append(best)
        selected_ids.add(best.genre_id)
        if reasons is not None:
            reasons.append(
                _removal(root, "BARE_ROOT_REPLACED_BY_SPECIFIC", best.genre_id)
            )
    return out


def _independent_source_groups(candidate: Candidate) -> int:
    """Distinct providers that named a candidate (``source`` names, no entity).

    Counts raw providers (MusicBrainz and ListenBrainz each count) — the same
    unit the dry run's specific-loss audit uses ("child[musicbrainz:…,
    listenbrainz:…]"). Two providers naming a genre is enough support for it to
    survive the album-majority gate.
    """
    groups: set[str] = set()
    for raw in (candidate.sources or ()):
        key = str(raw or "").strip().lower().split("@", 1)[0]
        if key:
            groups.add(key)
    return len(groups)


def enforce_album_family_majority(
    selected: list[Candidate],
    considered: list[Candidate],
    *,
    album_family_majority: Mapping[str, float] | None,
    reasons: list[dict[str, Any]],
    max_core: int,
) -> list[Candidate]:
    """GENERAL SAFEGUARD: a minority family must not dominate a majority album.

    ``apply_metal_over_rock_policy`` arbitrates metal against rock only. The
    album-first model resolves ONE genre set for every track, so any family can
    be displaced: the confirmed Bad Religion / Misfits case is a PUNK album whose
    tracks all say punk, pushed to a metal reading by one provider's "Hardcore".

    When ``album_family_majority`` names a family that a MAJORITY (>50%) of the
    album's tracks favour, that family must lead the selected set. If another
    family outnumbers it, the best unslected candidates of the majority family
    are restored and the weakest minority genres are dropped until it leads and
    the core cap holds. With no majority family — or no map at all — this is a
    no-op, so every existing caller is unaffected.
    """
    if not album_family_majority:
        return selected

    majority, best = "", 0.0
    for fam, share in album_family_majority.items():
        try:
            share = float(share)
        except (TypeError, ValueError):
            continue
        if share > 0.5 and share > best:
            best, majority = share, fam
    if not majority:
        return selected

    def _family(candidate: Candidate) -> str:
        return candidate.family or ""

    def _support(candidate: Candidate) -> int:
        """Independent provider voices behind a candidate for this gate.

        A CROSS-FAMILY hybrid (Hip-Hop + Funk Metal -> Rap Metal, Hardcore Punk
        + Thrash Metal -> Crossover Thrash) inherits its sources from evidence
        for its PARENTS — no provider named the hybrid — so it cannot stand in
        as corroborated evidence for its own family.
        """
        if getattr(candidate, "cross_family_composed", False):
            return 1
        return _independent_source_groups(candidate)

    # The majority family's own best support: a minority reading is only a
    # WEAK outsider when the majority is better corroborated than it is.
    majority_support = max(
        (
            _support(c)
            for c in [*selected, *considered]
            if _family(c) == majority
        ),
        default=0,
    )

    def _counts(items: list[Candidate]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in items:
            counts[_family(item)] = counts.get(_family(item), 0) + 1
        return counts

    def _others(counts: dict[str, int]) -> int:
        return max((n for f, n in counts.items() if f != majority), default=0)

    if _counts(selected).get(majority, 0) > _others(_counts(selected)):
        return selected

    chosen = {c.genre_id for c in selected}
    restore = [
        c for c in considered
        if _family(c) == majority and c.genre_id not in chosen
    ]
    # ⭐ DIRECT EVIDENCE FIRST. A majority-family restoration must not hand the
    # slot to a synthesized family root when a source-named specific of the same
    # family is available (the 109 "pop_rock -> rock" cases).
    restore.sort(
        key=lambda c: (
            bool(c.contributions),
            float(c.score or 0.0),
            c.confidence,
        ),
        reverse=True,
    )

    out = list(selected)
    need = _others(_counts(out)) - _counts(out).get(majority, 0) + 1
    _restored = restore[:max(0, need)]
    for candidate in _restored:
        out.append(candidate)
    # A restored genre is no longer "removed"; drop the stale reason so the
    # diagnostics do not claim it was both restored and dropped.
    _restored_ids = {c.genre_id for c in _restored}
    if _restored_ids:
        reasons[:] = [r for r in reasons if r.get("id") not in _restored_ids]

    while True:
        counts = _counts(out)
        if counts.get(majority, 0) > _others(counts) and len(out) <= max_core:
            break
        # ⭐ ONLY WEAK MINORITY GENRES ARE DROPPED. The gate exists to stop a
        # weakly supported outsider from displacing the album's family; it must
        # not delete a minority-family genre that 2+ independent providers name
        # (Nu Metal / Alternative Metal on Three Days Grace, EBM + Industrial
        # Metal on KMFDM, Viking Metal on Korpiklaani — all corroborated, all
        # stripped when this drop was unconditional).
        #
        # ⭐ AND THE MAJORITY MUST BE BETTER CORROBORATED THAN THE MINORITY.
        # One provider's release list can name several families at once (Discogs
        # "Rock; Blues; Folk; World" on Paul Kelly): the majority family only
        # "wins" on tag-position decay, so stripping its co-equal single-source
        # siblings deletes the provider's own multi-family reading. Only a
        # minority with LESS independent support than the majority is a weak
        # outsider. A cross-family composed hybrid has no provider naming it at
        # all, so it is always droppable.
        def _weak_minority(candidate: Candidate) -> bool:
            support = _support(candidate)
            if getattr(candidate, "cross_family_composed", False):
                return True
            return support < 2 and support < majority_support

        minority = [
            (i, c) for i, c in enumerate(out)
            if _family(c) != majority
            and not c.manual
            and _weak_minority(c)
        ]
        if not minority:
            break
        index, weakest = min(minority, key=lambda ic: float(ic[1].score or 0.0))
        out.pop(index)
        reasons.append(_removal(weakest, "ALBUM_FAMILY_MAJORITY", majority))

    # ⭐ TWO FAMILIES IS A MIX; THREE IS A BLEND. The approval gate rejects a
    # core spanning 3+ families outright (``multi_family_blend`` — "a
    # multi-family blend is not a genre answer"), so the selector must not hand
    # it one: shed the weakest minority-family genre until at most two families
    # remain (Paul Kelly — Rock; Blues; Folk becomes Rock; Blues, the blues/rock
    # mix the album actually is).
    _max_families = 2
    while len({_family(c) for c in out if _family(c)}) > _max_families:
        minority = [
            (i, c) for i, c in enumerate(out)
            if _family(c) != majority and not c.manual
        ]
        if not minority:
            break
        index, weakest = min(minority, key=lambda ic: float(ic[1].score or 0.0))
        out.pop(index)
        reasons.append(
            _removal(weakest, "ALBUM_FAMILY_MAJORITY", f"more than {_max_families} families")
        )

    return out


def select_album_or_track_genres(
    source_map: dict[str, Any],
    *,
    max_genres: int | None = None,
    settings: SelectionSettings | None = None,
    vocab: Vocabulary | None = None,
    album_title: str = "",
    track_title: str = "",
    release_types: Iterable[str] = (),
    existing_genres: Any = None,
    album_family_majority: Mapping[str, float] | None = None,
    artist_profile: Mapping[str, Any] | None = None,
    mood: Any = None,
    mood_source: str = "",
) -> dict[str, Any]:
    """The whole pipeline. Returns the selection plus what was set aside.

    ``{"genres": [display…], "candidates": [...], "moved": {...},
       "removed": [...], "engine": "v2", "algorithm_version": "2.1"}``

    ⭐ ``album_title`` / ``track_title`` / ``release_types`` are required for a
    genre's ``scope`` to mean anything: ``confirm_album_title_patterns`` matches
    the album, and ``confirm_release_types`` needs the release-group type. They
    were not parameters before, so those rules could not fire from any caller.

    ``candidates`` is the FULL ranked, post-condensation set — each entry marked
    ``selected`` — so a genre that did not make the cut can still be explained.
    Each carries its score, confidence, sources, entity levels and raw evidence:
    the report's §15 provenance, so a result is accountable rather than a bare
    list of words.

    ⭐ THE ORDER BELOW IS THE REQUIREMENT, not an implementation detail:

    1. rank, then reject weak family OUTLIERS — evidence is validated first;
    2. drop uncorroborated genres (the SINGLE-SOURCE gate);
    3. take a POOL of the best candidates;
    4. apply the metal-over-rock COLLECTION POLICY;
    5. remove redundant generic parents and ancestors;
    6. trim the cleaned pool to the final count.

    Reversing 1 and 4 would let an isolated bad metal tag delete a
    well-supported rock cluster. Reversing 2 and 5 lets an uncorroborated child
    delete its corroborated parent before being dropped itself, leaving neither
    (The Offspring "Want You Bad": Punk gone because of a MusicBrainz-only
    Pop Punk that the gate then removed). Reversing 5 and 6 would let the trim
    decide which genre "wins" a redundancy conflict, so a redundant parent could
    survive by outscoring its own child.
    """
    settings = settings or _settings_from_config(None)
    if max_genres is not None:
        # ``max_genres`` is the FINAL cardinality; the pool scales with it so a
        # caller asking for one genre still has alternatives to clean up from.
        settings = SelectionSettings(
            **{**settings.__dict__, "max_genres": max(1, int(max_genres))}
        )
    # ⭐ THE HARD CORE-GENRE CEILING. A caller may ask for more, but the
    # candidate_clamp policy owns the maximum number of CORE genres; markers are
    # appended separately and do not count.
    if settings.final_core_genres:
        settings = SelectionSettings(
            **{
                **settings.__dict__,
                "max_genres": min(settings.max_genres, settings.final_core_genres),
            }
        )

    vocab = vocab or get_vocabulary()
    removed: list[dict[str, Any]] = []

    # ── 1. Evidence first ────────────────────────────────────────────────
    candidates, moved = collect_candidates(
        source_map,
        vocab=vocab,
        settings=settings,
        album_title=album_title,
        track_title=track_title,
        release_types=release_types,
        existing_genres=existing_genres,
    )
    if any(c.specificity > 0 and not c.root_only and c.genre_id not in _marker_genre_ids(vocab) for c in candidates):
        _kept_candidates = []
        for _cand in candidates:
            if _cand.root_only:
                removed.append(_removal(_cand, REASON_ROOT_FALLBACK_ONLY))
            else:
                _kept_candidates.append(_cand)
        candidates = _kept_candidates
    score_candidates(candidates, settings=settings)
    # ⭐ PARENT EVIDENCE SUPPORTS THE CHILD (asymmetric). Applied BEFORE the
    # canonical clamp so compatible support can carry a specific child past the
    # cut; the child never boosts its parent.
    apply_parent_support(candidates, vocab=vocab, settings=settings)
    # ⭐ CLAMP AFTER CLASSIFICATION, RETAIN BY SCORE. A polluted pool (an
    # aggregated compilation blend, a chart list) is trimmed to the best-scoring
    # canonical genres NOW, so nothing below the cut can win a slot later.
    if len(candidates) > settings.canonical_genres_total:
        candidates = sorted(
            candidates, key=lambda c: (c.manual, c.score), reverse=True
        )[: settings.canonical_genres_total]
    ranked = rank_and_condense(candidates, vocab=vocab, settings=settings)
    ranked = remove_family_outliers(
        ranked, settings=settings, reasons=removed, vocab=vocab
    )
    # ⭐ EXISTING OUTPUT IS NOT EVIDENCE. It may only settle a near-tie, so a
    # rebuild does not churn a genre every run without changing the answer.
    if existing_genres:
        existing_ids = _existing_genre_ids(existing_genres, vocab)
        ranked = _apply_existing_tie_break(
            ranked, existing_ids, settings.existing_tie_break_epsilon
        )

    # The post-outlier set is what the result can EXPLAIN; the gate below narrows
    # what may be SELECTED but must not erase a candidate from the provenance.
    considered = ranked

    # ── 2. Corroboration ─────────────────────────────────────────────────
    # ⭐ BEFORE the collection policy, condensation and the pool slice. A lone
    # tag must not delete a corroborated ancestor (see the ordering note in
    # ``require_source_corroboration``) and must not consume one of the pool's
    # alternatives either.
    ranked = require_source_corroboration(ranked, settings=settings, reasons=removed, vocab=vocab)
    #: Candidates that CLEARED the corroboration gate. ``considered`` keeps the
    #: pre-gate set for provenance/diagnostics, but a later rescue rule may only
    #: restore a genre that lost on a floor — NEVER one this gate rejected
    #: (a lone-provider child must not take its corroborated parent's slot).
    corroborated = list(ranked)

    # ── 3. The pool: more candidates than the final count, so the policy has
    # something to promote when it removes a genre.
    pool_size = max(settings.selection_pool, settings.max_genres)
    pool = ranked[:pool_size]
    overflow = ranked[pool_size:]

    # ⭐ COMPONENT COMPOSITION — AFTER CORROBORATION AND THE POOL SLICE.
    #
    # A declared hybrid (Progressive Death Metal = Death Metal + Progressive
    # Metal) is never named by a provider, so no source can evidence it. It must
    # be derived from its components — but only from components that SURVIVED the
    # corroboration gate and made the pool. Running this earlier (before the
    # gate) let an uncorroborated parent synthesize a child that looked
    # corroborated, and the child then lost the relative floor to its own
    # stronger parent, which is why the fixtures still composed to the
    # components. Composing here means the parents are already the answer's
    # reading; the hybrid refines it.
    _composed_before = {c.genre_id for c in pool}
    pool = compose_component_genres(pool, vocab=vocab, settings=settings)
    _composed_new = [c for c in pool if c.genre_id not in _composed_before]
    if _composed_new:
        # Keep the provenance complete: ``considered`` was snapshotted before
        # the gate, so the derived candidates must be appended to it.
        _considered_ids = {c.genre_id for c in considered}
        considered = list(considered) + [
            c for c in _composed_new if c.genre_id not in _considered_ids
        ]
        _corroborated_ids = {c.genre_id for c in corroborated}
        corroborated = list(corroborated) + [
            c for c in _composed_new if c.genre_id not in _corroborated_ids
        ]

    # ── 4. Collection policy ─────────────────────────────────────────────
    pool, policy_removed = apply_metal_over_rock_policy(
        pool, settings=settings, album_family_majority=album_family_majority
    )
    removed.extend(policy_removed)

    # ⭐ Artist-only evidence may CONFIRM a family, never INTRODUCE one. Runs after
    # the family arbitration (which needs the full evidence set) and before
    # condensation, so a family that only the artist's tags named cannot survive
    # by outliving the genres that contradicted it.
    pool = filter_artist_only_families(
        pool, settings=settings, reasons=removed
    )

    # ⭐ BARE FAMILY GENRES ARE A FALLBACK: they are ordered AFTER every specific
    # genre inside ``select_genres``, so they cannot set the relative floor or take
    # a slot a real subgenre could fill. Not a filter — see ``apply_root_fallback``.

    # ── 5. Redundancy ────────────────────────────────────────────────────
    _pre_condense_pool = list(pool)
    pool = _condense_pool(
        pool, vocab=vocab, settings=settings, reasons=removed
    )

    # ⭐ ``slot: "marker"`` genres never consume a Maximum Genres slot.
    #
    # Split them out BEFORE the trim, not after: a marker that competed in
    # ``trim_to_final`` would occupy one of the four slots and silently displace
    # a musical genre, which is the opposite of "never takes a slot". They have
    # already passed their own scope in ``collect_candidates`` (so a soundtrack
    # marker without a confirming release type is gone), so what survives here is
    # appendable as-is.
    from services.enrichment.genre_scope import split_markers

    _pool_musical, _pool_markers = split_markers(
        [c.display for c in pool], vocab,
        max_markers=(
            settings.marker_limit
            if settings.marker_limit is not None
            else _marker_limit()
        ),
    )
    _marker_displays = set(_pool_markers)
    if _pool_markers:
        pool = [c for c in pool if c.display not in _marker_displays]
        overflow = [c for c in overflow if c.display not in _marker_displays]

    # ── 6. Final cardinality ─────────────────────────────────────────────
    selected, trim_removed = trim_to_final(pool, settings=settings)

    # ⭐ THE VOCABULARY'S OWN REDUNDANCY LISTS, applied to the SELECTED set.
    #
    # After the slots, deliberately: "heavy metal" and "nu metal" both holding a
    # slot is a redundancy the slot logic cannot see (neither is the other's
    # ancestor), and dropping one BEFORE selection would hand its slot to whatever
    # ranked next instead of simply returning a shorter, honest list.
    _before_redundancy = len(selected)
    selected = apply_declared_redundancy(
        selected, vocab=vocab, settings=settings, reasons=trim_removed
    )
    if len(selected) != _before_redundancy:
        logger.debug(
            "Declared redundancy shortened the final set",
            before=_before_redundancy, after=len(selected),
        )
        selected = _refill_after_declared_redundancy(
            selected,
            pool,
            vocab=vocab,
            settings=settings,
            reasons=trim_removed,
        )

    # ⭐ SPECIFIC-EVIDENCE RESCUE. A directly evidenced child must not lose to
    # its generic parent (Traditional Doom Metal vs Doom Metal), and a hybrid
    # must not be split into its components (Progressive Death Metal).
    if settings.prefer_specific_evidence:
        selected = rescue_specific_evidence(
            selected, considered, vocab=vocab, settings=settings, reasons=trim_removed
        )

    # ⭐⭐ KEEP THE PARENT IF CONDENSING WOULD EMPTY THE SLOT.
    #
    # ⚠️ THIS IS A BUG IN THE DESIGN, not a preference. On The Trooper, Heavy Metal
    # (score 1.68) is condensed into a narrower genre that scores 0.59 on one
    # source. That narrower genre then fails the 0.60 floor for position 1, so the
    # track comes out with NO genre — despite having started with a well-supported
    # one. Condensation is a refinement; it must not be able to destroy the
    # reading it refined.
    #
    # The rescue re-selects from the pool as it was BEFORE condensation. Only the
    # redundancy stage is undone: the corroboration gate, the collection policy and
    # the root fallback have all already had their say.
    if not selected and settings.restore_parent_if_empty and _pre_condense_pool:
        # ⚠️ THE RESTORE POOL IS PRE-SPLIT, SO IT STILL CONTAINS THE MARKERS.
        #
        # ``_pre_condense_pool`` is snapshotted BEFORE ``split_markers`` runs, so
        # restoring from it verbatim puts a marker back into the SLOT pool — and
        # a marker has already been appended to ``_pool_markers`` further down.
        # The two copies canonicalise to the same display, so a Christmas track
        # came out as ``['Christmas', 'Christmas']``. Remove them here; the
        # markers are still appended once, from ``_pool_markers``.
        _restore_pool = _pre_condense_pool
        if _marker_displays:
            _restore_pool = [
                c for c in _restore_pool
                if c.display not in _marker_displays
            ]
        _restored, _restored_removed = trim_to_final(
            _restore_pool, settings=settings
        )
        if _restored:
            logger.debug(
                "Genre selection restored after condensing emptied it",
                restored=[c.display for c in _restored],
                condensed=[c.display for c in pool],
            )
            # The condense-stage reasons describe a pool that is no longer the
            # answer, so they are replaced by the record of what the restore
            # actually did.
            removed = [
                r for r in removed
                if r.get("reason") != REASON_REDUNDANT_GENERIC_PARENT
            ]
            selected = _restored
            trim_removed = _restored_removed

    # ── 5b. Local-audio fallback ─────────────────────────────────────────
    # ⭐ ONLY WHEN NOTHING ELSE PRODUCED A GENRE.
    #
    # A local analysis source (Essentia) carries a deliberately low weight, so
    # its confidence cannot clear the first-slot floor. That is right while
    # provider evidence exists — it keeps acoustic guesses from outvoting
    # MusicBrainz — but it means a track with ONLY that evidence ended up with
    # no genres at all, having been scanned and stored.
    #
    # This runs AFTER the trim, so it can never displace a provider-derived
    # genre: if the trim selected anything, the fallback does not act.
    if not selected and settings.essentia_fallback:
        selected, trim_removed = _apply_local_fallback(
            pool, settings=settings, reasons=trim_removed
        )

    removed.extend(trim_removed)

    # ── 5c. Album family majority (general safeguard) ────────────────────
    # ⭐ ONLY when the caller is resolving an ALBUM's pooled evidence and has
    # told us which family a majority of its tracks favour.
    selected = enforce_album_family_majority(
        selected,
        considered,
        album_family_majority=album_family_majority,
        reasons=removed,
        max_core=settings.final_core_genres,
    )

    # ⭐ A NAMED SPECIFIC MUST NOT LOSE TO AN UNNAMED FAMILY ROOT. The family
    # majority can restore a synthesized root after the slots were decided; a
    # directly evidenced descendant in ``considered`` takes that slot instead.
    selected = prefer_direct_specifics(
        selected, considered, vocab=vocab, reasons=removed
    )
    # Restoring the specific can leave its now-redundant ancestor selected too.
    selected = remove_redundant_ancestors(
        selected, vocab=vocab, settings=settings, reasons=removed
    )
    # ⭐ Removing that ancestor can drop the majority family back into a tie
    # (a punk-majority album left with Hardcore Punk + Heavy Metal: the guard
    # held 2-1 only because the redundant Punk root was still counted). Re-assert
    # the lead, but DO NOT re-add a candidate redundancy just dropped — pass no
    # restore pool so the guard only sheds minority-family slots.
    if album_family_majority:
        selected = enforce_album_family_majority(
            selected,
            [],
            album_family_majority=album_family_majority,
            reasons=removed,
            max_core=settings.final_core_genres,
        )

    # ⭐ A BARE FAMILY ROOT MUST NOT STAND IN FOR A NAMED SPECIFIC. The
    # confidence floor can reject every specific under the root (single-source
    # Discogs detail on a live album) and leave only the root selected. Only a
    # specific that CLEARED the corroboration gate is eligible — a lone-provider
    # child the gate rejected must not be resurrected this way.
    selected = prefer_specific_over_bare_root(
        selected,
        corroborated,
        vocab=vocab,
        reasons=removed,
        max_core=settings.final_core_genres,
    )
    selected = remove_redundant_ancestors(
        selected, vocab=vocab, settings=settings, reasons=removed
    )

    # ── 5d. Artist profile guard ────────────────────────────────────────
    try:
        from services.enrichment.genre_finalise import _entry_root_id
        from services.enrichment.genre_gates import independent_source_groups

        _guard_cfg = (
            ((getattr(vocab, "evidence_policy", {}) or {}).get("collection_policy") or {})
            .get("artist_profile_guard")
            or {}
        )
        _guard_enabled = _guard_cfg.get("enabled", True)
        if isinstance(_guard_enabled, str):
            _guard_enabled = _guard_enabled.strip().casefold() in ("1", "true", "yes", "on")
        _profile = dict(artist_profile or {})
        _total_tracks = int(_profile.get("total_tracks") or 0)
        _min_tracks = int(_guard_cfg.get("min_artist_tracks", 15) or 15)
        _min_share = float(_guard_cfg.get("min_share", 0.05) or 0.05)
        _action = str(_guard_cfg.get("action") or "require_track_level_2_groups")
        _dominant_root = str(_profile.get("dominant_root") or "")
        if (
            _guard_enabled
            and _profile
            and _total_tracks >= _min_tracks
            and _dominant_root
            and not any(c.manual for c in selected)
        ):
            _shares = _profile.get("root_shares") or {}
            _kept: list[Candidate] = []
            _changed = False
            for _cand in selected:
                _entry = vocab.genres.get(_cand.genre_id)
                _root = _entry_root_id(_entry, vocab)
                _share = float(_shares.get(_root, 0.0) or 0.0)
                if _root and _root != _dominant_root and _share < _min_share:
                    _track_ok = bool(
                        _cand.has_entity(ENTITY_TRACK)
                        and len(independent_source_groups(_cand.sources)) >= 2
                    )
                    if _action == "drop" or not _track_ok:
                        removed.append(
                            _removal(
                                _cand,
                                "ARTIST_PROFILE_FAMILY_OUTLIER",
                                _dominant_root,
                            )
                        )
                        _changed = True
                        continue
                _kept.append(_cand)
            selected = _kept
            if _changed:
                for _gid in _profile.get("dominant_genres") or []:
                    if len(selected) >= settings.max_genres:
                        break
                    if _gid in {c.genre_id for c in selected}:
                        continue
                    _entry = vocab.genres.get(_gid)
                    if _entry is None or _entry.scope.is_marker:
                        continue
                    _existing = next(
                        (c for c in considered if c.genre_id == _gid), None
                    )
                    if _existing is not None:
                        selected.append(_existing)
                    else:
                        selected.append(
                            Candidate(
                                genre_id=_entry.id,
                                display=_entry.display,
                                family=_entry.family or _entry.family_of(vocab.genres),
                                specificity=_entry.specificity,
                                score=1.0,
                                confidence=1.0,
                                entities={ENTITY_TRACK},
                                rescued=True,
                            )
                        )
                    break
    except Exception:
        logger.debug("Artist profile guard failed", exc_info=True)

    # ⭐ NEVER BLANK A TRACK. The confidence floors and metal/rock policy can
    # each be right on their own and still empty the set together (e.g. Rock
    # suppressed by a low-confidence Heavy Metal, then Heavy Metal dropped by
    # the floor). Keep the best surviving candidate instead of writing no
    # genre at all.
    if not selected:
        _marker_ids = _marker_genre_ids(vocab)

        def _eligible_for_never_blank(candidate: "Candidate") -> bool:
            if candidate.manual:
                return True
            if not (
                candidate.has_entity(ENTITY_TRACK)
                or candidate.has_entity(ENTITY_ALBUM)
            ):
                return False
            for contribution in candidate.contributions:
                source = str(contribution.source or "").strip()
                if not source or source.startswith("parent:"):
                    continue
                if source in {"navidrome", "lastfm", "essentia", "context", "library"}:
                    continue
                try:
                    weight = float(settings.source_weights.get(source, 0.10) or 0.0)
                except (TypeError, ValueError):
                    weight = 0.0
                if weight > 0:
                    return True
            return False

        _fallback_pool = [
            c for c in pool
            if c.genre_id not in _marker_ids and _eligible_for_never_blank(c)
        ]
        if not _fallback_pool:
            _fallback_pool = [
                c for c in _pre_condense_pool
                if c.genre_id not in _marker_ids and _eligible_for_never_blank(c)
            ]
        if not _fallback_pool:
            _fallback_pool = [
                c for c in considered
                if c.genre_id not in _marker_ids and _eligible_for_never_blank(c)
            ]
        if _fallback_pool:
            best = max(
                _fallback_pool,
                key=lambda c: (
                    bool(c.manual),
                    float(c.confidence or 0.0),
                    float(c.score or 0.0),
                    int(c.specificity or 0),
                ),
            )
            best.rescued = True
            selected = [best]
            removed = [r for r in removed if r.get("id") != best.genre_id]
            trim_removed = [r for r in trim_removed if r.get("id") != best.genre_id]
            logger.debug(
                "Genre selection kept best candidate after floors emptied it",
                genre=best.display,
                confidence=round(float(best.confidence or 0.0), 3),
            )

    # ⭐ ESSENTIA MOOD AS A LAST-RESORT FAMILY TIE-BREAK (never a genre source).
    #
    # Only an audio-derived mood (``mood_source == "essentia"``) counts, and it
    # only swaps ONE near-tied candidate (~5% score gap) toward the family the
    # mood supports — see ``services/enrichment/mood_prior.py``. A clear
    # provider verdict is never overridden, and moods never become genres.
    if mood:
        try:
            from services.enrichment.mood_prior import apply_mood_family_tiebreak

            selected = apply_mood_family_tiebreak(
                selected,
                considered,
                mood=mood,
                mood_source=mood_source,
                reasons=removed,
            )
        except Exception:
            logger.debug("Mood family tie-break failed", exc_info=True)

    # Musical genres first, markers last — the contract the playlist builder
    # reads. ``_pool_markers`` was split out before the trim.
    #
    # ⚠️ ``selected`` KEEPS RANK ORDER ON PURPOSE, because position 1 is the
    # primary genre and must stay first. Only TIES are alphabetical (see
    # ``_rank_key``); re-sorting the whole list here would lose the ranking.
    _selected_displays = [c.display for c in selected]
    selected_display_order = _selected_displays + _pool_markers
    _markers = _pool_markers

    winners = {c.genre_id for c in selected}
    # Candidates outside the pool are still explained rather than discarded.
    for candidate in overflow:
        if candidate.genre_id in winners:
            continue
        removed.append(
            _removal(
                candidate,
                REASON_OUTSIDE_FINAL_LIMIT,
                f"pool of {pool_size}",
            )
        )

    return {
        "engine": "v2",
        "algorithm_version": "2.1",
        "taxonomy_version": _vocabulary_version(vocab),
        "genres": selected_display_order,
        "markers": _markers,
        "candidates": [
            {**c.to_dict(), "selected": c.genre_id in winners} for c in considered
        ],
        "removed": removed,
        "moved": {kind: values for kind, values in moved.items() if values},
    }

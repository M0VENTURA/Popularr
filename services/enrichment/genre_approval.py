"""Approval classes for a proposed genre change.

Not every rewrite is equal. A well-supported, same-family refinement can be
applied automatically; a dominant-family change or a wholesale rewrite deserves
a human look; and some shapes are never acceptable as a "recommendation" at all
(generic *Alternative*, a mood in a genre slot, a stale multi-value blend).

The classes are advisory metadata attached to every proposed change, and the
resync applies the safe ones by default while holding the rest.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

AUTO_APPLY = "auto_apply"
HIGH_CONFIDENCE = "high_confidence"
REVIEW_REQUIRED = "review_required"
AUTO_REJECT = "auto_reject"

#: Performance/edition markers never count as core genres.
_MARKERS: frozenset[str] = frozenset({
    "cover", "live", "acoustic", "unplugged", "remix", "remixed",
    "remaster", "remastered", "instrumental",
    # Seasonal markers describe the album/occasion, not a core music genre.
    "christmas", "holiday", "xmas", "x-mas", "noel", "yule", "yuletide",
    "advent", "hanukkah", "chanukah",
})

#: A stored list longer than this is a stale album-level blend, not a proposal.
_STALE_CORE_LIMIT = 8


def _tokens(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        parts = [str(v or "") for v in value]
    else:
        parts = re.split(r"[,;]", str(value or ""))
    return [p.strip() for p in parts if p.strip()]


def _is_marker(token: str) -> bool:
    return token.strip().casefold() in _MARKERS


def _core(tokens: Iterable[str]) -> list[str]:
    return [t for t in tokens if not _is_marker(t)]


def _family(tokens: list[str]) -> str:
    if not tokens:
        return ""
    try:
        from services.playlists.main_genres import classify_main_genre

        return str((classify_main_genre(tokens) or {}).get("id") or "")
    except Exception:
        return ""


def _families(tokens: list[str]) -> set[str]:
    """Every DISTINCT main family the tokens land in, one at a time.

    ``_family`` collapses a whole list onto its single dominant family, which
    hides the reported shape: "Black Metal, Chiptune, Conscious Hip-Hop" reports
    ``metal`` and looks like a coherent answer. Classifying each token separately
    exposes the three unrelated branches it actually spans.
    """
    out: set[str] = set()
    for token in tokens:
        one = _family([token])
        if one:
            out.add(one)
    return out


def _is_mood(token: str) -> bool:
    try:
        from services.enrichment.genre_vocabulary import KIND_MOOD, get_vocabulary

        return get_vocabulary().classify(token).kind == KIND_MOOD
    except Exception:
        return False


def _is_generic_alternative(token: str) -> bool:
    # A bare "Alternative" token is a generic placeholder, never a genre answer.
    # (The old vocabulary branch read a non-existent ``genre_id`` attribute and
    # always fell through to this same literal test.)
    return token.strip().casefold() == "alternative"


def _drops_specific_to_ancestor(before_core: list[str], after_core: list[str]) -> bool:
    """True when a named specific genre (specificity >= 2) is lost to an ancestor.

    ⭐ WHY THIS IS A REVIEW CASE, NOT A SAFE CHANGE.

    The dominant-family check only compares FAMILIES, so a child→parent
    demotion inside one family looked like an ordinary change and was
    auto-applied. The album-first dry run reported 1,573 demotions inside
    auto_apply (e.g. ``Industrial Metal -> Industrial``, ``Pop Rock -> Rock``,
    ``Glam Metal -> Hard Rock``, ``Indie Rock -> Alternative Rock``): the
    proposal drops information (a specific genre becomes its broader ancestor)
    and the evidence that drove it is only that the parent was named by more
    sources. Hold those for review instead of silently flattening them.
    """
    if not before_core or not after_core:
        return False
    try:
        from services.enrichment.genre_vocabulary import (
            KIND_GENRE,
            get_vocabulary,
        )

        vocab = get_vocabulary()
    except Exception:
        return False

    def _ids(tokens: list[str]) -> set[str]:
        out: set[str] = set()
        for token in tokens:
            try:
                classification = vocab.classify(token)
            except Exception:
                continue
            if classification.kind == KIND_GENRE and classification.canonical:
                out.add(str(classification.canonical))
        return out

    after_ids = _ids(after_core)
    if not after_ids:
        return False
    for token in before_core:
        try:
            classification = vocab.classify(token)
        except Exception:
            continue
        if classification.kind != KIND_GENRE or not classification.canonical:
            continue
        genre_id = str(classification.canonical)
        if genre_id in after_ids:
            continue
        entry = vocab.genres.get(genre_id)
        if entry is None or int(entry.specificity or 0) < 2:
            continue
        try:
            ancestors = set(entry.ancestors(vocab.genres))
        except Exception:
            continue
        if ancestors & after_ids:
            return True
    return False


def family_corroboration(
    after: Any,
    provenance: dict[str, Any] | None,
) -> set[str]:
    """Independent source GROUPS that DIRECTLY name a genre of *after*'s family.

    ⭐ THE FAMILY-TRANSITION SAFEGUARD'S EVIDENCE.

    A dominant-family change (Metal -> Rock, Punk -> Rock) was previously held
    for review unconditionally, with no way to tell a corroborated move from a
    single provider's drift. This collects the voices behind the NEW family:

    * only a provider value whose canonical genre lands in the same family as
      the AFTER tokens counts — a vague "Rock" tag does not corroborate
      "Progressive Rock" specifically, but it does corroborate the ROCK family;
    * ``independent_source_groups`` collapses MusicBrainz + ListenBrainz into
      ONE group (``metabrainz``), so a MetaBrainz pair is one voice, not two.
    """
    try:
        from services.enrichment.genre_gates import independent_source_groups
        from services.enrichment.genre_vocabulary import KIND_GENRE, get_vocabulary
    except Exception:
        return set()
    after_core = _core(_tokens(after))
    if not after_core or not provenance:
        return set()
    target_families = _families(after_core)
    if not target_families:
        return set()
    try:
        vocab = get_vocabulary()
    except Exception:
        return set()

    groups: set[str] = set()
    for source, values in (provenance or {}).items():
        if isinstance(values, str):
            values = [values]
        for value in values or []:
            try:
                classification = vocab.classify(str(value))
            except Exception:
                continue
            if classification.kind != KIND_GENRE or not classification.canonical:
                continue
            if _family([str(value)]) in target_families:
                groups.update(independent_source_groups([source]))
                break
    return groups


def classify_genre_change(
    before: Any,
    after: Any,
    *,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify a proposed ``before -> after`` genre change.

    ``evidence`` is optional provenance about the change:

    * ``after_groups`` — independent source groups that directly name a genre
      of the AFTER family (see :func:`family_corroboration`);
    * ``album_inherited`` — the new genres came from album-core / majority
      inheritance rather than the track's own direct evidence.

    With no ``evidence`` the behaviour is unchanged: every dominant-family
    change is held for review.
    """
    before_tokens = _tokens(before)
    after_tokens = _tokens(after)
    before_core = _core(before_tokens)
    after_core = _core(after_tokens)

    # ── Never acceptable as a recommendation ─────────────────────────────
    reject_reasons: list[str] = []
    if any(_is_generic_alternative(token) for token in after_core):
        reject_reasons.append("generic_alternative")
    if any(_is_mood(token) for token in after_core):
        reject_reasons.append("mood_in_genre_slot")
    if len(after_core) > _STALE_CORE_LIMIT:
        reject_reasons.append("repeated_stale_signature")
    # ⭐⭐ A MULTI-FAMILY BLEND IS NOT A GENRE ANSWER (reported):
    #   A Killer's Confession — "Unbroken": Acoustic -> Black Metal, Chiptune,
    #   Conscious Hip-Hop (+ the Acoustic marker).
    #
    # It passed because the family gate below compares the DOMINANT family either
    # side, and "Acoustic" is a MARKER: stripping markers left ``before_core``
    # empty, so ``before_family`` was empty, the change guard never fired, and the
    # result was classified ``auto_apply / minimal_change``. It then reached the
    # library because ``review_required`` is only a HOLD when explicitly enabled.
    #
    # Metal + electronic + hip-hop is three unrelated branches picked off three
    # different provider lists — exactly what a family-coherence check exists to
    # stop. Reject it whenever the proposed core spans three or more families. Two
    # families can still be a real hybrid (Folk Metal, Rap Rock), so the threshold
    # is three, not two.
    after_families = _families(after_core)
    if len(after_families) >= 3:
        reject_reasons.append("multi_family_blend")
    if reject_reasons:
        return {"class": AUTO_REJECT, "reasons": reject_reasons}

    # ── Needs a human look ───────────────────────────────────────────────
    review_reasons: list[str] = []
    before_family = _family(before_core)
    after_family = _family(after_core)
    _family_changed = bool(
        before_family and after_family and before_family != after_family
    )
    _corroborated_family_change = False
    if _family_changed:
        # ⭐ THE FAMILY-TRANSITION SAFEGUARD.
        #
        # A cross-family change is the riskiest shape (Sirenia: Gothic Metal ->
        # Pop Rock; a Punk album pushed to Rock by one provider's "Hardcore").
        # It stays REVIEW_REQUIRED unless the NEW family is named directly by
        # two INDEPENDENT voices and nothing specific is lost. MetaBrainz counts
        # as ONE voice (MusicBrainz + ListenBrainz), so a single provider —
        # however many of its columns say it — never buys an automatic family
        # change, and neither does album-core inheritance.
        if evidence is None:
            review_reasons.append("dominant_family_change")
        elif bool(evidence.get("album_inherited")):
            review_reasons.append("dominant_family_change")
            review_reasons.append("family_change_album_inherited")
        elif len(set(evidence.get("after_groups") or ())) < 2:
            review_reasons.append("dominant_family_change")
            review_reasons.append("family_change_uncorroborated")
        else:
            _corroborated_family_change = True
    if before_core and not after_core:
        review_reasons.append("removes_all_core_genres")
    changed = set(t.casefold() for t in before_tokens) ^ set(
        t.casefold() for t in after_tokens
    )
    if len(changed) >= 5:
        review_reasons.append("large_churn")
    if _drops_specific_to_ancestor(before_core, after_core):
        review_reasons.append("specificity_demotion")
    if review_reasons:
        return {"class": REVIEW_REQUIRED, "reasons": review_reasons}

    # ── Safe to apply ────────────────────────────────────────────────────
    if _corroborated_family_change:
        return {"class": HIGH_CONFIDENCE, "reasons": ["family_change_corroborated"]}
    if len(after_core) >= 2 and before_core:
        return {"class": HIGH_CONFIDENCE, "reasons": ["corroborated_refinement"]}
    return {"class": AUTO_APPLY, "reasons": ["minimal_change"]}

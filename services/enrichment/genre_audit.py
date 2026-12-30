"""Pure, read-only genre audits used by the album-first dry run.

WHY THIS EXISTS
---------------
The dry run reports that a specific sub-genre (Traditional Doom Metal,
Progressive Death Metal, …) was composed away in favour of a broader parent,
but not WHY. The operator's two questions are:

  * was the specific named by FEWER sources than the parent that won?
  * WHICH source supplied each side — Discogs' broad roots are the usual
    suspect, because its genre list is a small set of umbrellas and its styles
    carry the specificity.

These helpers take a track's raw source map and the composed core, and return
plain dicts. Nothing here selects, scores, writes or imports the selection
engine, so it can run inside the read-only dry run (and in a unit test) without
side effects.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable, Mapping


def canonical_id(vocab: Any, value: Any) -> str:
    """The canonical genre id for a raw source value, or ``""``."""
    try:
        classification = vocab.classify(str(value or ""))
        return str(classification.canonical or "") if classification else ""
    except Exception:
        return ""


def specificity(vocab: Any, genre_id: str) -> int:
    entry = vocab.genres.get(genre_id)
    return int(entry.specificity) if entry else 0


def family_of(vocab: Any, genre_id: str) -> str:
    entry = vocab.genres.get(genre_id)
    if entry is None:
        return ""
    try:
        return str(entry.family_of(vocab.genres) or "")
    except Exception:
        return str(entry.family or "")


def named_by_source(
    provenance: Mapping[str, Iterable[str]] | None, vocab: Any
) -> dict[str, set[str]]:
    """``{source: {canonical id}}`` for one track's raw source values."""
    out: dict[str, set[str]] = {}
    for source, values in (provenance or {}).items():
        ids = {canonical_id(vocab, value) for value in (values or [])}
        ids = {genre_id for genre_id in ids if genre_id}
        if ids:
            out[str(source)] = ids
    return out


def specific_loss_rows(
    provenance: Mapping[str, Iterable[str]] | None,
    core: Iterable[str],
    vocab: Any,
    *,
    min_specificity: int = 2,
    ancestor_cache: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """Specific genres that were NAMED but lost to a selected ancestor.

    A row means: a source named a genre of at least ``min_specificity``, it is
    NOT in the composed core, and one of its ancestors IS. The row records the
    winning parent and the sources that named each side, so the report can say
    whether the specific was outvoted or merely out-ranked.

    ``lower_voted`` is the key signal: the specific had FEWER independent
    naming sources than the broader parent that replaced it.
    """
    named = named_by_source(provenance, vocab)
    sources_by_id: dict[str, set[str]] = defaultdict(set)
    for source, ids in named.items():
        for genre_id in ids:
            sources_by_id[genre_id].add(source)

    core_ids = {str(genre_id) for genre_id in (core or []) if genre_id}
    rows: list[dict[str, Any]] = []
    for genre_id, sources in sources_by_id.items():
        if genre_id in core_ids:
            continue
        # ⭐ A SELECTED DESCENDANT IS A REFINEMENT, NOT A LOSS.
        #
        # ``progressive_metal`` -> ``progressive_death_metal`` is the composer
        # doing exactly what it should: the specific genre was not outvoted by a
        # broader parent, it was combined with a sibling. Counting those made the
        # report's largest numbers look like failures when they were successes.
        _refined = False
        for selected_id in core_ids:
            _sel_entry = vocab.genres.get(selected_id)
            if _sel_entry is None:
                continue
            try:
                if ancestor_cache is not None:
                    if selected_id not in ancestor_cache:
                        ancestor_cache[selected_id] = set(
                            _sel_entry.ancestors(vocab.genres)
                        )
                    _sel_ancestors = ancestor_cache[selected_id]
                else:
                    _sel_ancestors = set(_sel_entry.ancestors(vocab.genres))
            except Exception:
                continue
            if genre_id in _sel_ancestors:
                _refined = True
                break
        if _refined:
            continue
        entry = vocab.genres.get(genre_id)
        if entry is None or int(entry.specificity) < min_specificity:
            continue
        try:
            if ancestor_cache is not None:
                if genre_id not in ancestor_cache:
                    ancestor_cache[genre_id] = set(entry.ancestors(vocab.genres))
                ancestors = ancestor_cache[genre_id]
            else:
                ancestors = set(entry.ancestors(vocab.genres))
        except Exception:
            ancestors = set()
        selected_parents = [ancestor for ancestor in ancestors if ancestor in core_ids]
        if not selected_parents:
            continue
        parent = max(
            selected_parents,
            key=lambda ancestor: (specificity(vocab, ancestor), ancestor),
        )
        parent_sources = sources_by_id.get(parent, set())
        rows.append(
            {
                "child": genre_id,
                "parent": parent,
                "child_sources": sorted(sources),
                "parent_sources": sorted(parent_sources),
                "child_source_count": len(sources),
                "parent_source_count": len(parent_sources),
                "child_specificity": specificity(vocab, genre_id),
                "parent_specificity": specificity(vocab, parent),
                "child_family": family_of(vocab, genre_id),
                "parent_family": family_of(vocab, parent),
                #: False when the parent was never named by a source. It was
                #: then synthesized (a family root or an album-majority
                #: restoration), so "the parent had more votes" is meaningless
                #: and the report must not count it as an outvoted child.
                "parent_named": bool(parent_sources),
                "lower_voted": len(sources) < len(parent_sources),
                "equal_voted": len(sources) == len(parent_sources),
            }
        )
    return rows


def root_pressure_rows(
    provenance: Mapping[str, Iterable[str]] | None,
    core: Iterable[str],
    vocab: Any,
) -> list[dict[str, Any]]:
    """Broad (specificity-0) values a source named, and what the core did.

    One row per root value per track. ``same_family_specific_selected`` means
    the root was redundant (a narrower genre of its family is in the core);
    ``family_selected`` without that means the root is the family's only
    representative — the useful case.
    """
    named = named_by_source(provenance, vocab)
    core_ids = [str(genre_id) for genre_id in (core or []) if genre_id]
    rows: list[dict[str, Any]] = []
    for source, ids in named.items():
        for genre_id in ids:
            if specificity(vocab, genre_id) != 0:
                continue
            family = family_of(vocab, genre_id)
            same_family = [
                candidate
                for candidate in core_ids
                if family_of(vocab, candidate) == family
                and specificity(vocab, candidate) > 0
            ]
            rows.append(
                {
                    "source": source,
                    "root": genre_id,
                    "family": family,
                    "same_family_specific_selected": bool(same_family),
                    "family_selected": any(
                        family_of(vocab, candidate) == family
                        for candidate in core_ids
                    ),
                    "covered_by": sorted(set(same_family)),
                }
            )
    return rows

"""A declared hybrid must be derived from its components when no source names it.

The dry run exposed the gap: Gojira/Opeth composed to ``death_metal +
progressive_metal`` and Cruachan to ``folk_metal + celtic`` because
``progressive_death_metal`` / ``celtic_metal`` are never named by a provider,
and the specific-evidence rescue only works on a genre that already HAS direct
evidence. The vocabulary declares the parents, so the engine now synthesizes
the child from them.
"""

from __future__ import annotations

from services.enrichment.genre_selection import (
    Candidate,
    compose_component_genres,
    select_album_or_track_genres,
)
from services.enrichment.genre_vocabulary import get_vocabulary


def _vocab():
    return get_vocabulary()


def _candidate(vocab, genre_id: str, *, score: float = 1.0,
               sources=("musicbrainz",), entities=("track",)) -> Candidate:
    entry = vocab.genres[genre_id]
    return Candidate(
        genre_id=genre_id,
        display=entry.display,
        family=entry.family or entry.family_of(vocab.genres),
        specificity=entry.specificity,
        score=score,
        confidence=min(1.0, score),
        sources=set(sources),
        entities=set(entities),
    )


def test_a_multi_parent_hybrid_is_composed_from_both_components():
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "death_metal", score=1.4, sources=("musicbrainz",)),
        _candidate(vocab, "progressive_metal", score=1.1, sources=("discogs",)),
    ]

    compose_component_genres(candidates, vocab=vocab)

    composed = {c.genre_id: c for c in candidates}.get("progressive_death_metal")
    assert composed is not None
    assert composed.score == 1.1, "a composition is only as strong as its weakest part"
    assert composed.sources == {"musicbrainz", "discogs"}
    assert composed.entities == {"track"}


def test_a_missing_component_does_not_compose():
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "death_metal", score=1.4),
        _candidate(vocab, "progressive_metal", score=1.1),
    ]
    candidates = [c for c in candidates if c.genre_id != "progressive_metal"]

    compose_component_genres(candidates, vocab=vocab)

    assert "progressive_death_metal" not in {c.genre_id for c in candidates}


def test_spec_two_umbrellas_are_not_invented_by_default():
    """Rock + Pop must NOT become Pop Rock on its own — the dry run's spec-2
    umbrellas are noisy, so only specificity >= 3 composes by default."""
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "rock", score=2.0),
        _candidate(vocab, "pop", score=1.5),
    ]

    compose_component_genres(candidates, vocab=vocab)

    assert "pop_rock" not in {c.genre_id for c in candidates}


def test_composition_chains_through_a_composed_parent():
    """Punk + Folk can compose Folk Punk, which is itself a parent of Gypsy Punk."""
    vocab = _vocab()
    candidates = [
        _candidate(vocab, "punk", score=1.2),
        _candidate(vocab, "folk", score=1.2),
    ]

    compose_component_genres(candidates, vocab=vocab)

    ids = {c.genre_id for c in candidates}
    assert "folk_punk" in ids
    assert "gypsy_punk" in ids


def test_selection_returns_progressive_death_metal_instead_of_the_components():
    vocab = _vocab()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["Death Metal", "Progressive Metal"],
            "discogs@album": ["Death Metal", "Progressive Metal"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Progressive Death Metal" in genres
    assert "Death Metal" not in genres
    assert "Progressive Metal" not in genres


def test_selection_leaves_a_single_component_alone():
    vocab = _vocab()

    result = select_album_or_track_genres(
        {
            "musicbrainz@track": ["Death Metal"],
            "discogs@album": ["Death Metal"],
        },
        vocab=vocab,
    )

    genres = result["genres"]
    assert "Death Metal" in genres
    assert "Progressive Death Metal" not in genres

"""A source-named specific must not lose its slot to an unnamed family root."""

from __future__ import annotations

from services.enrichment.genre_selection import (
    Candidate,
    enforce_album_family_majority,
    prefer_direct_specifics,
)
from services.enrichment.genre_vocabulary import get_vocabulary


def _root() -> Candidate:
    return Candidate("rock", "Rock", "rock", 0, score=2.0)


def _pop_rock(*, named: bool = True) -> Candidate:
    return Candidate(
        "pop_rock",
        "Pop Rock",
        "rock",
        2,
        score=1.0,
        contributions=[object()] if named else [],
    )


def test_a_synthesized_root_is_replaced_by_a_named_specific():
    vocab = get_vocabulary()
    root = _root()
    child = _pop_rock()

    out = prefer_direct_specifics([root], [root, child], vocab=vocab)

    assert [c.genre_id for c in out] == ["pop_rock"]


def test_a_named_parent_is_left_alone():
    """The 7 genuine outvoted cases are not this guard's business."""
    vocab = get_vocabulary()
    parent = Candidate(
        "rock", "Rock", "rock", 0, score=2.0, contributions=[object()]
    )
    child = _pop_rock()

    out = prefer_direct_specifics([parent], [parent, child], vocab=vocab)

    assert [c.genre_id for c in out] == ["rock"]


def test_family_majority_restores_direct_evidence_before_a_root():
    root = _root()
    child = _pop_rock()

    out = enforce_album_family_majority(
        [],
        [root, child],
        album_family_majority={"rock": 0.9},
        reasons=[],
        max_core=4,
    )

    assert [c.genre_id for c in out] == ["pop_rock"]

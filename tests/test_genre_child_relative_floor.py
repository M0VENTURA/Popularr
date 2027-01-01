"""A keep_together child is not rejected by its own parent's higher score.

The relative floor asks "is this candidate as well supported as the leader".
When the leader IS the candidate's own ancestor that question is malformed:
the parent is named more often by construction (MusicBrainz names Alternative
Metal, Discogs adds Nu Metal), so the ratio rejects the more specific claim
for the very reason it is more specific.

Reported shape: American Head Charge — "Can't Stop the Machine" was selected as
["Alternative Metal"] only; Nu Metal (Discogs, a keep_together pair with
Alternative Metal) lost the second slot at 40% of Alternative Metal's score.
"""

from __future__ import annotations

import pytest

from services.enrichment import genre_selection as gs

SETTINGS = gs.SelectionSettings(
    source_weights=gs.DEFAULT_SOURCE_WEIGHTS,
    entity_weights=gs.DEFAULT_ENTITY_WEIGHTS,
    keep_together=gs.DEFAULT_KEEP_TOGETHER,
    conditional_keep=gs.DEFAULT_CONDITIONAL_KEEP,
    mutually_exclusive=gs.DEFAULT_MUTUALLY_EXCLUSIVE,
)


def _candidate(gid: str, score: float) -> gs.Candidate:
    candidate = gs.Candidate(gid, gid.replace("_", " ").title(), "metal", 2)
    candidate.score = score
    candidate.confidence = min(1.0, score)
    candidate.sources = {"musicbrainz", "discogs"}
    candidate.entities = {"track"}
    return candidate


def _ids(candidates) -> list[str]:
    return [c.genre_id for c in candidates]


class TestTheRelativeFloorAndTheParentsScore:
    def test_a_keep_together_child_rides_beside_its_parent(self) -> None:
        leader = _candidate("alternative_metal", 2.25)
        child = _candidate("nu_metal", 0.90)  # 40% of the leader
        assert _ids(gs.select_genres([leader, child], settings=SETTINGS)) == [
            "alternative_metal",
            "nu_metal",
        ]

    def test_a_child_that_is_not_keep_together_is_still_held_to_the_floor(self) -> None:
        leader = _candidate("heavy_metal", 2.00)
        child = _candidate("death_metal", 0.50)  # 25% of the leader
        assert _ids(gs.select_genres([leader, child], settings=SETTINGS)) == ["heavy_metal"]

    def test_an_unrelated_weak_second_is_still_rejected(self) -> None:
        """CONTROL — the floor still applies to anything that is not the child."""
        leader = _candidate("alternative_metal", 2.25)
        other = _candidate("bebop", 0.90)  # 40%, unrelated family
        assert _ids(gs.select_genres([leader, other], settings=SETTINGS)) == [
            "alternative_metal"
        ]


class TestTheAmericanHeadChargeShape:
    def test_nu_metal_is_kept_beside_alternative_metal(self) -> None:
        result = gs.select_album_or_track_genres(
            {
                "musicbrainz@track": ["Alternative Metal", "Electronic", "Heavy Metal", "Rock"],
                "listenbrainz@track": [
                    "Pop", "Rock", "Alternative Metal", "Heavy Metal", "Metal",
                    "Electronic", "Metalcore",
                ],
                "discogs@album": [
                    "Electronic", "Rock", "Nu Metal", "Alternative Metal",
                    "Industrial Metal",
                ],
            },
            settings=SETTINGS,
        )
        assert "Nu Metal" in result["genres"], result["genres"]
        assert "Alternative Metal" in result["genres"], result["genres"]

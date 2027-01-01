"""Specificity-2 children ride a CORROBORATED DIRECT PARENT.

The corroborated-ancestry exemption used to start at specificity 3
(``_has_corroborated_ancestor``). The album-first dry run showed the remaining
specific-child losses were almost all specificity-2 children whose direct
parent IS named by a second source group:

    Indie Rock → Alternative Rock, Pop Punk → Punk, Nu Metal → Alternative
    Metal, Pop Rock → Rock, Arena Rock → Hard Rock …

At specificity 2 the exemption only accepts the DIRECT PARENT (not any
ancestor): walking to the family root ("rock", "metal") would corroborate a
stray "Nu Metal" tag off the album's "Rock" and bring back the Judas Priest /
Redeemer of Souls regression.
"""

from __future__ import annotations

import pytest

from services.enrichment import genre_selection as gs
from services.enrichment.genre_vocabulary import get_vocabulary

#: Two independent groups agree on Jazz, so the gate keeps something and its
#: last-resort rescue never fires; Jazz is unrelated to every rock / metal /
#: punk genre the cases below use, so it corroborates nothing they rely on.
BACKDROP = {"wikidata@album": ["Jazz"], "audiodb@album": ["Jazz"]}


@pytest.fixture(scope="module")
def vocab():
    return get_vocabulary()


def settings():
    return gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "source_weights": {**gs.DEFAULT_SOURCE_WEIGHTS, "lastfm": 0.0},
        }
    )


def evidence(*maps: dict) -> dict:
    out: dict[str, list[str]] = {}
    for block in maps:
        for source, values in block.items():
            out.setdefault(source, []).extend(values)
    return out


def gated(source_map, *, use=None):
    use = use or get_vocabulary()
    candidates, _ = gs.collect_candidates(source_map, vocab=use, settings=settings())
    gs.score_candidates(candidates, settings=settings())
    kept = gs.require_source_corroboration(candidates, settings=settings(), vocab=use)
    return {c.genre_id for c in kept}


def child_with_direct_parent(child: str, parent: str) -> dict:
    """Child from one group; its DIRECT parent from two independent groups."""
    return evidence(
        {"musicbrainz@track": [child]},
        {"discogs@album": [parent]},
        {"audiodb@album": [parent]},
        BACKDROP,
    )


class TestTheDirectParentQualifies:
    @pytest.mark.parametrize(
        "child, parent",
        [
            ("pop punk", "punk"),
            ("indie rock", "alternative rock"),
            ("nu metal", "alternative metal"),
            ("pop rock", "rock"),
            ("arena rock", "hard rock"),
            ("traditional heavy metal", "heavy metal"),
        ],
    )
    def test_child_rides_the_corroborated_parent(self, child, parent):
        child_id = child.replace(" ", "_")
        kept = gated(child_with_direct_parent(child, parent))
        assert child_id in kept, (child, parent, kept)

    def test_the_single_source_gate_still_needs_the_parent(self):
        assert "pop_punk" not in gated(
            evidence({"musicbrainz@track": ["pop punk"]}, BACKDROP)
        )


class TestTheSafeguardsHold:
    def test_a_grandparent_does_not_qualify_at_specificity_2(self):
        """A stray 'Nu Metal' tag must not ride the album's 'Rock'."""
        kept = gated(
            evidence(
                {"musicbrainz@track": ["nu metal"]},
                {"discogs@album": ["Rock"]},
                {"audiodb@album": ["Rock"]},
                BACKDROP,
            )
        )
        assert "nu_metal" not in kept

    def test_a_specificity_1_child_is_not_exempt(self):
        kept = gated(
            evidence(
                {"musicbrainz@track": ["alternative rock"]},
                {"discogs@album": ["rock"]},
                {"audiodb@album": ["rock"]},
                BACKDROP,
            )
        )
        assert "alternative_rock" not in kept

    def test_a_sibling_does_not_count(self):
        kept = gated(
            evidence(
                {"musicbrainz@track": ["pop punk"]},
                {"discogs@album": ["hardcore punk"]},
                {"audiodb@album": ["hardcore punk"]},
                BACKDROP,
            )
        )
        assert "pop_punk" not in kept


class TestTheStrayTagStillLosesToHeavyMetal:
    def test_judas_priest_redeemer_of_souls(self):
        """The reported regression this exemption must not bring back."""
        result = gs.select_album_or_track_genres(
            {
                "musicbrainz@track": ["heavy metal", "metal", "rock"],
                "discogs@track": ["Rock", "Heavy Metal"],
                "listenbrainz@track": ["heavy metal", "metal", "nu metal", "rock"],
            },
            settings=settings(),
            vocab=get_vocabulary(),
        )
        assert result["genres"] == ["Heavy Metal"], result["genres"]

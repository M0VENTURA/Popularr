"""Genre-selection quality fixes from the album-first dry-run review."""

from __future__ import annotations

from services.enrichment import genre_selection as gs
from services.enrichment.genre_vocabulary import get_vocabulary


def test_an_empty_floor_result_keeps_the_best_candidate():
    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "thresholds": (0.99, 0.99, 0.99, 0.99),
        }
    )

    result = gs.select_album_or_track_genres(
        {"discogs@track": ["Rock"]},
        settings=settings,
        vocab=get_vocabulary(),
    )

    assert result["genres"] == ["Rock"], result["genres"]


def test_a_low_confidence_metal_winner_does_not_suppress_rock():
    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "thresholds": (0.60, 0.45, 0.35, 0.35),
            "metal_over_rock_mode": "share",
            "metal_over_rock_min_share": 0.60,
        }
    )
    metal = gs.Candidate(
        genre_id="heavy_metal",
        display="Heavy Metal",
        family="metal",
        specificity=1,
        score=0.70,
        confidence=0.50,
        sources={"musicbrainz"},
        entities={"track"},
    )
    rock = gs.Candidate(
        genre_id="rock",
        display="Rock",
        family="rock",
        specificity=0,
        score=0.30,
        confidence=0.80,
        sources={"discogs"},
        entities={"track"},
    )

    kept, removed = gs.apply_metal_over_rock_policy(
        [metal, rock], settings=settings
    )

    assert {c.genre_id for c in kept} == {"heavy_metal", "rock"}
    assert removed == []


def test_single_source_child_survives_a_corroborated_parent():
    vocab = get_vocabulary()
    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "min_independent_sources": 2,
        }
    )
    candidates, _ = gs.collect_candidates(
        {
            "musicbrainz@track": ["Gothic Doom Metal"],
            "discogs@album": ["Doom Metal"],
            "wikidata@album": ["Doom Metal"],
        },
        vocab=vocab,
        settings=settings,
    )
    gs.score_candidates(candidates, settings=settings)

    kept = gs.require_source_corroboration(
        candidates, settings=settings, vocab=vocab
    )

    assert "gothic_doom_metal" in {c.genre_id for c in kept}


def test_metabrainz_pair_is_not_two_independent_sources_in_the_gate():
    """MusicBrainz and ListenBrainz share one source group.

    A genre only those two name must not survive as if two independent groups
    corroborated it when a third provider is also speaking.
    """
    vocab = get_vocabulary()
    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "min_independent_sources": 2,
        }
    )
    candidates, _ = gs.collect_candidates(
        {
            "musicbrainz@track": ["Black Metal"],
            # Album-level ListenBrainz avoids the track-level MetaBrainz-pair
            # concession; it is still the SAME independent source group.
            "listenbrainz@album": ["Black Metal"],
            # Two independent groups corroborate Rock so the gate has another
            # survivor and does not fall back to its last-resort candidate.
            "discogs@album": ["Rock"],
            "wikidata@album": ["Rock"],
        },
        vocab=vocab,
        settings=settings,
    )
    gs.score_candidates(candidates, settings=settings)

    kept = gs.require_source_corroboration(
        candidates, settings=settings, vocab=vocab
    )

    assert "black_metal" not in {c.genre_id for c in kept}


def test_a_single_group_specific_child_is_rescued_by_corroborated_ancestry():
    from services.enrichment.genre_selection import (
        Candidate,
        rescue_specific_evidence,
    )

    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "min_independent_sources": 2,
        }
    )
    parent = Candidate(
        genre_id="doom_metal", display="Doom Metal", family="metal",
        specificity=2, score=3.0, confidence=1.0,
        sources={"discogs", "wikidata"}, entities={"album"},
    )
    child = Candidate(
        genre_id="traditional_doom_metal", display="Traditional Doom Metal",
        family="metal", specificity=3, score=0.8, confidence=0.5,
        sources={"musicbrainz"}, entities={"track"},
    )
    out = rescue_specific_evidence(
        [parent], [parent, child], vocab=get_vocabulary(), settings=settings
    )
    assert [c.genre_id for c in out] == ["traditional_doom_metal"]


def test_a_specificity_three_child_is_rescued_by_corroborated_ancestry():
    """Melodic Black Metal (spec 3, not on the single_source_ok list) must not
    lose to Black Metal when another group corroborates the parent."""
    from services.enrichment.genre_selection import (
        Candidate,
        rescue_specific_evidence,
    )

    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "min_independent_sources": 2,
        }
    )
    parent = Candidate(
        genre_id="black_metal", display="Black Metal", family="metal",
        specificity=2, score=3.0, confidence=1.0,
        sources={"discogs", "musicbrainz"}, entities={"album"},
    )
    child = Candidate(
        genre_id="melodic_black_metal", display="Melodic Black Metal",
        family="metal", specificity=3, score=0.8, confidence=0.5,
        sources={"musicbrainz"}, entities={"track"},
    )
    out = rescue_specific_evidence(
        [parent], [parent, child], vocab=get_vocabulary(), settings=settings
    )
    assert [c.genre_id for c in out] == ["melodic_black_metal"]


def test_a_lone_single_group_child_still_needs_to_match_a_corroborated_parent():
    from services.enrichment.genre_selection import (
        Candidate,
        rescue_specific_evidence,
    )

    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "min_independent_sources": 2,
        }
    )
    parent = Candidate(
        genre_id="doom_metal", display="Doom Metal", family="metal",
        specificity=2, score=3.0, confidence=1.0,
        # Same group as the child — these two are one voice, not an
        # independent corroboration of the ancestry.
        sources={"musicbrainz", "listenbrainz"}, entities={"track"},
    )
    child = Candidate(
        genre_id="traditional_doom_metal", display="Traditional Doom Metal",
        family="metal", specificity=3, score=0.8, confidence=0.5,
        sources={"musicbrainz"}, entities={"track"},
    )
    out = rescue_specific_evidence(
        [parent], [parent, child], vocab=get_vocabulary(), settings=settings
    )
    assert [c.genre_id for c in out] == ["doom_metal"]


def test_existing_hardcore_punk_disambiguates_bare_hardcore():
    vocab = get_vocabulary()

    candidates, _ = gs.collect_candidates(
        {"discogs": ["Rock", "Hardcore"]},
        vocab=vocab,
        existing_genres=["Hardcore Punk", "Rock"],
    )

    ids = {c.genre_id for c in candidates}
    assert "hardcore_punk" in ids
    assert "hardcore" not in ids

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

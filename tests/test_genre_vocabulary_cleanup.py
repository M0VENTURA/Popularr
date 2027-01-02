"""v7 vocabulary cleanup: distinct aliases, hierarchy roots, validation."""

from __future__ import annotations

import pytest

from services.enrichment.genre_vocabulary import (
    KIND_GENRE,
    KIND_UNKNOWN,
    get_vocabulary,
    validate_vocabulary,
)


@pytest.fixture(scope="module")
def vocab():
    return get_vocabulary()


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Yacht Rock", "yacht_rock"),
        ("AOR", "aor"),
        ("Geek Rock", "geek_rock"),
        ("Neo-Psychedelia", "neo_psychedelia"),
        ("Heavy Psych", "heavy_psych"),
        ("Garage Rock Revival", "garage_rock_revival"),
        ("Synthpunk", "synthpunk"),
        ("New Rave", "new_rave"),
        ("Emoviolence", "emoviolence"),
        ("Happy Hardcore", "happy_hardcore"),
        ("Brostep", "brostep"),
            ("Goa Trance", "psytrance"),
        ("Speed Garage", "speed_garage"),
        ("2-Step Garage", "two_step_garage"),
        ("G-Funk", "g_funk"),
        ("Jazz-Rock", "jazz_rock"),
        ("Indie Folk", "indie_folk"),
        ("Sunshine Pop", "sunshine_pop"),
        ("Afropop", "afropop"),
        ("French Electro", "french_electro"),
        ("Street Punk", "street_punk"),
        ("Third Wave Ska", "third_wave_ska"),
    ],
)
def test_distinct_styles_have_their_own_canonical_ids(vocab, value, expected):
    result = vocab.classify(value)
    assert result.kind == KIND_GENRE
    assert result.canonical == expected


def test_ambiguous_bare_aliases_are_not_claimed(vocab):
    # ``conscious`` and ``score`` were removed from this list after the CSV
    # review: in this collection "Conscious" is always Discogs's conscious
    # hip-hop style (Eminem, Kneecap, Everlast, Ice Cube) and "Score" is always
    # a film/game score (Brian Tyler, Epica, Danny Elfman) — see
    # test_genre_vocabulary_unknown_mappings.py. The rest stay ambiguous.
    for value in ("crossover", "minimal", "surf", "theme", "fusion"):
        assert vocab.classify(value).kind != KIND_GENRE, value


def test_metal_and_punk_are_independent_roots(vocab):
    assert vocab.genres["metal"].parents == ()
    assert vocab.genres["punk"].parents == ()
    assert vocab.genres["metal"].family == "metal"
    assert vocab.genres["punk"].family == "punk"


def test_hierarchy_corrections(vocab):
    assert vocab.genres["art_rock"].parents == ("rock",)
    assert vocab.genres["math_rock"].parents == ("alternative_rock",)
    assert set(vocab.genres["stoner_rock"].parents) == {"hard_rock", "psychedelic_rock"}
    assert set(vocab.genres["sludge_metal"].parents) == {"doom_metal", "hardcore_punk"}
    assert set(vocab.genres["viking_metal"].parents) == {"metal", "folk_metal"}
    assert set(vocab.genres["grime"].parents) == {"electronic", "hip_hop"}
    assert vocab.genres["film_score"].parents == ()
    assert vocab.genres["video_game_music"].parents == ()
    assert vocab.genres["musical_theatre"].parents == ()
    assert vocab.genres["singer_songwriter"].parents == ()
    assert vocab.genres["dark_cabaret"].parents == ("experimental",)


def test_metal_punk_and_electronic_additions_exist(vocab):
    for gid in (
        "brutal_death_metal",
        "slam_death_metal",
        "old_school_death_metal",
        "blackened_deathcore",
        "symphonic_deathcore",
        "melodic_deathcore",
        "technical_deathcore",
        "progressive_deathcore",
        "blackened_thrash_metal",
        "melodic_blackened_death_metal",
        "atmospheric_sludge_metal",
        "post_black_metal",
        "war_metal",
        "us_power_metal",
        "european_power_metal",
        "melodic_metal",
        "d_beat",
        "crust_punk",
        "powerviolence",
        "easycore",
        "ramonescore",
        "orgcore",
        "egg_punk",
        "art_punk",
        "proto_punk",
        "garage_punk",
        "chicago_house",
        "detroit_techno",
        "industrial_techno",
        "hard_techno",
        "melodic_techno",
        "organic_house",
        "bass_house",
        "future_house",
        "tropical_house",
        "lo_fi_house",
        "uk_hardcore",
        "frenchcore",
        "uplifting_trance",
        "vocal_trance",
        "tech_trance",
        "riddim_dubstep",
        "melodic_dubstep",
        "uk_bass",
        "footwork",
        "juke",
        "jungle_terror",
        "breakbeat_hardcore",
        "intelligent_drum_and_bass",
        "jump_up",
        "dancefloor_drum_and_bass",
        "electronica",
    ):
        assert gid in vocab.genres, gid


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Melodeath", "melodic_death_metal"),
        ("Metalcore", "metalcore"),
        ("Hardcore Rap", "hardcore_hip_hop"),
        ("Hardcore Punk", "hardcore_punk"),
        ("Beatdown Hardcore", "hardcore"),
        ("Yacht Rock", "yacht_rock"),
        ("Third Wave Ska", "third_wave_ska"),
        ("Ska Punk", "ska_punk"),
        ("G-Funk", "g_funk"),
            ("Goa Trance", "psytrance"),
        ("Lo-Fi Hip-Hop", "lo_fi_hip_hop"),
    ],
)
def test_classification_regression_table(vocab, value, expected):
    assert vocab.classify(value).canonical == expected


def test_unmatched_values_stay_unmatched(vocab):
    for value in ("Lo-Fi", "Goth", "Visual Kei"):
        assert vocab.classify(value).kind == KIND_UNKNOWN, value


def test_validation_catches_circular_parents():
    problems = validate_vocabulary({
        "genres": [
            {"id": "a", "display": "A", "parent": "b"},
            {"id": "b", "display": "B", "parent": "a"},
        ]
    })
    assert any("circular" in p for p in problems)


def test_validation_catches_unknown_and_self_redundancy():
    problems = validate_vocabulary({
        "genres": [
            {
                "id": "a",
                "display": "A",
                "redundant_with": ["missing", "a"],
            }
        ]
    })
    assert any("unknown genre" in p for p in problems)
    assert any("redundant with itself" in p for p in problems)


def test_validation_catches_alias_matching_another_canonical_name():
    problems = validate_vocabulary({
        "genres": [
            {"id": "a", "display": "Alpha"},
            {"id": "b", "display": "Beta", "aliases": ["Alpha"]},
        ]
    })
    assert any("matches canonical genre" in p for p in problems)


def test_validation_catches_child_less_specific_than_parent():
    problems = validate_vocabulary({
        "genres": [
            {"id": "parent", "display": "Parent", "specificity": 2},
            {"id": "child", "display": "Child", "parent": "parent", "specificity": 1},
        ]
    })
    assert any("lower than parent" in p for p in problems)


def test_validation_catches_duplicate_source_group_membership():
    problems = validate_vocabulary({
        "genres": [{"id": "rock", "display": "Rock"}],
        "evidence_policy": {
            "source_groups": {
                "one": ["musicbrainz"],
                "two": ["musicbrainz"],
            }
        },
    })
    assert any("appears in both source groups" in p for p in problems)


def test_validation_catches_invalid_position_threshold():
    problems = validate_vocabulary({
        "genres": [{"id": "rock", "display": "Rock"}],
        "evidence_policy": {
            "positions": [{"position": 1, "min_score": 1.5}]
        },
    })
    assert any("must be 0-1" in p for p in problems)


def test_declared_redundancy_refills_a_freed_slot():
    from services.enrichment import genre_selection as gs

    vocab = get_vocabulary()
    settings = gs.SelectionSettings(
        **{
            **gs.SelectionSettings().__dict__,
            "max_genres": 3,
            "family_slot_limit": 3,
            "thresholds": (0.1, 0.1, 0.1, 0.1),
            "relative_floors": (0.0, 0.0, 0.0, 0.0),
        }
    )

    def _candidate(gid, score=1.0, confidence=1.0, sources=("musicbrainz",)):
        entry = vocab.genres[gid]
        return gs.Candidate(
            genre_id=gid,
            display=entry.display,
            family=entry.family or entry.family_of(vocab.genres),
            specificity=entry.specificity,
            score=score,
            confidence=confidence,
            sources=set(sources),
            entities={"track"},
            contributions=[
                gs.Contribution(
                    source=source,
                    entity=gs.ENTITY_TRACK,
                    weight=1.0,
                    raw=entry.display,
                )
                for source in sources
            ],
        )

    selected = [_candidate("nu_metal", 1.0), _candidate("metalcore", 0.9)]
    pool = selected + [
        _candidate("heavy_metal", 1.2),
        _candidate("funk_metal", 0.8, sources=("musicbrainz", "discogs")),
    ]
    reasons: list[dict] = [{"id": "funk_metal", "reason": "OUTSIDE_FINAL_LIMIT"}]

    refilled = gs._refill_after_declared_redundancy(
        selected,
        pool,
        vocab=vocab,
        settings=settings,
        reasons=reasons,
    )

    ids = [c.genre_id for c in refilled]
    assert "funk_metal" in ids
    assert "heavy_metal" not in ids
    assert all(r.get("id") != "funk_metal" for r in reasons)

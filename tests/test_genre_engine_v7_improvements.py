"""Genre engine improvement contract tests (v7 vocabulary + invariants)."""

from __future__ import annotations

import json
from pathlib import Path

from services.enrichment import genre_vocabulary as gv
from services.enrichment.genre_finalise import (
    canonical_studio_source_map,
    finalise_genres,
    validate_track_genres,
)
from services.enrichment.genre_pipeline import run_genre_pipeline
from services.enrichment.genre_selection import (
    collect_candidates,
    select_album_or_track_genres,
)

VOCAB_PATH = Path(__file__).resolve().parents[1] / "services" / "enrichment" / "genre_vocabulary.json"


def _vocab():
    return gv.get_vocabulary()


def test_vocab_v7_additions_and_policy():
    data = json.loads(VOCAB_PATH.read_text(encoding="utf-8"))
    assert data["version"] == 7
    assert gv.validate_vocabulary(data) == []
    by_id = {g["id"]: g for g in data["genres"]}
    for gid in (
        "a_cappella", "childrens_music", "pagan_black_metal",
        "depressive_black_metal", "circus_metal", "cloud_rap",
        "experimental_hip_hop", "emo_rap", "contemporary_jazz",
        "british_blues", "chamber_folk", "tropical_house",
        "shock_rock", "tribal_ambient",
    ):
        assert gid in by_id, gid
    assert by_id["childrens_music"]["parent"] is None
    assert by_id["pagan_black_metal"]["parents"] == ["black_metal", "pagan_metal"]
    assert "dsbm" in by_id["depressive_black_metal"]["aliases"]
    assert by_id["ska_punk"]["compose_from"] == [["ska", "punk"]]
    assert by_id["rap_metal"]["compose_from"][0] == ["rap", "metal"]
    assert by_id["heavy_metal"]["redundant_with"].count("thrash_metal") == 1
    assert "funk_metal" in by_id["heavy_metal"]["redundant_with"]
    assert by_id["hardcore"]["discogs_context"]["Electronic"] == "hardcore_techno"
    policy = data["evidence_policy"]
    assert policy["source_value_level"]["discogs_genre"] == "root_only"
    assert policy["release_type_weights"]["Compilation"] == 0.3
    assert policy["position_4"] is None
    assert policy["collection_policy"]["artist_profile_guard"]["min_artist_tracks"] == 15
    noise = {v.casefold() for v in data["noise_values"]["values"]}
    assert {"supergroup", "female-fronted", "perth", "2024"} <= noise


def test_normalization_key_and_classification_order():
    assert gv.normalize_token("Trip-Hop") == "trip hop"
    assert gv.normalize_token("Hard_Rock") == "hard rock"
    assert gv.normalize_token("Hip/Hop") == "hip hop"
    assert gv.normalize_token("Rock, Pop") != gv.normalize_token("Rock Pop")
    vocab = _vocab()
    assert vocab.classify("Perth").kind == gv.KIND_JUNK
    assert vocab.classify("Australia").kind == gv.KIND_GEOGRAPHY
    assert vocab.classify("dark").kind == gv.KIND_MOOD
    assert vocab.classify("ambient").kind == gv.KIND_GENRE
    assert vocab.classify("Children's Music").canonical == "childrens_music"


def test_finalise_invariants_cap_core_and_markers():
    raw = [f"Rock {i}" for i in range(1, 9)] + ["Rock", "Punk"]
    result = finalise_genres(raw)
    assert len(result["core_genres"]) <= 3
    assert len(result["markers"]) <= 2
    assert result["genres"] == result["core_genres"] + [
        m for m in result["markers"] if m not in result["core_genres"]
    ]
    assert result["violations"] == []


def test_finalise_enforces_metal_parent_redundancy():
    result = finalise_genres(["Industrial", "Industrial Metal", "Heavy Metal", "Thrash Metal"])
    assert "Industrial" not in result["core_genres"]
    assert "Heavy Metal" not in result["core_genres"]
    assert "Industrial Metal" in result["core_genres"] or "Thrash Metal" in result["core_genres"]


def test_markers_are_authoritative_only():
    # A provider "Cover"/"Soundtrack" tag alone cannot create markers.
    result = finalise_genres(
        ["Rock", "Cover", "Soundtrack"],
        row={"title": "Song", "is_cover": 0, "is_live": 0, "is_acoustic": 0},
        release_types=("Album",),
    )
    assert result["genres"] == ["Rock"]
    assert result["markers"] == []

    cover = finalise_genres(
        ["Rock"],
        row={"title": "Song", "is_cover": 1},
        release_types=("Album",),
    )
    assert "Cover" in cover["markers"]
    assert "Cover" not in cover["core_genres"]

    soundtrack = finalise_genres(
        ["Rock"],
        row={"title": "Song", "is_cover": 0},
        release_types=("Album", "Soundtrack"),
    )
    assert "Soundtrack" in soundtrack["markers"]

    # Title "(X Cover)" sets is_cover in the flag updates.
    title_cover = finalise_genres(
        ["Rock"],
        row={"title": "Song (Someone Cover)", "is_cover": 0},
    )
    assert "Cover" in title_cover["markers"]
    assert title_cover["flag_updates"].get("is_cover") is True


def test_cover_marker_matches_flag_in_vocab_fields():
    result = finalise_genres(
        ["Rock"],
        row={"title": "Song", "is_cover": 1, "is_live": 0, "is_acoustic": 0},
    )
    assert "Cover" in result["markers"]


def test_provenance_records_independent_source_groups():
    result = run_genre_pipeline(
        {
            "musicbrainz@track": ["Nu Metal"],
            "listenbrainz@track": ["Nu Metal"],
            "essentia@track": ["Nu Metal"],
        },
        max_genres=3,
        row={"title": "Song", "album": "Album", "is_cover": 0, "is_live": 0, "is_acoustic": 0},
    )
    groups = result["genre_source_groups"]["Nu Metal"]
    assert "metabrainz" in groups
    assert "essentia" in groups


def test_validate_track_genres_reports_violations():
    violations = validate_track_genres({
        "genres": "Rock; Live; Punk; Metal; Jazz",
        "genre_source": "",
        "genre_source_groups": {},
    })
    assert "GENRE_SOURCE_MISSING" in violations
    assert "GENRE_SOURCE_GROUPS_MISSING" in violations
    assert "LIVE_MARKER_FLAG_MISMATCH" in violations
    assert "CORE_LIMIT_EXCEEDED" in violations


def test_discogs_style_context_uses_parent_genre():
    candidates, _ = collect_candidates({
        "discogs_style@album": [
            {"name": "Hardcore", "genres": ["Rock"]},
            {"name": "Hardcore", "genres": ["Electronic"]},
        ]
    })
    ids = {c.genre_id for c in candidates}
    assert "hardcore_punk" in ids
    assert "hardcore_techno" in ids


def test_discogs_top_level_genre_cannot_fill_slot_over_style():
    result = run_genre_pipeline(
        {
            "musicbrainz@track": ["Pop Punk"],
            "musicbrainz_tags@track": ["Pop Punk"],
            "discogs_genre@album": ["Rock"],
            "discogs_style@album": [{"name": "Pop Punk", "genres": ["Rock"]}],
        },
        max_genres=3,
    )
    assert "Rock" not in result["genres"]
    assert "Pop Punk" in result["genres"]


def test_release_type_weights_downweight_compilation_album_evidence():
    album_map = {"musicbrainz@album": ["Metalcore"], "musicbrainz_tags@album": ["Metalcore"]}
    normal, _ = collect_candidates(album_map, release_types=("Album",))
    comp, _ = collect_candidates(album_map, release_types=("Album", "Compilation"))
    normal_score = next(c.score for c in normal if c.genre_id == "metalcore")
    comp_score = next(c.score for c in comp if c.genre_id == "metalcore")
    assert comp_score < normal_score


def test_compose_from_replaces_components_with_hybrid():
    result = run_genre_pipeline(
        {
            "musicbrainz@track": ["Ska", "Punk"],
            "listenbrainz@track": ["Ska", "Punk"],
        },
        max_genres=3,
    )
    assert "Ska Punk" in result["genres"]
    assert "Ska" not in result["genres"]
    assert "Punk" not in result["genres"]


def test_canonical_studio_evidence_resolves_compilation_record():
    row = {
        "id": "comp",
        "canonical_song_id": "song-1",
        "album": "Greatest Hits",
        "musicbrainz_albumtype": "Album + Compilation",
        "musicbrainz_genres": '["Rock"]',
    }
    studio = {
        "id": "studio",
        "canonical_song_id": "song-1",
        "album": "Studio Album",
        "is_compilation": 0,
        "musicbrainz_genres": '["Metalcore", "Heavy Metal"]',
        "discogs_genres": '["Rock"]',
    }
    source = canonical_studio_source_map(row, rows=[row, studio])
    assert "musicbrainz@track" in source
    assert any("Metalcore" in str(v) for v in source["musicbrainz@track"])


def test_artist_profile_guard_requires_track_evidence_for_outlier():
    profile = {
        "total_tracks": 40,
        "root_shares": {"rock": 0.95, "metal": 0.0},
        "dominant_root": "rock",
        "dominant_genres": ["rock"],
    }
    # Album-only evidence cannot place a rare metal family on the artist's tracks.
    result = select_album_or_track_genres(
        {
            "musicbrainz@album": ["Metalcore"],
            "musicbrainz_tags@album": ["Metalcore"],
        },
        max_genres=3,
        artist_profile=profile,
    )
    assert "Metalcore" not in result["genres"]
    assert any(r.get("reason") == "ARTIST_PROFILE_FAMILY_OUTLIER" for r in result["removed"])


def test_spot_check_hatebreed_metallic_hardcore_context():
    result = run_genre_pipeline(
        {
            "musicbrainz@track": ["Metalcore", "Heavy Metal"],
            "listenbrainz@track": ["Metalcore", "Heavy Metal"],
            "discogs_style@album": [
                {"name": "Metalcore", "genres": ["Rock"]},
                {"name": "Hardcore", "genres": ["Rock"]},
            ],
            "discogs_genre@album": ["Rock"],
        },
        max_genres=3,
    )
    assert "Rock" not in result["genres"]
    assert "Metalcore" in result["genres"]


def test_spot_check_nine_inch_nails_industrial_parent_removed():
    result = finalise_genres(["Industrial", "Industrial Rock", "Industrial Metal"])
    assert "Industrial" not in result["core_genres"]
    assert any(g in result["core_genres"] for g in ("Industrial Rock", "Industrial Metal"))


def test_spot_check_metallica_heavy_metal_and_hard_rock_dropped():
    result = finalise_genres(["Thrash Metal", "Speed Metal", "Heavy Metal", "Hard Rock"])
    assert "Heavy Metal" not in result["core_genres"]
    assert "Hard Rock" not in result["core_genres"]
    assert "Thrash Metal" in result["core_genres"]


def test_spot_check_rhcp_funk_metal_requires_track_or_album_scope():
    result = select_album_or_track_genres(
        {
            "musicbrainz@artist": ["Funk Metal", "Funk Rock"],
            "discogs_genre@album": ["Rock"],
        },
        max_genres=3,
    )
    assert "Funk Metal" not in result["genres"]


def test_spot_check_saltatio_mortis_classical_requires_track_scope():
    result = select_album_or_track_genres(
        {"musicbrainz@artist": ["Classical"]},
        max_genres=3,
    )
    assert "Classical" not in result["genres"]


def test_spot_check_pentatonix_children_and_a_cappella_vocabulary():
    vocab = _vocab()
    assert vocab.classify("A Cappella").canonical == "a_cappella"
    assert vocab.classify("Children's Music").canonical == "childrens_music"
    result = finalise_genres(
        ["A Cappella", "Pop", "Holiday"],
        row={"title": "Silent Night", "album": "A Pentatonix Christmas"},
        release_types=("Album",),
    )
    assert "A Cappella" in result["core_genres"]
    assert "Pop" in result["core_genres"]
    assert "Christmas" in result["markers"]
    assert "Holiday" not in result["core_genres"]


def test_spot_check_caligula_cover_tag_without_flag_is_dropped():
    result = run_genre_pipeline(
        {
            "musicbrainz@track": ["Progressive Metal", "Cover"],
            "discogs_style@album": [{"name": "Progressive Metal", "genres": ["Rock"]}],
        },
        max_genres=3,
        row={"title": "A Gift to Afterthought", "is_cover": 0, "is_live": 0, "is_acoustic": 0},
    )
    assert "Cover" not in result["genres"]
    assert "Progressive Metal" in result["genres"]

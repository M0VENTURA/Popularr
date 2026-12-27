"""Similar-track playlist builder: seeds, scoring, diversity and route."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session
from services.playlists.similar_track_playlist_service import (
    _bpm_similarity,
    find_similar_tracks,
)


def _insert_rows(rows: list[dict]) -> None:
    with db_session() as session:
        for row in rows:
            session.execute(
                text(
                    "INSERT INTO tracks "
                    "(id, title, artist, album_artist, album, genres, mood, "
                    " mood_confidence, bpm, danceability, year, release_year, "
                    " stars, final_score, duration, file_path) "
                    "VALUES (:id, :title, :artist, :album_artist, :album, :genres, "
                    " :mood, :mood_confidence, :bpm, :danceability, :year, :release_year, "
                    " :stars, :final_score, :duration, :file_path)"
                ),
                row,
            )
        session.commit()


def _seed_tracks() -> None:
    from db.models import Track
    from db.engine import get_engine

    Track.__table__.create(get_engine(), checkfirst=True)
    with db_session() as session:
        session.execute(text("DELETE FROM tracks"))
        session.commit()
    _insert_rows([
        {
            "id": "seed-1",
            "title": "Seed Rock",
            "artist": "Band A",
            "album_artist": "Band A",
            "album": "Seed Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 5,
            "final_score": 80,
            "duration": 210,
            "file_path": "/music/Band A/Seed/01.mp3",
        },
        {
            "id": "similar-1",
            "title": "Close Match",
            "artist": "Band B",
            "album_artist": "Band B",
            "album": "Other Album",
            "genres": "Rock, Alternative Rock, Indie Rock",
            "mood": "Energetic",
            "mood_confidence": 0.95,
            "bpm": 125,
            "danceability": 0.62,
            "year": "2001",
            "release_year": 2001,
            "stars": 4,
            "final_score": 65,
            "duration": 200,
            "file_path": "/music/Band B/Other/01.mp3",
        },
        {
            "id": "similar-2",
            "title": "Same Artist Match",
            "artist": "Band A",
            "album_artist": "Band A",
            "album": "Seed Album",
            "genres": "Rock",
            "mood": "Energetic",
            "mood_confidence": 0.8,
            "bpm": 118,
            "danceability": 0.58,
            "year": "2001",
            "release_year": 2001,
            "stars": 5,
            "final_score": 75,
            "duration": 190,
            "file_path": "/music/Band A/Seed/02.mp3",
        },
        {
            "id": "unrelated-1",
            "title": "Far Away",
            "artist": "Band C",
            "album_artist": "Band C",
            "album": "Other",
            "genres": "Jazz",
            "mood": "Calm",
            "mood_confidence": 0.9,
            "bpm": 60,
            "danceability": 0.2,
            "year": "1990",
            "release_year": 1990,
            "stars": 3,
            "final_score": 40,
            "duration": 300,
            "file_path": "/music/Band C/Other/01.mp3",
        },
    ])


def test_discovery_excludes_seed_artists_by_default():
    _seed_tracks()
    result = find_similar_tracks(["seed-1"], limit=10)

    assert result["mode"] == "discovery"
    assert result["filters"]["exclude_seed_artists"] is True
    assert result["count"] == 1
    assert [track["id"] for track in result["tracks"]] == ["similar-1"]
    assert all(track["id"] != "seed-1" for track in result["tracks"])
    assert result["tracks"][0]["matched_seed_id"] == "seed-1"


def test_deep_cut_allows_seed_artist_but_ranks_similar_first():
    _seed_tracks()
    result = find_similar_tracks(["seed-1"], limit=10, mix_mode="deep_cut")

    assert result["count"] == 2
    assert [track["id"] for track in result["tracks"]] == ["similar-1", "similar-2"]
    assert result["tracks"][0]["score"] > result["tracks"][1]["score"]


def test_similar_tracks_supports_five_seeds_and_rejects_too_many():
    _seed_tracks()
    with pytest.raises(ValueError, match="at most five"):
        find_similar_tracks(["seed-1", "seed-2", "seed-3", "seed-4", "seed-5", "seed-6"])


async def test_similar_tracks_route_returns_library_matches(client):
    _seed_tracks()
    resp = await client.post(
        "/api/playlists/similar-tracks",
        json={"seed_ids": ["seed-1"], "limit": 10},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["success"] is True
    assert data["mode"] == "discovery"
    assert data["count"] == 1
    assert data["tracks"][0]["id"] == "similar-1"


async def test_similar_tracks_route_accepts_mix_mode(client):
    _seed_tracks()
    resp = await client.post(
        "/api/playlists/similar-tracks",
        json={"seed_ids": ["seed-1"], "limit": 10, "mix_mode": "deep_cut"},
    )
    assert resp.status_code == 200
    data = await resp.get_json()
    assert data["mode"] == "deep_cut"
    assert data["count"] == 2


def test_genre_specificity_outweighs_generic_overlap():
    _seed_tracks()
    _insert_rows([
        {
            "id": "specific-1",
            "title": "Specific Match",
            "artist": "Band D",
            "album_artist": "Band D",
            "album": "Specific Album",
            "genres": "Gothic Metal",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": "/music/Band D/Specific/01.mp3",
        },
        {
            "id": "generic-1",
            "title": "Generic Match",
            "artist": "Band E",
            "album_artist": "Band E",
            "album": "Generic Album",
            "genres": "Metal",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": "/music/Band E/Generic/01.mp3",
        },
    ])
    # Seed with both a specific and a generic genre.
    with db_session() as session:
        session.execute(
            text("UPDATE tracks SET genres = :genres WHERE id = 'seed-1'"),
            {"genres": "Gothic Metal, Metal"},
        )
        session.commit()

    result = find_similar_tracks(["seed-1"], limit=10)
    by_id = {track["id"]: track for track in result["tracks"]}
    assert by_id["specific-1"]["score"] > by_id["generic-1"]["score"]


def test_four_and_five_star_tracks_are_prioritised_over_better_low_star_matches():
    _seed_tracks()
    with db_session() as session:
        session.execute(text("DELETE FROM tracks WHERE id <> 'seed-1'"))
        session.commit()
    _insert_rows([
        {
            "id": "low-star-close",
            "title": "Perfect Low Star Match",
            "artist": "Band Low",
            "album_artist": "Band Low",
            "album": "Low Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 2,
            "final_score": 95,
            "duration": 200,
            "file_path": "/music/Band Low/Low/01.mp3",
        },
        {
            "id": "five-star-weaker",
            "title": "Five Star Slightly Weaker Match",
            "artist": "Band High",
            "album_artist": "Band High",
            "album": "High Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2012",
            "release_year": 2012,
            "stars": 5,
            "final_score": 50,
            "duration": 200,
            "file_path": "/music/Band High/High/01.mp3",
        },
    ])

    result = find_similar_tracks(["seed-1"], limit=2)
    assert [track["id"] for track in result["tracks"]] == [
        "five-star-weaker",
        "low-star-close",
    ], "4–5★ tracks must lead; lower-star matches fill only leftover slots"


def test_bpm_half_and_double_time_are_high_similarity():
    assert _bpm_similarity(90, 180) == 1.0
    assert _bpm_similarity(90, 45) == 1.0
    assert _bpm_similarity(120, 125) == 1.0
    assert _bpm_similarity(120, 200) < 1.0


def test_artist_and_album_caps_apply():
    _seed_tracks()
    rows = []
    for index in range(4):
        rows.append({
            "id": f"band-d-{index}",
            "title": f"Band D Song {index}",
            "artist": "Band D",
            "album_artist": "Band D",
            "album": f"Band D Album {index // 2}",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": f"/music/Band D/Album {index // 2}/{index}.mp3",
        })
    for index in range(3):
        rows.append({
            "id": f"band-e-{index}",
            "title": f"Band E Song {index}",
            "artist": "Band E",
            "album_artist": "Band E",
            "album": "Band E Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": f"/music/Band E/Album/{index}.mp3",
        })
    _insert_rows(rows)

    result = find_similar_tracks(["seed-1"], limit=20)
    artists = [track["artist"] for track in result["tracks"]]
    assert artists.count("Band D") <= 2
    assert artists.count("Band E") <= 1


def test_variant_titles_are_deduplicated():
    _seed_tracks()
    _insert_rows([
        {
            "id": "variant-live",
            "title": "Close Match (Live)",
            "artist": "Band B",
            "album_artist": "Band B",
            "album": "Live Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 125,
            "danceability": 0.62,
            "year": "2001",
            "release_year": 2001,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": "/music/Band B/Live/01.mp3",
        },
        {
            "id": "variant-remix",
            "title": "Close Match - Band B Remix",
            "artist": "Band B",
            "album_artist": "Band B",
            "album": "Remix Album",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 125,
            "danceability": 0.62,
            "year": "2001",
            "release_year": 2001,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": "/music/Band B/Remix/01.mp3",
        },
    ])

    result = find_similar_tracks(["seed-1"], limit=20)
    close_matches = [
        track for track in result["tracks"]
        if str(track["title"]).casefold().startswith("close match")
    ]
    assert len(close_matches) == 1


def test_round_robin_keeps_each_seed_represented():
    _seed_tracks()
    _insert_rows([
        {
            "id": "seed-2",
            "title": "Seed Jazz",
            "artist": "Band Z",
            "album_artist": "Band Z",
            "album": "Jazz Album",
            "genres": "Jazz",
            "mood": "Calm",
            "mood_confidence": 0.9,
            "bpm": 60,
            "danceability": 0.2,
            "year": "1990",
            "release_year": 1990,
            "stars": 5,
            "final_score": 80,
            "duration": 240,
            "file_path": "/music/Band Z/Jazz/01.mp3",
        },
        {
            "id": "jazz-match",
            "title": "Jazz Match",
            "artist": "Band Y",
            "album_artist": "Band Y",
            "album": "Jazz Other",
            "genres": "Jazz",
            "mood": "Calm",
            "mood_confidence": 0.9,
            "bpm": 60,
            "danceability": 0.2,
            "year": "1990",
            "release_year": 1990,
            "stars": 4,
            "final_score": 60,
            "duration": 240,
            "file_path": "/music/Band Y/Jazz/01.mp3",
        },
    ])
    for index in range(5):
        _insert_rows([{
            "id": f"rock-{index}",
            "title": f"Rock Match {index}",
            "artist": f"Rock Band {index}",
            "album_artist": f"Rock Band {index}",
            "album": f"Rock Album {index}",
            "genres": "Rock, Alternative Rock",
            "mood": "Energetic",
            "mood_confidence": 0.9,
            "bpm": 120,
            "danceability": 0.6,
            "year": "2000",
            "release_year": 2000,
            "stars": 4,
            "final_score": 60,
            "duration": 200,
            "file_path": f"/music/Rock Band {index}/Album/{index}.mp3",
        }])

    result = find_similar_tracks(["seed-1", "seed-2"], limit=4)
    ids = [track["id"] for track in result["tracks"]]
    assert "jazz-match" in ids, ids


def test_playlists_page_exposes_similar_builder_and_downloads_link():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    html = (root / "test_site/templates/Playlists/index.html").read_text(encoding="utf-8")
    js = (root / "test_site/static/js/pages/playlists.js").read_text(encoding="utf-8")
    assert 'data-action="playlists-similar-open"' in html
    assert 'id="similarTracksModal"' in html
    assert 'id="similarMixMode"' in html
    assert 'href="/downloads/monitor#playlists"' in html
    assert "/api/playlists/similar-tracks" in js
    assert "mix_mode" in js
    assert "playlists-similar-create" in js

"""Similar-track playlist builder: seeds, scoring and route."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from db.engine import db_session
from services.playlists.similar_track_playlist_service import find_similar_tracks


def _seed_tracks() -> None:
    from db.models import Track
    from db.engine import get_engine

    Track.__table__.create(get_engine(), checkfirst=True)
    rows = [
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
    ]
    with db_session() as session:
        session.execute(text("DELETE FROM tracks"))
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


def test_similar_tracks_rank_seed_excluded_and_related_first():
    _seed_tracks()
    result = find_similar_tracks(["seed-1"], limit=10)

    assert result["count"] == 2
    assert [track["id"] for track in result["tracks"]] == ["similar-1", "similar-2"]
    assert all(track["id"] != "seed-1" for track in result["tracks"])
    assert result["tracks"][0]["matched_seed_id"] == "seed-1"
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
    assert data["count"] == 2
    assert data["tracks"][0]["id"] == "similar-1"


def test_playlists_page_exposes_similar_builder_and_downloads_link():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    html = (root / "test_site/templates/Playlists/index.html").read_text(encoding="utf-8")
    js = (root / "test_site/static/js/pages/playlists.js").read_text(encoding="utf-8")
    assert 'data-action="playlists-similar-open"' in html
    assert 'id="similarTracksModal"' in html
    assert 'href="/downloads/monitor#playlists"' in html
    assert "/api/playlists/similar-tracks" in js
    assert "playlists-similar-create" in js

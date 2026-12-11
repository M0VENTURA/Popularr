"""Automatic MusicBrainz recommendation for album-sized folders.

Reported: "Ones that have more than 6 tracks in the folder should do a
musicbrainz lookup automatically and recommend a match to be imported."

The old ``/auto-match`` wrapper ignored the folder and returned release-GROUP
ids, which cannot be scored (``get_release_tracks`` / ``score_folder_match``
need a concrete RELEASE). ``auto_recommend_folder_match`` resolves each group
candidate to a release, scores it, and returns the best above the shared 0.75
confidence bar. It is READ-ONLY — nothing is associated until the user applies.
"""

from __future__ import annotations

import pathlib

import services.downloads.download_matching_service as svc

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
MONITOR_JS = REPO_ROOT / "test_site" / "static" / "js" / "pages" / "monitor.js"


def _no_search(*args, **kwargs):
    raise AssertionError("MusicBrainz must not be searched for a non-album folder")


def test_six_or_fewer_tracks_is_not_recommended(monkeypatch):
    monkeypatch.setattr(svc, "match_folder_group_with_musicbrainz", _no_search)

    result = svc.auto_recommend_folder_match(
        "/downloads/ep", artist="Artist", album="EP", audio_count=6,
        folder_tracks=[{"title": "One"}],
    )

    assert result == {"success": True, "recommendation": None, "reason": "too_few_tracks"}


def test_a_missing_album_is_not_searched(monkeypatch):
    monkeypatch.setattr(svc, "match_folder_group_with_musicbrainz", _no_search)

    result = svc.auto_recommend_folder_match(
        "/downloads/x", artist="Artist", album="", audio_count=10,
        folder_tracks=[{"title": "One"}],
    )

    assert result["reason"] == "no_album"


def test_candidates_are_resolved_to_concrete_releases(monkeypatch):
    calls = {}

    monkeypatch.setattr(
        svc,
        "match_folder_group_with_musicbrainz",
        lambda *a, **k: {
            "success": True,
            "candidates": [
                {"id": "group-1", "title": "Album", "artist": "Artist",
                 "source": "musicbrainz"}
            ],
        },
    )

    def resolve_release_id(group_id, expected_track_count=None):
        calls["resolve"] = (group_id, expected_track_count)
        return "release-1"

    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.resolve_release_id",
        resolve_release_id,
    )

    def suggest_auto_match(artist, album, candidates, folder_tracks):
        calls["suggest"] = candidates
        return {
            "release_id": "release-1",
            "release_group_mbid": "group-1",
            "title": "Album",
            "artist": "Artist",
            "date": "2020-01-01",
            "auto_match_confidence": 0.91,
            "match_details": {"matched": 10, "total": 10},
        }

    monkeypatch.setattr(
        "services.downloads.match_engine.suggest_auto_match", suggest_auto_match
    )

    result = svc.auto_recommend_folder_match(
        "/downloads/album", artist="Artist", album="Album", audio_count=10,
        folder_tracks=[{"title": "One"}],
    )

    assert result["success"] is True
    recommendation = result["recommendation"]
    assert recommendation["release_mbid"] == "release-1"
    assert recommendation["release_group_mbid"] == "group-1"
    assert recommendation["score"] == 0.91
    assert recommendation["audio_count"] == 10

    assert calls["resolve"] == ("group-1", 10)
    # The scorer must receive the CONCRETE id, with the group id retained.
    assert calls["suggest"][0]["id"] == "release-1"
    assert calls["suggest"][0]["release_group_mbid"] == "group-1"


def test_below_threshold_returns_no_recommendation(monkeypatch):
    monkeypatch.setattr(
        svc,
        "match_folder_group_with_musicbrainz",
        lambda *a, **k: {
            "success": True,
            "candidates": [{"id": "group-1", "title": "Album", "source": "musicbrainz"}],
        },
    )
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.resolve_release_id",
        lambda *a, **k: "release-1",
    )
    monkeypatch.setattr(
        "services.downloads.match_engine.suggest_auto_match",
        lambda *a, **k: None,
    )

    result = svc.auto_recommend_folder_match(
        "/downloads/album", artist="Artist", album="Album", audio_count=10,
        folder_tracks=[{"title": "One"}],
    )

    assert result == {"success": True, "recommendation": None, "reason": "below_threshold"}


async def test_route_passes_folder_tracks_and_returns_the_recommendation(client, monkeypatch):
    from routes import downloads as routes

    captured = {}

    def fake_auto_recommend(folder_path, **kwargs):
        captured["folder_path"] = folder_path
        captured.update(kwargs)
        return {
            "success": True,
            "recommendation": {
                "release_mbid": "release-1",
                "audio_count": kwargs.get("audio_count"),
            },
        }

    monkeypatch.setattr(routes, "auto_recommend_folder_match", fake_auto_recommend)

    response = await client.post(
        "/api/downloads/folder/Some%20Artist/auto-recommend",
        json={
            "audio_count": 9,
            "artist": "Artist",
            "album": "Album",
            "track_titles": ["One", "Two"],
        },
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data["recommendation"]["audio_count"] == 9
    assert captured["folder_path"] == "Some Artist"
    assert captured["folder_tracks"] == [{"title": "One"}, {"title": "Two"}]


def test_monitor_only_recommends_album_sized_folders_and_never_auto_applies():
    source = MONITOR_JS.read_text(encoding="utf-8")

    assert "auto-recommend" in source
    assert "folder.audio_count > 6" in source, (
        "the lookup must be gated to folders with more than six audio files"
    )
    assert "FOLDER_SUGGESTION_CONCURRENCY = 2" in source, (
        "the poll must not fire an unbounded burst of MusicBrainz requests"
    )
    assert "folder-suggestion-apply" in source, (
        "a suggestion needs an explicit apply action — nothing moves on its own"
    )
    # The recommendation is staged/confirmed through the SAME endpoints as the
    # manual flow, so a suggestion cannot invent an import path of its own.
    assert "/api/downloads/folder/associate" in source
    assert "/api/downloads/confirm-match" in source


def test_folder_rows_surface_the_in_collection_verdict():
    source = MONITOR_JS.read_text(encoding="utf-8")
    assert "folder.in_library" in source
    assert "In collection" in source
    assert "in_library_count" in source

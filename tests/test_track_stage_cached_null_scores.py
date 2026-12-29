"""Cached track scoring must tolerate NULL score columns."""

from __future__ import annotations

from datetime import datetime, timezone


def test_cached_scoring_treats_null_scores_as_zero(monkeypatch):
    import services.popularity.stages.track_stage as ts

    class FakeMB:
        def get_suggested_mbid(self, *a, **k):
            return "", 0.0

        def lookup_recording_metadata(self, *a, **k):
            return {}

        def get_recording_genres(self, *a, **k):
            return []

    persisted: dict = {}
    now = datetime.now(timezone.utc)
    track = {
        "id": "t1",
        "artist": "Muse",
        "album_artist": "Muse",
        "album": "Absolution",
        "title": "Time Is Running Out",
        "final_score": 70.0,
        "raw_score": 70.0,
        "popularity": 70.0,
        "lastfm_listeners": 5000,
        "listenbrainz_listens": 1000,
        "listenbrainz_users": 100,
        "lastfm_score": None,
        "listenbrainz_score": None,
        "age_score": None,
        "lastfm_last_updated": now,
        "listenbrainz_last_updated": now,
        "single_detection_last_updated": now,
    }

    monkeypatch.setattr(ts, "get_shared_mb_service", lambda *a, **k: FakeMB())
    monkeypatch.setattr(ts, "get_shared_mb_client", lambda *a, **k: FakeMB())
    monkeypatch.setattr(ts, "ListenBrainzClient", lambda *a, **k: None)
    monkeypatch.setattr(ts, "LastFmClient", lambda *a, **k: None)
    monkeypatch.setattr(ts, "get_aggregated_lastfm_popularity", lambda *a, **k: {})
    monkeypatch.setattr(ts, "get_search_aggregated_lastfm_popularity", lambda *a, **k: {})
    monkeypatch.setattr(ts, "get_aggregated_listenbrainz_popularity", lambda *a, **k: {})
    monkeypatch.setattr(
        ts,
        "detect_single_for_track",
        lambda **kw: {
            "is_single": False,
            "confidence": "low",
            "confidence_score": 0.0,
            "single_status": "none",
            "sources": [],
            "reasons": [],
        },
    )
    monkeypatch.setattr(
        ts,
        "insert_or_update_track",
        lambda track_id, row: persisted.update(row),
    )

    ts.process_track(
        track=track,
        track_context={
            "artist": "Muse",
            "album": "Absolution",
            "lastfm_title": "Time Is Running Out",
        },
        album_context={
            "artist": "Muse",
            "album": "Absolution",
            "tracks": [track],
            "is_live_album": False,
        },
        album_result={"detected_album_type": "album", "is_heterogeneous": False},
        options={},
    )

    assert persisted.get("lastfm_score") == 0.0
    assert persisted.get("listenbrainz_score") == 0.0

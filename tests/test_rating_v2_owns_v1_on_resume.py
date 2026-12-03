"""V1 must never rate when V2 owns ratings, especially on a resumed scan."""

from __future__ import annotations


def _album():
    return [{
        "track_id": "t1", "album": "Album", "title": "Song",
        "stars": 5, "popularity_score": 90.0, "lastfm_listeners": 10_000,
    }]


def test_v1_is_skipped_when_v2_is_enabled(monkeypatch):
    import helpers.config_helpers as config_helpers
    from services.popularity.stages.finalise_stage import post_album_star_ratings

    monkeypatch.setattr(
        config_helpers, "get_rating_v2_config", lambda *a, **k: {"enabled": True}
    )
    result = post_album_star_ratings(
        album_results=_album(), artist="Artist", artist_scores=[], options={}
    )
    assert result["star_ratings"] == 0
    assert result["navidrome_synced"] == 0


def test_v1_is_skipped_when_the_v2_config_cannot_be_read(monkeypatch):
    import helpers.config_helpers as config_helpers
    from services.popularity.stages.finalise_stage import post_album_star_ratings

    def _boom(*_a, **_k):
        raise RuntimeError("database unavailable (recovering from a restart)")

    monkeypatch.setattr(config_helpers, "get_rating_v2_config", _boom)
    result = post_album_star_ratings(
        album_results=_album(), artist="Artist", artist_scores=[], options={}
    )
    assert result["star_ratings"] == 0, (
        "an unreadable V2 config must fail closed to V2, not run V1"
    )

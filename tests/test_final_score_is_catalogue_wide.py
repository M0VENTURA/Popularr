"""``final_score`` must stay the raw, cross-album popularity.

Album-relative normalization may raise a modest track's star tier, but it must
not change the score used to compare tracks from different albums.
"""

from __future__ import annotations

from services.popularity import scan_stage_runner as runner


def _track(track_id: str, raw: float, album: str = "Album") -> dict:
    return {
        "track_id": track_id,
        "album": album,
        "_raw_combined": raw,
        "final_score": raw,
        "popularity_score": 0.0,
        "popularity": 0.0,
    }


def test_album_normalization_leaves_final_score_raw(monkeypatch):
    monkeypatch.setattr(runner, "_persist_album_relative_scores", lambda rows: None)
    tracks = [
        _track("hit", 95.0),
        _track("mid", 60.0),
        _track("deep", 20.0),
    ]

    runner._apply_album_relative_normalization(tracks)

    assert [t["final_score"] for t in tracks] == [95.0, 60.0, 20.0]
    # The relative column still moves for the star decision.
    assert tracks[0]["popularity_score"] > tracks[1]["popularity_score"] > tracks[2]["popularity_score"]
    assert tracks[0]["popularity"] == tracks[0]["popularity_score"]


def test_a_lower_activity_track_cannot_gain_a_higher_final_score(monkeypatch):
    monkeypatch.setattr(runner, "_persist_album_relative_scores", lambda rows: None)
    # Two albums with different shapes: normalization makes the first album's
    # leader huge, but it must not lift its weakest track above the second
    # album's leader.
    album_a = [_track("a1", 99.0, "A"), _track("a2", 97.0, "A"), _track("a3", 1.0, "A")]
    album_b = [_track("b1", 80.0, "B"), _track("b2", 79.0, "B"), _track("b3", 78.0, "B")]
    runner._apply_album_relative_normalization(album_a)
    runner._apply_album_relative_normalization(album_b)

    a_weak = next(t for t in album_a if t["track_id"] == "a3")
    b_leader = next(t for t in album_b if t["track_id"] == "b1")
    assert a_weak["final_score"] < b_leader["final_score"]
    # Stars still see the album-relative shape.
    a_leader = next(t for t in album_a if t["track_id"] == "a1")
    assert a_leader["popularity_score"] > a_weak["popularity_score"]


def test_persistence_writes_the_two_columns_separately():
    import inspect

    source = inspect.getsource(runner._persist_album_relative_scores)
    assert "popularity = :p, final_score = :f" in source

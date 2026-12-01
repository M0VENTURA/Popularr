"""The album-summary read model combines the two background findings."""

from __future__ import annotations

from services.metadata import album_summary_service as summary
from services.metadata import album_missing_service as missing


def test_it_returns_both_findings_and_counts(monkeypatch):
    monkeypatch.setattr(
        missing, "get_missing_tracks_from_db",
        lambda artist, album: {
            "missing_tracks": [{"title": "Gone"}],
            "missing_count": 1,
        },
    )
    monkeypatch.setattr(
        missing, "find_duplicate_tracks",
        lambda artist, album, release_mbid="": {
            "duplicates": [{"title": "Twice", "count": 2}],
            "duplicate_group_count": 1,
        },
    )

    out = summary.build_album_summary("Artist", "Album", "rel-1")

    assert out["missing_count"] == 1
    assert out["duplicate_count"] == 1
    assert out["missing"]["missing_tracks"][0]["title"] == "Gone"
    assert out["duplicates"]["duplicates"][0]["count"] == 2
    assert "health" in out
    assert "path_mismatch_count" in out["health"]
    assert "release_group_count" in out["health"]

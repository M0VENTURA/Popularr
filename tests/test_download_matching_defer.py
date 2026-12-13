"""Automatic queue MusicBrainz matching stands down during a scan."""

from __future__ import annotations


def test_auto_match_defers_while_a_scan_runs(monkeypatch):
    from services.downloads import download_matching_service as dm

    called: list[int] = []
    monkeypatch.setattr(
        dm,
        "match_folder_group_with_musicbrainz",
        lambda *_a, **_k: called.append(1) or {},
    )
    monkeypatch.setattr(
        "services.scanning.scan_activity.scan_is_running", lambda: True
    )

    result = dm.search_and_update_musicbrainz(1, "Artist", "Title", "Album")

    assert result["deferred"] is True
    assert result["success"] is False
    assert called == [], "the deferred match still called MusicBrainz"

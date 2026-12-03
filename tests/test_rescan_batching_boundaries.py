"""Rescan requests batch at the scan-unit boundary, not per album/playlist.

The collection asked for: hold rescan requests until the end of the processing
unit — the end of an album for an album-only scan, the end of an artist for an
artist or full-library scan — instead of firing after each playlist update.
"""

from __future__ import annotations

import services.scanning.navidrome_rescan_service as rs
import services.scanning.pipeline as scanning_pipeline
import services.scanning.pipelines.album_pipeline as album_pipeline
import services.popularity.pipeline as popularity_pipeline


def _install_recorder(monkeypatch):
    rs.reset_rescan_state()
    calls: list[str] = []

    def _record(reason: str = "metadata save") -> bool:
        calls.append(reason)
        return True

    monkeypatch.setattr(rs, "request_rescan", _record)
    return calls


def test_an_artist_scan_sends_one_rescan_at_the_artist_boundary(monkeypatch):
    calls = _install_recorder(monkeypatch)

    def _fake_inner(*_args, **_kwargs):
        # Several writes plus a nested flush during the artist's pass.
        rs.mark_rescan_required("album tag write")
        rs.mark_rescan_required("playlist update")
        rs.flush_rescan_if_required("album finalise")  # must NOT send yet
        assert calls == [], "a rescan fired before the artist finished"

    monkeypatch.setattr(
        scanning_pipeline, "_run_artist_scan_pipeline_inner", _fake_inner
    )
    scanning_pipeline.run_artist_scan_pipeline("Boundary Artist")

    assert len(calls) == 1, f"expected one rescan at the artist boundary, got {calls}"


def test_an_album_scan_sends_one_rescan_at_the_album_boundary(monkeypatch):
    calls = _install_recorder(monkeypatch)

    monkeypatch.setattr(album_pipeline, "lookup_artist_id", lambda _name: None)
    monkeypatch.setattr(album_pipeline, "lookup_track_artist_count", lambda _name: 1)

    def _fake_popularity(**_kwargs):
        rs.mark_rescan_required("rating tags")
        rs.flush_rescan_if_required("album finalise")  # must NOT send yet
        assert calls == [], "a rescan fired before the album finished"
        return {"albums_processed": 1}

    monkeypatch.setattr(
        popularity_pipeline, "run_popularity_scan", _fake_popularity
    )
    album_pipeline.run_album_pipeline("Boundary Artist", "Boundary Album")

    assert len(calls) == 1, f"expected one rescan at the album boundary, got {calls}"

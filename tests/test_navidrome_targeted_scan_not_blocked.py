"""A targeted Navidrome import must not wait for an unrelated scan."""

from __future__ import annotations

import threading

from routes.scan_routes import artist_album as routes


def test_navidrome_album_scan_starts_while_another_scan_holds_the_global_lock(monkeypatch):
    from services.scanning import runtime_state
    from services.scanning.scan_start_lock import (
        release_scan_start_lock,
        try_acquire_scan_start_lock,
    )

    runtime_state.clear_runtime("navidrome")
    assert try_acquire_scan_start_lock(), "could not simulate a running scan"
    ran: list[str] = []
    monkeypatch.setattr(routes, "run_async", lambda target: target())
    try:
        assert routes._launch_navidrome_guarded(lambda: ran.append("album")) is True
    finally:
        release_scan_start_lock()
        runtime_state.clear_runtime("navidrome")
    assert ran == ["album"]


def test_duplicate_targeted_navidrome_scan_is_still_refused(monkeypatch):
    from services.scanning import runtime_state

    runtime_state.set_runtime(
        "navidrome", {"thread": threading.current_thread(), "type": "test"}
    )
    try:
        assert routes._launch_navidrome_guarded(lambda: None) is False
    finally:
        runtime_state.clear_runtime("navidrome")


def test_targeted_imports_defer_while_rating_v2_is_running(monkeypatch):
    import services.popularity.rating_v2.jobs as jobs
    from services.scanning.pipelines import navidrome_targeted_pipeline as targeted

    monkeypatch.setattr(jobs, "is_rating_v2_running", lambda: True)
    resolved: list[str] = []
    monkeypatch.setattr(
        targeted,
        "_resolve_artist_id",
        lambda artist: resolved.append(artist) or "artist-id",
    )
    monkeypatch.setattr(targeted, "log_unified", lambda *a, **k: None)

    artist_result = targeted.run_navidrome_artist_pipeline("Artist")
    album_result = targeted.run_navidrome_album_pipeline("Artist", "Album")

    assert artist_result["deferred"] is True
    assert "Rating V2" in artist_result["reason"]
    assert album_result["deferred"] is True
    assert album_result["album"] == "Album"
    assert resolved == [], "must defer before touching Navidrome"

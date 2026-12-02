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

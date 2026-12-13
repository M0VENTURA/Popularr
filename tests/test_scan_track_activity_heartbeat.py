"""Each real track start counts as scanner progress."""

from __future__ import annotations

from services.popularity import scan_stage_runner as mod


def test_every_track_start_touches_activity(monkeypatch):
    monkeypatch.setattr(
        mod, "process_track", lambda **_kwargs: {"track_id": "t", "stars": 3}
    )
    monkeypatch.setattr(
        mod._scan_cancellation, "is_cancelled", lambda _artist: False
    )
    touches: list[int] = []
    jobs = [({"title": f"Track {i}"}, {}, {}, False) for i in range(5)]

    result = mod._execute_track_jobs_safely(
        jobs,
        max_workers=2,
        artist="A",
        album="B",
        on_activity=lambda: touches.append(1),
    )

    assert len(result) == 5
    assert len(touches) == 5, "a track start did not reset the stall watchdog"

"""Only tracks whose MB requests dropped are retried."""

from __future__ import annotations

import api_clients.musicbrainz_http as mb
from services.popularity import scan_stage_runner as mod


def _job(title: str):
    return ({"title": title}, {}, {}, False)


def test_a_track_with_a_dropped_mb_request_is_marked(monkeypatch):
    monkeypatch.setattr(mod, "process_track", lambda **_kwargs: {"track_id": "t1"})
    monkeypatch.setattr(
        mod._scan_cancellation, "is_cancelled", lambda _artist: False
    )
    monkeypatch.setattr(mb, "reset_thread_circuit_drop_count", lambda: None)
    monkeypatch.setattr(mb, "thread_circuit_drop_count", lambda: 1)

    result = mod._execute_track_jobs_safely(
        [_job("Track")], max_workers=1, artist="A", album="B"
    )

    assert result[0]["_mb_outage_dropped"] is True


def test_a_track_with_no_drop_is_not_marked(monkeypatch):
    monkeypatch.setattr(mod, "process_track", lambda **_kwargs: {"track_id": "t1"})
    monkeypatch.setattr(
        mod._scan_cancellation, "is_cancelled", lambda _artist: False
    )
    monkeypatch.setattr(mb, "reset_thread_circuit_drop_count", lambda: None)
    monkeypatch.setattr(mb, "thread_circuit_drop_count", lambda: 0)

    result = mod._execute_track_jobs_safely(
        [_job("Track")], max_workers=1, artist="A", album="B"
    )

    assert "_mb_outage_dropped" not in result[0]


def test_only_the_dropped_indices_are_replaced():
    full = [
        {"track_id": "a", "stars": 3},
        {"track_id": "b", "stars": 3},
        {"track_id": "c", "stars": 3},
    ]
    retry = [{"track_id": "b", "stars": 4}]

    merged = mod._merge_retry_track_results(full, retry, [1])

    assert [row["stars"] for row in merged] == [3, 4, 3]


def test_an_abandoned_retry_leaves_the_first_pass_untouched():
    full = [{"track_id": "a", "stars": 3}]

    merged = mod._merge_retry_track_results(
        full, {"ok": False, "abandoned": True}, [0]
    )

    assert merged is full
    assert merged[0]["stars"] == 3

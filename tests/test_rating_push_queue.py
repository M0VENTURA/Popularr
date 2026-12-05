"""Rating push queue: DB commit is decoupled from Navidrome delivery."""

from __future__ import annotations

from services.navidrome import rating_push_queue as queue


def test_enqueue_and_drain_clears_successes(db_session, monkeypatch):
    import services.navidrome.rating_sync_service as sync

    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [object()])
    monkeypatch.setattr(sync, "rating_status_for_track", lambda clients, tid, stars: "ok")
    queue.enqueue_many([("q1", 4), ("q2", 5)])
    result = queue.drain(limit=10, workers=2)
    assert result["pushed"] == 2
    assert queue.backlog_count() == 0


def test_failed_push_stays_in_backlog(db_session, monkeypatch):
    import services.navidrome.rating_sync_service as sync

    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [object()])
    monkeypatch.setattr(
        sync, "rating_status_for_track",
        lambda clients, tid, stars: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    queue.enqueue_many([("q3", 3)])
    result = queue.drain(limit=10, workers=1)
    assert result["retry"] == 1
    assert queue.backlog_count() == 1

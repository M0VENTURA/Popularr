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


def test_deferred_push_does_not_burn_retry_attempts(db_session, monkeypatch):
    import sqlalchemy
    import services.navidrome.import_gate as gate
    import services.navidrome.rating_sync_service as sync

    with db_session.begin():
        db_session.execute(sqlalchemy.text("DELETE FROM rating_push_queue"))
    monkeypatch.setattr(gate, "is_import_running", lambda: False)
    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [object()])
    monkeypatch.setattr(sync, "rating_status_for_track", lambda clients, tid, stars: "deferred")
    queue.enqueue_many([("q4", 4)])
    result = queue.drain(limit=10, workers=1)
    assert result["pushed"] == 0
    assert result["retry"] == 0
    assert result["deferred"] == 1
    assert queue.backlog_count() == 1
    with db_session.begin():
        row = db_session.execute(
            sqlalchemy.text(
                "SELECT attempts, status FROM rating_push_queue WHERE track_id='q4'"
            )
        ).fetchone()
    assert row is not None
    assert row[0] == 0, "a deferred (import gate) push must not count as an attempt"
    assert row[1] == "pending"


def test_drain_skips_entirely_while_import_running(db_session, monkeypatch):
    import sqlalchemy
    import services.navidrome.import_gate as gate
    import services.navidrome.rating_sync_service as sync

    with db_session.begin():
        db_session.execute(sqlalchemy.text("DELETE FROM rating_push_queue"))
    monkeypatch.setattr(gate, "is_import_running", lambda: True)
    called = {"status": 0}

    def _status(*args, **kwargs):
        called["status"] += 1
        return "ok"

    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [object()])
    monkeypatch.setattr(sync, "rating_status_for_track", _status)
    queue.enqueue_many([("q5", 5)])
    result = queue.drain(limit=10, workers=2)
    assert result["pushed"] == 0
    assert called["status"] == 0
    assert result["backlog"] == 1


def test_drain_stops_at_first_timeout_wave_and_defers_the_rest(
    db_session, monkeypatch
):
    import sqlalchemy
    import services.navidrome.rating_sync_service as sync

    with db_session.begin():
        db_session.execute(sqlalchemy.text("DELETE FROM rating_push_queue"))
    calls = {"n": 0}

    def _status(clients, tid, stars):
        calls["n"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [object()])
    monkeypatch.setattr(sync, "rating_status_for_track", _status)
    queue.enqueue_many([("w1", 4), ("w2", 4), ("w3", 4), ("w4", 4)])
    result = queue.drain(limit=10, workers=1)
    assert calls["n"] == 1, (
        "a timeout wave must stop the drain instead of timing out every row"
    )
    assert result["retry"] == 1
    assert result["backlog"] == 4


def test_drain_pauses_while_navidrome_scan_is_active(db_session, monkeypatch):
    import sqlalchemy
    import services.navidrome.import_gate as gate
    import services.navidrome.rating_sync_service as sync

    class _ScanningClient:
        def get_scan_status(self, timeout=30):
            return {
                "success": True,
                "scanning": True,
                "count": 100,
                "lastScan": "2026-12-30T20:52:20Z",
            }

    with db_session.begin():
        db_session.execute(sqlalchemy.text("DELETE FROM rating_push_queue"))
    monkeypatch.setattr(gate, "is_import_running", lambda: False)
    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [_ScanningClient()])
    called = {"n": 0}

    def _status(clients, tid, stars):
        called["n"] += 1
        return "ok"

    monkeypatch.setattr(sync, "rating_status_for_track", _status)
    queue.enqueue_many([("s1", 4)])
    result = queue.drain(limit=10, workers=1)
    assert result["pushed"] == 0
    assert result["backlog"] == 1
    assert called["n"] == 0, (
        "setRating must not be sent while Navidrome reports an active scan"
    )


def test_drain_pauses_when_scan_status_times_out(db_session, monkeypatch):
    import sqlalchemy
    import services.navidrome.import_gate as gate
    import services.navidrome.rating_sync_service as sync

    class _TimeoutClient:
        def get_scan_status(self, timeout=30):
            return {"success": False, "timeout": True, "error": "timed out"}

    with db_session.begin():
        db_session.execute(sqlalchemy.text("DELETE FROM rating_push_queue"))
    monkeypatch.setattr(gate, "is_import_running", lambda: False)
    monkeypatch.setattr(sync, "get_rating_sync_clients", lambda: [_TimeoutClient()])
    monkeypatch.setattr(
        sync, "rating_status_for_track",
        lambda clients, tid, stars: (_ for _ in ()).throw(
            AssertionError("rating push should be skipped")
        ),
    )
    queue.enqueue_many([("s2", 3)])
    result = queue.drain(limit=10, workers=1)
    assert result["pushed"] == 0
    assert result["backlog"] == 1

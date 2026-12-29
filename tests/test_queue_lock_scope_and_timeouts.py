"""Queue cycle lock scope, claim-before-process, and item timeout regressions."""

from __future__ import annotations

import time
from contextlib import contextmanager


def test_claims_are_released_before_processing(monkeypatch):
    """The cycle lock must NOT be held while an item processor runs."""
    import services.queue.queue_orchestrator as orch

    events: list[str] = []

    @contextmanager
    def _lock(**_kwargs):
        events.append("lock_enter")
        try:
            yield True
        finally:
            events.append("lock_exit")

    monkeypatch.setattr("services.queue.queue_lock.queue_cycle_lock", _lock)
    monkeypatch.setattr(orch, "_available_in_flight_slots", lambda _max: 5)
    monkeypatch.setattr(
        orch,
        "_get_ready_items",
        lambda limit: [
            {"id": 1, "status": "queued", "artist": "A", "title": "One"},
            {"id": 2, "status": "queued", "artist": "A", "title": "Two"},
        ],
    )
    monkeypatch.setattr(orch, "_should_process", lambda _item: True)
    monkeypatch.setattr(
        orch,
        "_claim_item",
        lambda item: {**dict(item), "status": "searching"},
    )
    monkeypatch.setattr(orch, "is_db_outage_error", lambda _err: False)
    monkeypatch.setattr(
        orch,
        "_still_claimed",
        lambda _qid: False,
    )

    def _process_claimed(claimed, processor):
        events.append(f"process:{claimed['id']}")
        return {"success": True, "queue_id": claimed["id"]}, 200

    monkeypatch.setattr(orch, "_process_claimed_item", _process_claimed)

    payload, status = orch.process_next_batch(limit=10, use_cycle_lock=True)

    assert status == 200
    assert payload["succeeded"] == 2
    assert events[0] == "lock_enter"
    assert events.index("lock_exit") < events.index("process:1")
    assert events.index("lock_exit") < events.index("process:2")


def test_a_timeout_marks_the_claimed_item_failed(monkeypatch):
    import services.queue.queue_orchestrator as orch

    monkeypatch.setattr(orch, "_ITEM_PROCESS_TIMEOUT_SECONDS", 0.05)

    def _slow(claimed, processor):
        time.sleep(0.25)
        return {"success": True}, 200

    monkeypatch.setattr(orch, "_process_claimed_item", _slow)
    failed_calls: list[tuple[dict, str]] = []
    monkeypatch.setattr(orch, "_still_claimed", lambda _qid: True)
    monkeypatch.setattr(
        orch,
        "_mark_failed",
        lambda item, error: failed_calls.append((dict(item), str(error))),
    )
    monkeypatch.setattr(orch, "is_db_outage_error", lambda _err: False)

    payload, status = orch._process_batch(
        outcomes=[
            {
                "kind": "claimed",
                "queue_id": 7,
                "item": {"id": 7, "artist": "A", "title": "T"},
            }
        ],
        processor=lambda _item: None,
        inter_item_delay_seconds=0,
        started_at=time.time(),
    )

    assert status == 200
    assert payload["failed"] == 1
    assert failed_calls and failed_calls[0][0]["id"] == 7
    assert "exceeded" in failed_calls[0][1]


def test_acquired_error_is_not_reported_as_contention(monkeypatch):
    """``"error"`` is truthy but means DB failure, not another owner."""
    import services.queue.queue_orchestrator as orch

    @contextmanager
    def _lock(**_kwargs):
        yield "error"

    monkeypatch.setattr("services.queue.queue_lock.queue_cycle_lock", _lock)
    monkeypatch.setattr(orch, "_available_in_flight_slots", lambda _max: 2)
    monkeypatch.setattr(orch, "_get_ready_items", lambda limit: [])
    try:
        from db.engine import reset_db_outage

        reset_db_outage()
    except Exception:
        pass

    payload, status = orch.process_next_batch(limit=5, use_cycle_lock=True)

    assert status == 200
    assert payload.get("reason") != "Another queue cycle is running"


def test_queue_maintenance_lock_uses_its_own_key():
    from services.queue import queue_lock

    assert queue_lock._MAINTENANCE_LOCK_KEY != queue_lock._LOCK_KEY

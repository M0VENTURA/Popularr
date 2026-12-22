"""Cross-process MusicBrainz request queue and priority dispatch."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from api_clients.musicbrainz_http import MusicBrainzHttpClient
from db.engine import db_session, get_engine
from db.repositories import musicbrainz_request_queue as repo
from db.schema import TABLES_TO_ENSURE
from services.enrichment import musicbrainz_request_dispatcher as mq
from services.foreground_priority import current_priority, foreground_mode, priority_mode


@pytest.fixture(autouse=True)
def _queue_table():
    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["musicbrainz_request_queue"]))
    with db_session() as session:
        session.execute(text("DELETE FROM musicbrainz_request_queue"))
        session.commit()
    mq.reset_for_tests()
    yield
    mq.reset_for_tests()
    with get_engine().begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS musicbrainz_request_queue"))


class _FakeClient:
    def __init__(self):
        self.calls = []

    def _get_direct(self, endpoint, *, params=None, timeout=None):
        self.calls.append((endpoint, params, current_priority()))
        return {"endpoint": endpoint, "ok": True}


def test_pending_requests_are_claimed_in_priority_order():
    repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)
    repo.enqueue("fg", priority=1, endpoint="release/fg", params="{}", timeout=1.0)

    client = _FakeClient()
    assert mq.process_next_request(client) is True

    assert client.calls[0][0] == "release/fg"
    assert client.calls[0][2] == 1
    done = repo.get_request("fg")
    assert done["status"] == "done"
    assert json.loads(done["result"])["endpoint"] == "release/fg"
    assert repo.get_request("bg")["status"] == "pending"


def test_only_one_request_is_claimed_globally_at_a_time():
    repo.enqueue("one", priority=3, endpoint="release/one", params="{}", timeout=1.0)
    repo.enqueue("two", priority=1, endpoint="release/two", params="{}", timeout=1.0)
    assert repo.claim_request("one") is True
    assert repo.claim_request("two") is False, (
        "a second process must not claim the next request while one is running"
    )
    assert repo.get_request("two")["status"] == "pending"


def test_cancelled_row_unwinds_the_running_request():
    import threading

    from services.scan_work_cancel import ScanWorkCancelled, wait_unless_cancelled

    repo.enqueue("cancel-me", priority=3, endpoint="release/slow", params="{}", timeout=1.0)
    started = threading.Event()
    raised = []

    class _SlowClient:
        def _get_direct(self, endpoint, *, params=None, timeout=None):
            started.set()
            try:
                wait_unless_cancelled(10.0)
            except ScanWorkCancelled as exc:
                raised.append(exc)
                raise
            return {}

    worker = threading.Thread(
        target=lambda: mq.process_next_request(_SlowClient()), daemon=True
    )
    worker.start()
    assert started.wait(2.0)
    repo.cancel_request("cancel-me")
    worker.join(timeout=3.0)
    assert not worker.is_alive(), "canceled queue request must unwind its wait"
    assert raised, "dispatcher must bind a cancellation token to the row"


def test_background_request_waits_while_breaker_is_open(monkeypatch):
    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "_breaker_open", lambda: True)
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 30.0)
    repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)

    client = _FakeClient()
    assert mq.process_next_request(client) is False
    assert client.calls == []
    assert repo.get_request("bg")["status"] == "pending"


def test_shared_client_round_trips_through_the_queue(monkeypatch):
    import services.enrichment.musicbrainz_request_dispatcher as dispatcher

    client = _FakeClient()
    shared = MusicBrainzHttpClient(enabled=True)
    shared._get_direct = client._get_direct

    # Dispatcher reuses the shared client; point it at our fake.
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_client",
        lambda: shared,
    )
    monkeypatch.setattr(
        dispatcher, "process_next_request",
        lambda client=None: _process_with(shared),
    )

    with foreground_mode(True):
        result = shared.get("release-group/", params={"query": "x"})

    assert result == {"endpoint": "release-group/", "ok": True}
    assert client.calls[0][2] == 1, "WebUI request must dispatch at priority 1"


def _process_with(fake):
    # Directly run the real dispatcher logic with the fake client.
    row = repo.peek_next_pending()
    assert row
    assert repo.claim_request(row["request_id"])
    with priority_mode(int(row["priority"])):
        result = fake._get_direct(
            row["endpoint"], params=json.loads(row["params"] or "{}"), timeout=row["timeout"]
        )
    repo.complete_request(row["request_id"], json.dumps(result))
    mq._signal(row["request_id"])
    return True

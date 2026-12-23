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


def test_discovery_priority_4_waits_behind_scan_priority_3():
    from services.foreground_priority import PRIORITY_BACKGROUND_RELEASE_DISCOVERY

    repo.enqueue(
        "discovery", priority=PRIORITY_BACKGROUND_RELEASE_DISCOVERY,
        endpoint="release-group/", params="{}", timeout=1.0,
    )
    repo.enqueue("scan", priority=3, endpoint="recording/x", params="{}", timeout=1.0)

    next_row = repo.peek_next_pending()
    assert next_row is not None
    assert next_row["request_id"] == "scan", (
        "ordinary background scan work must be claimed before optional discovery"
    )


def test_only_one_request_is_claimed_globally_at_a_time():
    repo.enqueue("one", priority=3, endpoint="release/one", params="{}", timeout=1.0)
    repo.enqueue("two", priority=1, endpoint="release/two", params="{}", timeout=1.0)
    assert repo.claim_request("one") is True
    assert repo.claim_request("two") is False, (
        "a second process must not claim the next request while one is running"
    )
    assert repo.get_request("two")["status"] == "pending"


def test_future_dated_running_row_does_not_block_the_queue():
    from datetime import datetime, timedelta

    repo.enqueue("legacy", priority=3, endpoint="release/legacy", params="{}", timeout=1.0)
    repo.enqueue("next", priority=3, endpoint="release/next", params="{}", timeout=1.0)
    future = (datetime.now() + timedelta(hours=11)).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as session:
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET status = 'running', "
                "started_at = :future WHERE request_id = 'legacy'"
            ),
            {"future": future},
        )
        session.commit()

    assert repo.claim_request("next") is True, (
        "a legacy local-time/future started_at must not hold the global slot"
    )
    active = repo.running_request()
    assert active is not None and active["request_id"] == "next"


def test_cleanup_removes_future_running_and_expired_pending_rows():
    from datetime import datetime, timedelta, timezone

    repo.enqueue("legacy", priority=3, endpoint="release/legacy", params="{}", timeout=1.0)
    repo.enqueue("legacy_pending", priority=3, endpoint="release/legacy_pending", params="{}", timeout=1.0)
    repo.enqueue("orphan", priority=3, endpoint="release/orphan", params="{}", timeout=1.0)
    repo.enqueue("fresh", priority=3, endpoint="release/fresh", params="{}", timeout=1.0)
    future = (datetime.now() + timedelta(hours=11)).strftime("%Y-%m-%d %H:%M:%S")
    old = (
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=3)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as session:
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET status = 'running', "
                "started_at = :future WHERE request_id = 'legacy'"
            ),
            {"future": future},
        )
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET created_at = :future "
                "WHERE request_id = 'legacy_pending'"
            ),
            {"future": future},
        )
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET created_at = :old "
                "WHERE request_id = 'orphan'"
            ),
            {"old": old},
        )
        session.commit()

    cutoff = (
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    ).strftime("%Y-%m-%d %H:%M:%S")
    deleted = repo.cleanup_old_rows(cutoff)

    assert deleted >= 3
    assert repo.get_request("legacy") is None
    assert repo.get_request("legacy_pending") is None
    assert repo.get_request("orphan") is None
    assert repo.get_request("fresh") is not None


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


def test_dispatcher_marks_the_claimed_request_as_queue_dispatched():
    seen: list[bool] = []

    class _ObservingClient:
        def _get_direct(self, endpoint, *, params=None, timeout=None):
            seen.append(mq.is_queue_dispatched())
            return {}

    repo.enqueue("flag", priority=3, endpoint="release/flag", params="{}", timeout=1.0)
    assert mq.process_next_request(_ObservingClient()) is True
    assert seen == [True]
    assert mq.is_queue_dispatched() is False


def test_queue_dispatched_background_request_drops_instead_of_waiting_for_breaker(
    monkeypatch,
):
    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "_breaker_open", lambda: True)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)

    def _must_not_wait(*_args, **_kwargs):
        raise AssertionError("claimed queue request waited on the shared turn/breaker")

    monkeypatch.setattr(mb, "_scheduled_turn", _must_not_wait)

    class _Session:
        def get(self, *args, **kwargs):
            raise AssertionError("a dropped request must not reach the network")

    client = mb.MusicBrainzHttpClient(http_session=_Session())
    client.clear_caches()
    drops_before = mb.circuit_drop_count()
    with mq._queue_dispatched_scope(), priority_mode(3):
        result = client._get_direct("release-group/", params={"query": "x", "fmt": "json"})
    assert result == {}
    assert mb.circuit_drop_count() > drops_before, (
        "the drop must be counted so callers can tell an outage from a confirmed miss"
    )


def test_queue_dispatched_request_skips_the_shared_turn_gate(monkeypatch):
    import httpx

    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "_breaker_open", lambda: False)
    monkeypatch.setattr(mb, "_close_breaker", lambda: None)
    monkeypatch.setattr(mb, "_strict_throttle", lambda: None)

    def _must_not_wait(*_args, **_kwargs):
        raise AssertionError("claimed queue request entered the shared turn gate")

    monkeypatch.setattr(mb, "_scheduled_turn", _must_not_wait)

    class _Session:
        calls = 0

        def get(self, url, **_kwargs):
            self.calls += 1
            request = httpx.Request("GET", url)
            response = httpx.Response(
                200,
                headers={"etag": '"q-etag"'},
                request=request,
                json={"release-groups": []},
            )
            return response

    session = _Session()
    client = mb.MusicBrainzHttpClient(http_session=session)
    client.clear_caches()
    with mq._queue_dispatched_scope(), priority_mode(3):
        result = client._get_direct("release-group/", params={"query": "x", "fmt": "json"})
    assert result == {"release-groups": []}
    assert session.calls == 1


def test_foreground_request_bypasses_queue_while_another_request_runs():
    """A WebUI search must not wait behind a slow claimed background request."""
    repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)
    assert repo.claim_request("bg") is True

    calls: list[tuple[str, int]] = []
    shared = MusicBrainzHttpClient(enabled=True)
    shared._get_direct = (
        lambda endpoint, *, params=None, timeout=None:
            calls.append((endpoint, current_priority())) or {"direct": True}
    )

    with foreground_mode(True):
        result = shared.get("release-group/", params={"query": "x", "fmt": "json"})

    assert result == {"direct": True}
    assert calls and calls[0][1] == 1, "foreground call must stay at priority 1"
    assert repo.peek_next_pending() is None, "the bypass must not enqueue a queue row"

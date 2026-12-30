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


def test_queue_wait_status_distinguishes_unreadable_from_missing():
    assert mq._queue_wait_status(None, False) == "unreadable"
    assert mq._queue_wait_status(None, True) == "missing"
    assert mq._queue_wait_status({"status": "pending"}, True) == "pending"
    assert mq._queue_wait_status({"status": ""}, True, "running") == "running"


def test_try_get_request_marks_a_db_read_error(monkeypatch):
    class _Boom:
        def __enter__(self):
            raise RuntimeError("transient DB blip")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(repo, "db_session", lambda: _Boom())
    assert repo.try_get_request("x") == (None, False)


def test_try_get_request_reads_through_the_dispatcher_session(monkeypatch):
    """A main-pool outage breaker must not hide a completed row from its waiter."""
    import contextlib

    class _Result:
        def mappings(self):
            return self

        def first(self):
            return {"request_id": "r1", "status": "done", "result": "{}"}

    class _Session:
        def execute(self, *_args, **_kwargs):
            return _Result()

    @contextlib.contextmanager
    def _dispatcher_session():
        yield _Session()

    monkeypatch.setattr(repo, "_queue_dispatcher_session", _dispatcher_session)

    def _main_pool(*_args, **_kwargs):
        raise AssertionError("queue row reads must not depend on the main pool")

    monkeypatch.setattr(repo, "db_session", _main_pool)

    row, read_ok = repo.try_get_request("r1")
    assert read_ok is True
    assert row == {"request_id": "r1", "status": "done", "result": "{}"}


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


def test_peek_next_pending_uses_the_dedicated_dispatcher_session(monkeypatch):
    import contextlib

    class _Result:
        def mappings(self):
            return self

        def first(self):
            return {"request_id": "r1"}

    class _Session:
        def execute(self, *_args, **_kwargs):
            return _Result()

    @contextlib.contextmanager
    def _dispatcher_session():
        yield _Session()

    monkeypatch.setattr(repo, "_queue_dispatcher_session", _dispatcher_session)

    def _main_pool(*_args, **_kwargs):
        raise AssertionError("peek_next_pending must not use the saturated main pool")

    monkeypatch.setattr(repo, "db_session", _main_pool)

    assert repo.peek_next_pending() == {"request_id": "r1"}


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


def test_running_row_past_lease_does_not_block_the_queue():
    from datetime import datetime, timedelta, timezone

    repo.enqueue("stuck", priority=3, endpoint="recording/", params="{}", timeout=1.0)
    repo.enqueue("next", priority=3, endpoint="release/next", params="{}", timeout=1.0)
    assert repo.claim_request("stuck") is True
    old = (
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with db_session() as session:
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET started_at = :old "
                "WHERE request_id = 'stuck'"
            ),
            {"old": old},
        )
        session.commit()

    row = repo.get_request("stuck")
    assert repo.running_row_is_stale(row) is True
    assert repo.running_request_exists() is False
    assert repo.claim_request("next") is True, (
        "a crashed/stuck worker must not block the queue for the old 10-minute lease"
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

    # Inside a real dispatcher lookup scope the same condition must DEFER so
    # the dispatcher can requeue the row instead of completing it as empty.
    drops_before = mb.circuit_drop_count()
    with mq._queue_dispatched_scope(), mb.musicbrainz_lookup_id_scope("queued-1"), priority_mode(3):
        try:
            client._get_direct("release-group/", params={"query": "x", "fmt": "json"})
        except mb.MusicBrainzQueueDeferred:
            pass
        else:
            raise AssertionError("a queued request must defer when the breaker opens")
    assert mb.circuit_drop_count() == drops_before, (
        "a requeued request is not a dropped provider answer"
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


def test_identical_inflight_requests_coalesce_onto_one_row(monkeypatch):
    import threading
    import time

    params_json = json.dumps({"query": "same"}, sort_keys=True)
    repo.enqueue(
        "existing", priority=3, endpoint="release-group/",
        params=params_json, timeout=1.0,
    )
    monkeypatch.setattr(mq, "_ensure_worker", lambda: None)

    def _complete():
        time.sleep(0.05)
        assert repo.claim_request("existing")
        repo.complete_request("existing", json.dumps({"shared": True}))

    worker = threading.Thread(target=_complete, daemon=True)
    worker.start()
    result = mq.submit_and_wait(
        object(), "release-group/", params={"query": "same"}, timeout=1.0
    )
    worker.join(timeout=2.0)

    assert result == {"shared": True}
    with db_session() as session:
        count = session.execute(
            text("SELECT COUNT(*) FROM musicbrainz_request_queue")
        ).scalar()
    assert count == 1, "an identical in-flight lookup must not enqueue a second row"


def test_joining_a_pending_duplicate_promotes_its_priority(monkeypatch):
    import threading
    import time

    repo.enqueue("existing", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    monkeypatch.setattr(mq, "_ensure_worker", lambda: None)

    def _complete():
        time.sleep(0.05)
        repo.claim_request("existing")
        repo.complete_request("existing", json.dumps({}))

    worker = threading.Thread(target=_complete, daemon=True)
    worker.start()
    with foreground_mode(True):
        mq.submit_and_wait(object(), "release/x", params={}, timeout=1.0)
    worker.join(timeout=2.0)

    assert repo.get_request("existing")["priority"] == 1, (
        "a WebUI caller joining a background duplicate must promote it"
    )


def test_joined_waiter_timeout_does_not_cancel_the_shared_request(monkeypatch):
    repo.enqueue("existing", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    monkeypatch.setattr(mq, "_ensure_worker", lambda: None)
    monkeypatch.setattr(mq, "_max_wait_seconds", lambda _timeout: 0.05)

    result = mq.submit_and_wait(object(), "release/x", params={}, timeout=1.0)

    assert result == {}
    assert repo.get_request("existing")["status"] == "pending", (
        "one joined caller timing out must leave the shared row alive"
    )


def test_waiter_abandons_a_stale_running_row_as_a_provider_drop(monkeypatch):
    import api_clients.musicbrainz_http as mb

    repo.enqueue("stale", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    assert repo.claim_request("stale") is True
    monkeypatch.setattr(mq, "_ensure_worker", lambda: None)
    monkeypatch.setattr(repo, "running_row_is_stale", lambda _row: True)
    drops_before = mb.circuit_drop_count()

    result = mq.submit_and_wait(object(), "release/x", params={}, timeout=1.0)

    assert result == {}
    assert mb.circuit_drop_count() > drops_before, (
        "a stale running row must be reported as a dropped provider answer"
    )


def test_dispatcher_requeues_when_breaker_defers_a_claimed_request():
    from api_clients.musicbrainz_http import MusicBrainzQueueDeferred

    class _DeferredClient:
        def _get_direct(self, endpoint, *, params=None, timeout=None):
            raise MusicBrainzQueueDeferred("breaker opened after claim")

    repo.enqueue("defer", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    assert mq.process_next_request(_DeferredClient()) is True

    row = repo.get_request("defer")
    assert row["status"] == "pending", "a breaker-race must not complete as empty"
    assert row["started_at"] is None


def test_dispatcher_force_completes_when_guarded_completion_fails(monkeypatch):
    repo.enqueue("complete", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    monkeypatch.setattr(repo, "complete_request", lambda *_a, **_k: False)

    assert mq.process_next_request(_FakeClient()) is True

    row = repo.get_request("complete")
    assert row["status"] == "done", (
        "a completed HTTP lookup must never be left blocking the queue as running"
    )
    assert json.loads(row["result"])["ok"] is True


def test_dispatcher_logs_outcome_after_completion(monkeypatch):
    import time

    import api_clients.musicbrainz_http as mb

    order: list = []
    original_complete = repo.complete_request

    def _complete(*args, **kwargs):
        order.append("complete")
        return original_complete(*args, **kwargs)

    monkeypatch.setattr(repo, "complete_request", _complete)
    monkeypatch.setattr(
        mb,
        "_emit_lookup_outcome_fields",
        lambda fields: order.append(("result", fields.get("outcome"))),
    )

    class _LoggingClient:
        def _get_direct(self, endpoint, *, params=None, timeout=None):
            mb.log_musicbrainz_lookup_outcome(
                request_id="ordered",
                outcome="ok",
                endpoint=endpoint,
                params=params,
                priority=3,
                started=time.monotonic(),
            )
            return {"ok": True}

    repo.enqueue("ordered", priority=3, endpoint="release/x", params="{}", timeout=1.0)
    assert mq.process_next_request(_LoggingClient()) is True
    assert order == ["complete", ("result", "ok")], (
        "the queue result log must follow the row completion so waiters never see "
        "an 'ok' outcome while the row is still running"
    )


def test_foreground_request_bypasses_queue_while_another_request_runs():
    """A WebUI search must not wait behind a slow claimed background request."""
    import api_clients.musicbrainz_http as mb

    mb._ETAG_CACHE.clear()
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
    assert calls and calls[0][1] == 1, "the bypass must keep foreground priority"
    assert repo.peek_next_pending() is None, "the bypass must not enqueue a queue row"


def test_foreground_request_bypasses_queue_while_background_is_pending():
    """A pending priority-3 row must not delay a WebUI lookup."""
    import api_clients.musicbrainz_http as mb

    mb._ETAG_CACHE.clear()
    repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)
    calls: list[tuple[str, int]] = []
    shared = MusicBrainzHttpClient(enabled=True)
    shared._get_direct = (
        lambda endpoint, *, params=None, timeout=None:
            calls.append((endpoint, current_priority())) or {"direct": True}
    )

    with foreground_mode(True):
        result = shared.get("release-group/", params={"query": "x", "fmt": "json"})

    assert result == {"direct": True}
    assert calls and calls[0][1] == 1
    pending = repo.peek_next_pending()
    assert pending is not None and pending["request_id"] == "bg"
    assert pending["priority"] == 3, "the background row must keep its own priority"


def test_non_leader_process_does_not_poll_or_claim(monkeypatch):
    import threading
    import time

    calls: list[int] = []
    stop = threading.Event()
    monkeypatch.setattr(mq, "queue_available", lambda: True)
    monkeypatch.setattr(mq, "_try_become_dispatcher_leader", lambda: False)
    monkeypatch.setattr(
        mq, "process_next_request", lambda client=None: calls.append(1) or False
    )
    monkeypatch.setattr(mq, "_STOP", stop)

    thread = threading.Thread(target=mq._run_dispatcher, daemon=True)
    thread.start()
    time.sleep(0.15)
    stop.set()
    thread.join(2.0)
    assert not thread.is_alive()
    assert calls == [], "a non-leader process must not poll or claim MusicBrainz rows"


def test_leader_process_polls_the_queue(monkeypatch):
    import threading

    calls: list[int] = []
    polled = threading.Event()
    stop = threading.Event()

    def _process(client=None):
        calls.append(1)
        polled.set()
        return False

    monkeypatch.setattr(mq, "queue_available", lambda: True)
    monkeypatch.setattr(mq, "_try_become_dispatcher_leader", lambda: True)
    monkeypatch.setattr(mq, "_cleanup_if_due", lambda: None)
    monkeypatch.setattr(mq, "process_next_request", _process)
    monkeypatch.setattr(mq, "_STOP", stop)

    thread = threading.Thread(target=mq._run_dispatcher, daemon=True)
    thread.start()
    assert polled.wait(2.0), "the leader dispatcher never polled the queue"
    stop.set()
    thread.join(2.0)
    assert not thread.is_alive()
    assert calls

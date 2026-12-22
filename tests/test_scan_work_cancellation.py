"""Bounded sections must tell abandoned workers to stop."""

from __future__ import annotations

import threading
import time


def test_bounded_call_cancels_abandoned_worker_and_it_unwinds(monkeypatch):
    from services.popularity.scan_stage_runner import _bounded_call_report
    from services.scan_work_cancel import ScanWorkCancelled, wait_unless_cancelled

    finished = threading.Event()
    started = threading.Event()

    def _slow_work():
        started.set()
        try:
            wait_unless_cancelled(10.0)
        except ScanWorkCancelled:
            finished.set()
            raise

    report = _bounded_call_report(_slow_work, seconds=0.1, label="slow")
    assert started.is_set()
    assert report["abandoned"] is True
    assert report["cancel_token"].is_set()
    assert finished.wait(2.0), "the abandoned worker did not observe cancellation"
    assert not report["thread"].is_alive(), "the abandoned worker thread stayed alive"


def test_scan_work_cancel_interrupts_musicbrainz_breaker_wait(monkeypatch):
    import api_clients.musicbrainz_http as mb
    from services.scan_work_cancel import (
        CancelToken,
        ScanWorkCancelled,
        bind_cancel_token,
    )

    monkeypatch.setattr(mb, "_breaker_open", lambda: True)
    monkeypatch.setattr(mb, "circuit_remaining_seconds", lambda: 60.0)
    token = CancelToken()
    timer = threading.Timer(0.1, token.set)
    timer.start()
    started = time.monotonic()
    try:
        with bind_cancel_token(token):
            try:
                with mb._scheduled_turn(False, 3):
                    pass
            except ScanWorkCancelled:
                pass
            else:
                raise AssertionError("breaker wait was not interrupted")
    finally:
        timer.cancel()
    assert time.monotonic() - started < 2.0


def test_nested_bounded_work_inherits_parent_cancellation(monkeypatch):
    from services.popularity.scan_stage_runner import _bounded_call_report
    from services.scan_work_cancel import (
        ScanWorkCancelled,
        bind_cancel_token,
        wait_unless_cancelled,
    )

    child_finished = threading.Event()

    def _child():
        try:
            wait_unless_cancelled(10.0)
        except ScanWorkCancelled:
            child_finished.set()
            raise

    def _parent():
        _bounded_call_report(_child, seconds=10.0, label="child")
        wait_unless_cancelled(10.0)

    parent_report = _bounded_call_report(_parent, seconds=0.1, label="parent")
    assert parent_report["abandoned"] is True
    assert parent_report["cancel_token"].is_set()
    assert child_finished.wait(2.0), "nested bounded worker did not inherit cancellation"


def test_request_cancel_unwinds_a_registered_artist_work_token():
    import services.popularity.scan_cancellation as sc
    from services.scan_work_cancel import (
        CancelToken,
        ScanWorkCancelled,
        bind_cancel_token,
        wait_unless_cancelled,
    )

    sc.reset()
    token = CancelToken()
    sc.register_cancel_token("From Autumn to Ashes", token)
    outcome: list[str] = []

    def _worker():
        with bind_cancel_token(token):
            try:
                wait_unless_cancelled(10.0)
            except ScanWorkCancelled:
                outcome.append("cancelled")

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    time.sleep(0.05)
    try:
        assert sc.request_cancel("from autumn to ashes") is True
        thread.join(2.0)
        assert outcome == ["cancelled"], (
            "cancelling the artist must wake a worker blocked in a provider wait"
        )
    finally:
        sc.unregister_cancel_token("From Autumn to Ashes", token)
        sc.reset()


def test_registering_after_cancel_sets_the_token_immediately():
    import services.popularity.scan_cancellation as sc
    from services.scan_work_cancel import CancelToken

    sc.reset()
    try:
        assert sc.request_cancel("Some Artist") is True
        token = CancelToken()
        sc.register_cancel_token("Some Artist", token)
        assert token.is_set(), "a late-registered token must observe an existing cancel"
        sc.unregister_cancel_token("Some Artist", token)
    finally:
        sc.reset()

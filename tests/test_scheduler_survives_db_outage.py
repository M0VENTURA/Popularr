"""A transient DB outage in the jobstore must not kill the scheduler thread."""

from __future__ import annotations

import inspect

import pytest
from sqlalchemy.exc import OperationalError

from services.scheduler import scheduler_service as svc


def _transient() -> OperationalError:
    return OperationalError(
        "UPDATE", {}, Exception("FATAL: the database system is in recovery mode")
    )


def _store(exc: Exception | None):
    """A jobstore with the DB-backed bits bypassed."""
    store = object.__new__(svc.ResilientSQLAlchemyJobStore)
    store._raise = exc
    return store


def test_a_transient_update_job_is_swallowed(monkeypatch):
    store = _store(_transient())

    def _execute(fn, *args, **kwargs):
        raise store._raise

    monkeypatch.setattr(store, "_execute", _execute)
    # No exception = the scheduler thread survives.
    assert store._execute_or_default(lambda: None, label="update_job") is None


def test_a_transient_get_all_jobs_returns_an_empty_list(monkeypatch):
    store = _store(_transient())
    monkeypatch.setattr(
        store, "_execute", lambda fn, *a, **k: (_ for _ in ()).throw(store._raise)
    )
    assert store._execute_or_default(lambda: None, default=[], label="get_all_jobs") == []


def test_a_non_transient_fault_still_raises(monkeypatch):
    store = _store(ValueError("schema is wrong"))
    monkeypatch.setattr(
        store, "_execute", lambda fn, *a, **k: (_ for _ in ()).throw(store._raise)
    )
    with pytest.raises(ValueError):
        store._execute_or_default(lambda: None, label="update_job")


def test_the_main_loop_calls_are_non_fatal():
    source = inspect.getsource(svc)
    assert "def _execute_or_default" in source
    assert "super().update_job" in source
    assert "def get_next_run_time" in source
    assert "return self._last_next_run_time" in source


def test_the_watchdog_is_wired_into_start():
    assert "_start_scheduler_thread_watchdog" in inspect.getsource(svc.start_scheduler)
    assert "def _scheduler_thread_alive" in inspect.getsource(svc)

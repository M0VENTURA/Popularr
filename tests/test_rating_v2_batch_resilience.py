"""V2 batch writes should ride through a database restart, not kill the job."""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import text

from db.engine import DatabaseUnavailable
from services.popularity.rating_v2 import service


class _Session:
    def __init__(self):
        self.executed = 0
        self.committed = 0

    def execute(self, *_args, **_kwargs):
        self.executed += 1

    def commit(self):
        self.committed += 1


def test_a_database_restart_is_retried_until_the_batch_commits(monkeypatch):
    calls = {"n": 0}
    sessions: list[_Session] = []

    @contextmanager
    def _fake_db_session():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise DatabaseUnavailable("database unavailable (recovering from a restart); retry in 9s")
        session = _Session()
        sessions.append(session)
        yield session

    monkeypatch.setattr(service, "db_session", _fake_db_session)
    monkeypatch.setattr(service._time, "sleep", lambda *_a, **_k: None)

    written = service._execute_batched_update(
        text("UPDATE tracks SET stars = :stars WHERE id = :b_id"),
        [{"b_id": "a", "stars": 3}, {"b_id": "b", "stars": 4}],
        label="diagnostics",
    )

    assert written == 2
    assert calls["n"] == 3, "two recovery failures, then the commit"
    assert sessions and sessions[-1].committed == 1


def test_a_non_retryable_error_still_aborts(monkeypatch):
    @contextmanager
    def _fake_db_session():
        raise ValueError("bad SQL")
        yield  # pragma: no cover

    monkeypatch.setattr(service, "db_session", _fake_db_session)
    monkeypatch.setattr(service._time, "sleep", lambda *_a, **_k: None)

    try:
        service._execute_batched_update(
            text("UPDATE tracks SET stars = :stars WHERE id = :b_id"),
            [{"b_id": "a", "stars": 3}],
            label="diagnostics",
        )
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("a non-retryable error must not be swallowed")

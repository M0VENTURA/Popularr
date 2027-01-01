"""PostgreSQL lock TIMEOUTS are retried like deadlocks.

Reported (scan of Avril Lavigne — Let Go)::

    WARNING Album-relative score persist failed
      error='(psycopg2.errors.LockNotAvailable) canceling statement due to lock
      timeout ... while updating tuple (9361,1) in relation "tracks"'
    WARNING File-tag sync stamp failed album='Let Go'
      error='(psycopg2.errors.LockNotAvailable) canceling statement due to lock
      timeout ... while updating tuple (9288,6) in relation "tracks"'

Every connection runs with ``lock_timeout=15000``, so a writer blocked behind
another writer's row locks fails after 15 s with ``LockNotAvailable`` (55P03).
``_is_deadlock_error`` only recognised deadlocks (40P01), so the lose-and-drop
outcome was silent: the remapped album scores never saved, the tag-sync stamp
was lost.
"""

from __future__ import annotations

from db.engine import _is_deadlock_error, run_with_deadlock_retry


class _LockTimeout(Exception):
    """Shaped like psycopg2's LockNotAvailable, wrapped by SQLAlchemy."""

    def __init__(self):
        super().__init__("(psycopg2.errors.LockNotAvailable) canceling statement due to lock timeout")
        self.pgcode = "55P03"


class _LockTimeoutWrapped(Exception):
    def __init__(self):
        super().__init__("(raised) canceling statement due to lock timeout")

        class _Orig:
            pgcode = "55P03"

        self.orig = _Orig()


class TestDetection:
    def test_the_lock_timeout_message_is_recognised(self):
        assert _is_deadlock_error(_LockTimeout()) is True

    def test_the_55p03_pgcode_is_recognised(self):
        assert _is_deadlock_error(_LockTimeoutWrapped()) is True

    def test_a_plain_error_is_still_not_retried(self):
        assert _is_deadlock_error(ValueError("nope")) is False


class TestRetry:
    def test_a_lock_timeout_is_retried_and_the_work_succeeds(self):
        calls = {"n": 0}

        def _work():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _LockTimeout()
            return "ok"

        assert run_with_deadlock_retry(_work, attempts=4) == "ok"
        assert calls["n"] == 2

    def test_the_album_relative_persist_retries_a_lock_timeout(self, monkeypatch):
        from services.popularity import scan_stage_runner as runner

        calls = {"n": 0}

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, *args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise _LockTimeout()

        monkeypatch.setattr(runner, "db_session", lambda *a, **k: _Session())

        runner._persist_album_relative_scores(
            [{"track_id": "t1", "popularity": 42.0, "final_score": 42.0}]
        )

        assert calls["n"] == 2, "the batch must be retried after a lock timeout"

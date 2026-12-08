"""The playlist index must name a lock timeout, and stop repeating it.

Reported (unified_scan.log):

    playlist/index: could not store playlist Lacuna Coil - Essential Collection:
    (psycopg2.errors.InFailedSqlTransaction) current transaction is aborted,
    commands ignored until end of transaction block

...repeated once per playlist for hundreds of playlists, alongside
``errors=18``, ``errors=10``, ``errors=9`` in successive passes.

``InFailedSqlTransaction`` is never the cause — it is what PostgreSQL says
about every statement AFTER one has already failed. The real cause is a
``lock_timeout`` expiry on ``pg_advisory_xact_lock``: the whole write phase is
serialised behind ONE advisory lock, so a competing writer (a genre rebuild,
an export) makes every playlist fail identically.

Two defects are pinned here:

1. ``db.repositories.playlists._acquire_write_lock`` swallowed the lock failure
   with a ``debug`` line. Continuing in an aborted transaction is what turned
   one real error into N identical symptoms.
2. ``sync_playlist_index`` retried that per playlist, so a 340-playlist pass
   logged ~340 copies of the symptom and never named the cause.
"""

from __future__ import annotations

import pytest

from services.playlists import playlist_index_service as svc


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------

class TestLockTimeoutIsRecognised:
    """``InFailedSqlTransaction`` must be attributed to the lock, not itself."""

    def test_a_direct_lock_not_available_sqlstate(self):
        class _Err(Exception):
            pgcode = "55P03"

        assert svc._is_lock_timeout_error(_Err("canceling statement due to lock timeout"))

    def test_the_reported_in_failed_sql_transaction_message(self):
        assert svc._is_lock_timeout_error(
            Exception(
                "(psycopg2.errors.InFailedSqlTransaction) current transaction is "
                "aborted, commands ignored until end of transaction block"
            )
        ), "the reported symptom must be attributed to the lock, not to itself"

    def test_it_walks_the_psycopg2_orig_chain(self):
        class _Inner(Exception):
            pgcode = "55P03"

        class _Outer(Exception):
            def __init__(self):
                super().__init__("wrapped")
                self.orig = _Inner("canceling statement due to lock timeout")

        assert svc._is_lock_timeout_error(_Outer())

    def test_an_unrelated_error_is_not_a_lock_timeout(self):
        """CONTROL: a genuine per-playlist fault must still be reported."""
        assert not svc._is_lock_timeout_error(ValueError("no such column: foo"))


# ---------------------------------------------------------------------------
# The sync stops at the first lock timeout
# ---------------------------------------------------------------------------

class _Client:
    def __init__(self, playlists):
        self._playlists = list(playlists)

    def fetch_all_playlists(self):
        return list(self._playlists)

    def fetch_playlist(self, playlist_id, timeout=60):
        return {"id": playlist_id, "tracks": [{"id": f"{playlist_id}-t1"}]}


class _Repo:
    """Fails every write with the reported message, counting attempts."""

    def __init__(self):
        self.attempts = 0
        self.pruned = 0
        self.stored: dict[str, str] = {}

    def stored_changed_map(self):
        return dict(self.stored)

    def stored_managed_type_map(self):
        return {}

    def replace_playlist(self, **kwargs):
        self.attempts += 1
        raise Exception(
            "(psycopg2.errors.InFailedSqlTransaction) current transaction is "
            "aborted, commands ignored until end of transaction block"
        )

    def delete_playlists_not_in(self, playlist_ids):
        self.pruned += 1
        return 0


@pytest.fixture()
def repo(monkeypatch):
    fake = _Repo()
    monkeypatch.setattr(svc, "_repo", fake, raising=False)
    monkeypatch.setattr(
        "services.playlists.playlist_service.list_nsp_playlists", lambda: []
    )
    return fake


class TestTheWritePhaseAbortsOnOneLockTimeout:
    def test_it_does_not_retry_the_same_failure_per_playlist(self, repo):
        playlists = [
            {"id": f"p{i}", "name": f"P{i}", "songCount": 1, "changed": "1"}
            for i in range(25)
        ]
        stats = svc.sync_playlist_index([_Client(playlists)])

        assert repo.attempts == 1, (
            "a lock timeout is one cause, not 25: the pass must abort at the "
            "first one instead of replaying it for every remaining playlist"
        )
        assert stats["error_reason"] == "lock_timeout"

    def test_it_names_the_cause_rather_than_the_symptom(self, repo):
        """The operator must be told what to act on, not the PostgreSQL symptom.

        ⚠️ CAPTURED VIA A HANDLER, NOT ``caplog``. The suite is routinely run
        with ``-p no:logging`` (which this project uses to silence structlog
        noise), and that disables pytest's ``caplog`` fixture entirely — the test
        then ERRORS with "fixture 'caplog' not found" rather than testing
        anything. Attaching a handler to the module logger works in both modes.
        """
        import logging

        records: list[str] = []

        class _Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = _Grab(level=logging.WARNING)
        target = logging.getLogger("services.playlists.playlist_index_service")
        previous_level = target.level
        target.addHandler(handler)
        target.setLevel(logging.WARNING)
        try:
            playlists = [
                {"id": f"p{i}", "name": f"P{i}", "songCount": 1, "changed": "1"}
                for i in range(5)
            ]
            svc.sync_playlist_index([_Client(playlists)])
        finally:
            target.removeHandler(handler)
            target.setLevel(previous_level)

        combined = "\n".join(records)
        assert "another writer holds the index lock" in combined, (
            "the operator must be told what to act on, not shown "
            "InFailedSqlTransaction once per playlist"
        )

    def test_an_aborted_pass_does_not_prune(self, repo):
        """A pass that could not finish must not run the destructive sweep."""
        playlists = [
            {"id": "p1", "name": "P1", "songCount": 1, "changed": "1"}
        ]
        repo.stored = {"p0": "9"}
        svc.sync_playlist_index([_Client(playlists)])

        assert repo.pruned == 0

    def test_a_normal_pass_still_reports_and_prunes(self, monkeypatch):
        """CONTROL: the abort path must not disable the healthy one."""
        written = []

        class _OK:
            stored = {}

            def stored_changed_map(self):
                return {}

            def stored_managed_type_map(self):
                return {}

            def replace_playlist(self, **kwargs):
                written.append(kwargs)
                return {"entries": len(kwargs.get("track_ids") or [])}

            def delete_playlists_not_in(self, playlist_ids):
                return 0

        fake = _OK()
        monkeypatch.setattr(svc, "_repo", fake, raising=False)
        monkeypatch.setattr(
            "services.playlists.playlist_service.list_nsp_playlists", lambda: []
        )

        stats = svc.sync_playlist_index(
            [_Client([{"id": "p1", "name": "P1", "songCount": 1, "changed": "1"}])]
        )

        assert stats["error_reason"] == ""
        assert stats["changed"] == 1
        assert written


# ---------------------------------------------------------------------------
# The repository must not swallow the lock failure
# ---------------------------------------------------------------------------

class TestTheRepositoryPropagatesTheLockFailure:
    def test_a_failed_advisory_lock_is_not_swallowed(self, monkeypatch):
        import db.repositories.playlists as repo_mod

        class _Session:
            def execute(self, *a, **k):
                raise Exception("canceling statement due to lock timeout")

            def get_bind(self):
                class _D:
                    class dialect:
                        name = "postgresql"
                return _D()

        # The lock failure must reach the caller (which rolls back and reports).
        with pytest.raises(Exception, match="lock timeout"):
            repo_mod._acquire_write_lock(_Session())

    def test_sqlite_skips_the_lock_entirely(self):
        """CONTROL: the test/dev engine has no advisory locks and needs none."""
        import db.repositories.playlists as repo_mod

        class _Session:
            def execute(self, *a, **k):
                raise AssertionError("must not execute on sqlite")

            def get_bind(self):
                class _D:
                    class dialect:
                        name = "sqlite"
                return _D()

        repo_mod._acquire_write_lock(_Session())  # no raise

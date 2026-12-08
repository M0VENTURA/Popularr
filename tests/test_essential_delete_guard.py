"""Never delete an Essential Collection on evidence that is not evidence.

WHY
---
``_sync_essential_playlist`` deletes when ``len(winners) < _ESSENTIAL_MIN_TRACKS``
(12). ``winners`` is POST-filter, so a fetch that failed, a partial run, or a
``final_score IS NULL`` mid-scan is INDISTINGUISHABLE from the artist genuinely
dropping below the minimum — and deleting is the one destructive action in the
builder.

⚠️ Report 26 saw 15 collections disappear between runs. Whether any of those
were this bug is not provable from the CSV, which is exactly why the guard has
to exist before the cause is known.

The guard is ``_essential_fetch_was_complete``: the artist's rows were actually
read. Deletion requires that, plus a log line so it is never silent.
"""

from __future__ import annotations

import pytest

from services.popularity.stages import finalise_stage as fs


class TestTheDeleteGuardExists:
    def test_the_fetch_flag_is_named_in_the_source(self):
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        assert "_essential_fetch_was_complete" in body, (
            "the delete must be conditioned on the artist's rows having been read"
        )

    def test_the_delete_is_reached_only_after_the_guard(self):
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        guard = body.index("_essential_fetch_was_complete")
        delete = body.index("_delete_playlist_from_navidrome")
        assert guard < delete, "the guard must be checked before deleting"

    def test_a_deletion_is_logged(self):
        """⚠️ A silent delete is unfalsifiable. It has to say so."""
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        delete = body.index("_delete_playlist_from_navidrome")
        window = body[max(0, delete - 900): delete]
        assert "logger." in window, "the delete must be logged with its reason"


class TestADryRunWritesNothing:
    def test_dry_run_is_a_parameter(self):
        import inspect

        sig = inspect.signature(fs._sync_essential_playlist)
        assert "dry_run" in sig.parameters

    def test_dry_run_returns_before_the_delete(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            fs, "_delete_playlist_from_navidrome", lambda name: calls.append(name)
        )
        # No rows at all: the builder would delete on a live run.
        monkeypatch.setattr(fs, "db_session", _NoRowsSession)
        assert fs._sync_essential_playlist("Nobody", dry_run=True) is False
        assert calls == [], "a dry run must never delete"

    def test_dry_run_returns_before_the_write(self, monkeypatch):
        calls: list[str] = []
        monkeypatch.setattr(
            fs, "_sync_playlist_to_navidrome",
            lambda *a, **k: calls.append("write") or {"created": 1},
        )
        monkeypatch.setattr(
            fs, "_delete_playlist_from_navidrome", lambda name: calls.append("delete")
        )
        monkeypatch.setattr(fs, "db_session", _NoRowsSession)
        fs._sync_essential_playlist("Nobody", dry_run=True)
        assert calls == [], "a dry run must never write or delete"


class _NoRowsSession:
    """A ``db_session`` stub whose queries return nothing."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *a, **k):
        class _Result:
            def fetchall(self):
                return []

        return _Result()

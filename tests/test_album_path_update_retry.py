"""A moved file's DB path update must survive row-lock contention.

Reported: an album save moved files into the new album folder, but the
per-track ``UPDATE tracks SET file_path`` hit ``LockNotAvailable`` while the
V2 diagnostics batch held row locks. The file moved and the DB stayed on the
old path, which is what split the album in Navidrome again.
"""

from __future__ import annotations

import pytest

from services.metadata import album_service


class _LockTimeout(Exception):
    pass


class _Result:
    rowcount = 1


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *_args, **_kwargs):
        return _Result()


def test_a_lock_timeout_is_retried(monkeypatch):
    calls = {"n": 0}

    def _session():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _LockTimeout(
                "canceling statement due to lock timeout (LockNotAvailable)"
            )
        return _Session()

    monkeypatch.setattr(album_service, "db_session", _session)
    monkeypatch.setattr(album_service.time, "sleep", lambda _seconds: None)

    updated = album_service._update_track_path_with_retry(
        "track-1", "/music/new/path.mp3"
    )

    assert updated == 1
    assert calls["n"] == 3


def test_a_non_lock_error_is_not_retried(monkeypatch):
    calls = {"n": 0}

    def _session():
        calls["n"] += 1
        raise ValueError("bad SQL")

    monkeypatch.setattr(album_service, "db_session", _session)
    monkeypatch.setattr(album_service.time, "sleep", lambda _seconds: None)

    with pytest.raises(ValueError):
        album_service._update_track_path_with_retry("track-1", "/music/new.mp3")

    assert calls["n"] == 1

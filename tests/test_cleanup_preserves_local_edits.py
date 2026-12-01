"""Stale-row cleanup must not delete edits that were never written to the files.

Reported: metadata was saved to the database, the file write failed, and a later
Navidrome import removed the rows (and with them the edits). The save stamps
``metadata_dirty_for_navidrome`` before its file phase; cleanup now treats that
flag as "do not delete".
"""

from __future__ import annotations

import services.scanning.cleanup as cleanup


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Session:
    def __init__(self, dirty_ids):
        self._dirty_ids = dirty_ids

    def execute(self, *_args, **_kwargs):
        return _Rows([(track_id,) for track_id in self._dirty_ids])

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_a_dirty_row_is_not_deleted_as_stale(monkeypatch):
    monkeypatch.setattr(cleanup, "db_session", lambda: _Session({"dirty"}))
    deleted: list[str] = []
    monkeypatch.setattr(
        cleanup,
        "delete_tracks_by_id",
        lambda ids, context="": (deleted.extend(sorted(ids)) or len(ids)),
    )

    cleanup.cleanup_stale_album_tracks_if_needed(
        artist_name="Adema",
        album_name="Adema",
        cached_ids_for_album={"dirty", "genuinely-gone"},
        navidrome_tracks=[],
    )

    assert deleted == ["genuinely-gone"], (
        "the row with an unconfirmed local edit must survive stale cleanup"
    )


def test_cleanup_is_skipped_when_every_stale_row_is_dirty(monkeypatch):
    monkeypatch.setattr(cleanup, "db_session", lambda: _Session({"dirty-a", "dirty-b"}))
    called: list[object] = []
    monkeypatch.setattr(
        cleanup, "delete_tracks_by_id", lambda ids, context="": called.append(ids) or 0
    )

    cleanup.cleanup_stale_artist_tracks_if_needed(
        artist_name="Adema",
        existing_track_ids={"dirty-a", "dirty-b"},
        navidrome_track_ids={"live"},
    )

    assert called == []

"""Stale-row cleanup must not delete edits that were never written to the files.

Reported: metadata was saved to the database, the file write failed, and a later
Navidrome import removed the rows (and with them the edits). The save stamps
``metadata_dirty_for_navidrome`` before its file phase; cleanup now treats that
flag as "do not delete". The check itself lives in the tracks repository and
uses SQLAlchemy's expanding IN, so callers carry no dialect-specific SQL.
"""

from __future__ import annotations

import services.scanning.cleanup as cleanup


def test_a_dirty_row_is_not_deleted_as_stale(monkeypatch):
    monkeypatch.setattr(
        cleanup,
        "get_ids_with_unconfirmed_local_edits",
        lambda ids, **_kwargs: {"dirty"} & set(ids),
    )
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
    monkeypatch.setattr(
        cleanup,
        "get_ids_with_unconfirmed_local_edits",
        lambda ids, **_kwargs: set(ids),
    )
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


def test_a_failed_protection_check_preserves_every_candidate(monkeypatch):
    def _boom(_ids, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cleanup, "get_ids_with_unconfirmed_local_edits", _boom)
    called: list[object] = []
    monkeypatch.setattr(
        cleanup, "delete_tracks_by_id", lambda ids, context="": called.append(ids) or 0
    )

    cleanup.cleanup_stale_album_tracks_if_needed(
        artist_name="Adema",
        album_name="Adema",
        cached_ids_for_album={"a", "b"},
        navidrome_tracks=[],
    )

    assert called == [], "an unknown dirty state must preserve, never delete"

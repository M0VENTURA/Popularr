"""Boot-time repair of album saves whose file phase was lost."""

from __future__ import annotations

from services.albums import pending_file_write_reconciler as rec


class TestReconcilePendingFileWrites:
    def test_it_rewrites_dirty_tracks_and_clears_the_flag(self, monkeypatch):
        written: list[str] = []
        cleared: list[list[str]] = []
        rescans: list[str] = []

        monkeypatch.setattr(
            rec, "_dirty_albums", lambda limit: [("Artist", "Album")]
        )
        monkeypatch.setattr(
            rec,
            "_album_rows",
            lambda artist, album: [
                {"id": "t1", "file_path": "/music/1.flac",
                 "metadata_dirty_for_navidrome": True, "disc_number": 1},
                {"id": "t2", "file_path": "/music/2.flac",
                 "metadata_dirty_for_navidrome": True, "disc_number": 1},
                {"id": "t3", "file_path": "/music/3.flac",
                 "metadata_dirty_for_navidrome": False, "disc_number": 1},
            ],
        )
        monkeypatch.setattr(
            "services.metadata.album_file_sync_service.album_file_sync_enqueued",
            lambda artist, album: False,
        )

        def _write(track_id, track, payload, *, strip_disc_numbers, hooks=None):
            written.append(str(track_id))
            return True, str(track.get("file_path") or "")

        monkeypatch.setattr(
            "services.albums.album_save_file_phase._write_album_track_file_tags",
            _write,
        )
        monkeypatch.setattr(
            "services.scanning.reconciliation.confirm_local_writes",
            lambda ids: cleared.append(list(ids)) or len(list(ids)),
        )
        monkeypatch.setattr(
            "services.scanning.navidrome_rescan_service.request_rescan",
            lambda reason="": rescans.append(reason) or True,
        )

        stats = rec.reconcile_pending_file_writes()

        assert written == ["t1", "t2"], "only the dirty rows are rewritten"
        assert cleared == [["t1", "t2"]]
        assert stats["written"] == 2 and stats["cleared"] == 2
        assert rescans and rescans[0]

    def test_an_album_already_owned_by_a_live_worker_is_skipped(self, monkeypatch):
        monkeypatch.setattr(
            rec, "_dirty_albums", lambda limit: [("Artist", "Album")]
        )
        monkeypatch.setattr(
            "services.metadata.album_file_sync_service.album_file_sync_enqueued",
            lambda artist, album: True,
        )
        called = {"rows": False}

        def _rows(artist, album):
            called["rows"] = True
            return []

        monkeypatch.setattr(rec, "_album_rows", _rows)
        stats = rec.reconcile_pending_file_writes()
        assert stats["written"] == 0
        assert called["rows"] is False

"""Single-album imports must not force a Navidrome rescan for other albums."""

from __future__ import annotations

import time

from services.scanning.pipelines import navidrome_pipeline as pipe


class _IdleClient:
    def __init__(self):
        self.trigger_calls = 0

    def get_scan_status(self):
        return {
            "success": True,
            "scanning": False,
            "lastScan": "2026-01-01T00:00:00Z",
        }

    def trigger_and_wait_for_scan(self, **kwargs):
        self.trigger_calls += 1
        return True


def _patch_freshness(
    monkeypatch,
    *,
    global_dirty: bool,
    global_write: float | None,
    album_dirty: bool,
    album_write: float | None,
    rescan_required: bool,
    checkpoint_ts: float | None,
):
    import services.scanning.navidrome_rescan_service as rescan
    import services.scanning.reconciliation as rec
    import services.scanning.scan_state as scan_state

    consume_calls: list[str] = []
    album_scopes: list[str] = []
    monkeypatch.setattr(
        rec, "has_dirty_navidrome_metadata", lambda: global_dirty
    )
    monkeypatch.setattr(
        rec, "latest_local_tag_write_epoch", lambda: global_write
    )

    def _album_dirty(album):
        album_scopes.append(str(album))
        return album_dirty

    monkeypatch.setattr(rec, "has_dirty_navidrome_metadata_for_album", _album_dirty)
    monkeypatch.setattr(
        rec,
        "latest_local_tag_write_epoch_for_album",
        lambda album: album_write,
    )
    monkeypatch.setattr(rescan, "is_rescan_required", lambda: rescan_required)
    monkeypatch.setattr(
        rescan,
        "consume_rescan_required",
        lambda: consume_calls.append("consumed"),
    )
    checkpoint = (
        {"last_successful_import_ts": checkpoint_ts}
        if checkpoint_ts is not None
        else {}
    )
    monkeypatch.setattr(scan_state, "load_scan_checkpoint", lambda path: checkpoint)
    return consume_calls, album_scopes


class TestAlbumScopedFreshness:
    def test_unrelated_album_write_does_not_trigger_remote_scan(
        self, monkeypatch
    ):
        now = time.time()
        consume_calls, album_scopes = _patch_freshness(
            monkeypatch,
            global_dirty=True,
            global_write=now,
            album_dirty=False,
            album_write=None,
            rescan_required=True,
            checkpoint_ts=now + 60,
        )
        client = _IdleClient()
        assert pipe.sync_remote_navidrome_before_import(
            client,
            checkpoint_file="x",
            use_dirty_state=True,
            album_filter="Punk Goes Metal",
        ) is True
        assert client.trigger_calls == 0, (
            "the global dirty flag/local write belongs to another album and "
            "must not force a full Navidrome scan for this album"
        )
        assert album_scopes == ["Punk Goes Metal"]
        assert consume_calls == [], (
            "an album-scoped verification must not clear another album's "
            "global rescan marker"
        )

    def test_album_scoped_newer_write_still_triggers_remote_scan(
        self, monkeypatch
    ):
        now = time.time()
        _patch_freshness(
            monkeypatch,
            global_dirty=False,
            global_write=None,
            album_dirty=False,
            album_write=now,
            rescan_required=False,
            checkpoint_ts=now - 3600,
        )
        client = _IdleClient()
        assert pipe.sync_remote_navidrome_before_import(
            client,
            checkpoint_file="x",
            use_dirty_state=True,
            album_filter="Punk Goes Metal",
        ) is True
        assert client.trigger_calls == 1, (
            "a local tag write on THIS album still has to be verified by a "
            "Navidrome scan before importing"
        )

    def test_scan_artist_to_db_forwards_album_filter_to_freshness(
        self, monkeypatch
    ):
        import services.scanning.navidrome_import as ni

        seen: dict = {}

        def _sync(client, **kwargs):
            seen.update(kwargs)
            return False

        monkeypatch.setattr(
            pipe, "sync_remote_navidrome_before_import", _sync
        )

        class _Client:
            def trigger_and_wait_for_scan(self, **kwargs):
                return True

        result = ni.scan_artist_to_db(
            "Various Artists",
            "artist-1",
            album_filter="Punk Goes Metal",
            client=_Client(),
        )
        assert seen.get("album_filter") == "Punk Goes Metal"
        assert result.get("deferred") is True

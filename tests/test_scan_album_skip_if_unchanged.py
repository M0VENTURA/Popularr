"""The album scan route honours the "skip if files unchanged" opt-in.

The scan sheet sends ``skip_if_unchanged=1`` only when the album-scope checkbox
is ticked. The route compares the DB stamps with the files' mtimes and, when
nothing changed, flashes a message and redirects WITHOUT starting the pipeline.
"""

from __future__ import annotations

from routes.scan_routes import artist_album


async def test_unchanged_album_is_skipped(client, monkeypatch):
    launched: list[tuple] = []
    checked: list[tuple] = []

    monkeypatch.setattr(
        artist_album,
        "guard_and_launch_popularity_scan",
        lambda *a, **k: launched.append((a, k)) or True,
    )
    monkeypatch.setattr(
        "services.metadata.album_freshness_service.album_freshness",
        lambda artist, album: checked.append((artist, album)) or {
            "files_checked": 2,
            "files_changed": False,
            "newest_file_mtime": "2026-01-01T12:00:00+00:00",
            "db_last_updated": "2026-01-01T12:01:00+00:00",
        },
    )

    resp = await client.post(
        "/scan/album-custom",
        form={
            "scan_type": "metadata",
            "artist": "Artist",
            "album": "Album",
            "skip_if_unchanged": "1",
        },
    )

    assert resp.status_code == 302
    assert checked == [("Artist", "Album")]
    assert launched == [], "the scan started even though the files were unchanged"


async def test_changed_album_still_scans(client, monkeypatch):
    launched: list[tuple] = []

    monkeypatch.setattr(
        artist_album,
        "guard_and_launch_popularity_scan",
        lambda *a, **k: launched.append((a, k)) or True,
    )
    monkeypatch.setattr(
        "services.metadata.album_freshness_service.album_freshness",
        lambda artist, album: {
            "files_checked": 2,
            "files_changed": True,
            "newest_file_mtime": "2026-01-01T12:02:00+00:00",
            "db_last_updated": "2026-01-01T12:00:00+00:00",
        },
    )

    resp = await client.post(
        "/scan/album-custom",
        form={
            "scan_type": "metadata",
            "artist": "Artist",
            "album": "Album",
            "skip_if_unchanged": "1",
        },
    )

    assert resp.status_code == 302
    assert len(launched) == 1


async def test_without_the_opt_in_nothing_is_compared(client, monkeypatch):
    launched: list[tuple] = []
    called: list[str] = []

    monkeypatch.setattr(
        artist_album,
        "guard_and_launch_popularity_scan",
        lambda *a, **k: launched.append((a, k)) or True,
    )
    monkeypatch.setattr(
        "services.metadata.album_freshness_service.album_freshness",
        lambda artist, album: called.append(artist) or {},
    )

    resp = await client.post(
        "/scan/album-custom",
        form={"scan_type": "metadata", "artist": "Artist", "album": "Album"},
    )

    assert resp.status_code == 302
    assert called == []
    assert len(launched) == 1

"""Exportify playlist imports keep the no-album-release-lookup intent."""

from __future__ import annotations

from services.queue import queue_processing_service as qps


def test_playlist_import_type_forces_album_lookup_skip(monkeypatch):
    seen: list[dict] = []

    def _fake_add(**kwargs):
        seen.append(kwargs)
        return {"success": True}

    monkeypatch.setattr(qps, "add_to_queue", _fake_add)
    qps.queue_add_batch({
        "items": [{
            "artist": "Artist",
            "title": "Song",
            "album": "Playlist",
            "album_artist": "Various Artists",
        }],
        "import_type": "playlist",
    })
    assert seen[-1]["metadata"]["album_lookup_skip"] is True


def test_playlist_target_metadata_forces_album_lookup_skip(monkeypatch):
    seen: list[dict] = []

    def _fake_add(**kwargs):
        seen.append(kwargs)
        return {"success": True}

    monkeypatch.setattr(qps, "add_to_queue", _fake_add)
    qps.queue_add_batch({
        "items": [{
            "artist": "Artist",
            "title": "Song",
            "album": "Album",
            "metadata": {"playlist_target": "Imported Playlist"},
        }],
    })
    assert seen[-1]["metadata"]["album_lookup_skip"] is True

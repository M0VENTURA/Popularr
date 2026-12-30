"""Metadata file-write policy: library applies need config, downloads default on.

``metadata_update.update_on_files.*`` defaults to off.  Library applies (album
save, MBID/genre apply, scan sync, cover/verdict writes) must only write the
enabled fields; download-import tagging keeps writing by default.
"""

from __future__ import annotations

import os

import pytest

from services.metadata.file_write_policy import (
    allow_download_import_tags,
    filter_library_file_tags,
    library_metadata_file_writes_enabled,
)


def _flags(monkeypatch, **enabled):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_metadata_update_config",
        lambda: {"update_on_files": dict(enabled)},
    )


class TestPolicyFilter:
    def test_default_library_writes_are_off(self, monkeypatch):
        _flags(monkeypatch)
        assert library_metadata_file_writes_enabled() is False
        assert filter_library_file_tags({"album": "X", "genres": "Rock", "title": "T"}) == {}

    def test_only_enabled_fields_survive(self, monkeypatch):
        _flags(monkeypatch, genres=True)
        assert filter_library_file_tags({
            "album": "X",
            "year": "2000",
            "album_artist": "Artist",
            "genres": "Rock",
            "cover_art_data": b"img",
            "title": "T",
        }) == {"genres": "Rock"}

    def test_album_name_switch_gates_album_fields(self, monkeypatch):
        _flags(monkeypatch, album_name=True)
        out = filter_library_file_tags({
            "album": "X",
            "albumversion": "Deluxe",
            "musicbrainz_albumid": "mbid",
            "year": "2000",
            "genres": "Rock",
        })
        assert out == {
            "album": "X",
            "albumversion": "Deluxe",
            "musicbrainz_albumid": "mbid",
        }

    def test_download_import_tags_are_not_filtered(self, monkeypatch):
        _flags(monkeypatch)
        tags = {"album": "X", "title": "T", "genres": "Rock"}
        assert allow_download_import_tags(tags) == tags


class TestLibraryApplyPathsHonorPolicy:
    def test_apply_genres_updates_db_even_when_file_write_is_disabled(self, monkeypatch):
        from services.metadata import album_service as svc

        _flags(monkeypatch)

        class _Row:
            def get(self, key):
                return {"id": "t1", "title": "Song", "file_path": "/music/x.mp3"}.get(key)

        db_updates = []
        file_calls = []
        monkeypatch.setattr(svc, "fetch_album_tracks_for_tag_update", lambda **kw: [_Row()])
        monkeypatch.setattr(
            svc, "update_track_genres",
            lambda **kw: db_updates.append(kw) or 1,
        )
        monkeypatch.setattr(
            "services.metadata.tag_file_service.update_file_tags",
            lambda *a, **k: file_calls.append((a, k)) or True,
        )

        result = svc.apply_genres_to_album("Artist", "Album", ["Rock"])

        assert result["success"] is True
        assert result["updated"] == 1
        assert db_updates, "the DB edit must not depend on the file write succeeding"
        assert file_calls == [], "library file write stayed off by config"

    def test_apply_genres_writes_files_when_genres_switch_is_on(self, monkeypatch):
        from services.metadata import album_service as svc

        _flags(monkeypatch, genres=True)

        class _Row:
            def get(self, key):
                return {"id": "t1", "title": "Song", "file_path": "/music/x.mp3"}.get(key)

        file_calls = []
        monkeypatch.setattr(svc, "fetch_album_tracks_for_tag_update", lambda **kw: [_Row()])
        monkeypatch.setattr(svc, "update_track_genres", lambda **kw: 1)
        monkeypatch.setattr(
            "services.metadata.tag_file_service.resolve_music_file_path",
            lambda p: p,
        )
        monkeypatch.setattr(
            "services.metadata.tag_file_service.update_file_tags",
            lambda path, tags: file_calls.append((path, tags)) or True,
        )

        result = svc.apply_genres_to_album("Artist", "Album", ["Rock"])

        assert result["files_updated"] == 1
        assert file_calls

    def test_album_save_file_phase_skips_files_by_default(self, monkeypatch):
        from services.albums import album_save_file_phase as phase

        _flags(monkeypatch)
        written = []
        hooks = phase.AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {"album": "X", "title": "T"},
            update_file_tags=lambda path, tags, **kw: written.append(tags) or True,
        )
        ok, _ = phase.write_album_track_file_tags(
            "t1", {"file_path": "x.mp3"}, {"id": "t1"},
            strip_disc_numbers=False, hooks=hooks,
        )
        assert ok is False
        assert written == []

    def test_album_save_file_phase_writes_when_album_name_switch_is_on(self, monkeypatch):
        from services.albums import album_save_file_phase as phase

        _flags(monkeypatch, album_name=True)
        written = []
        hooks = phase.AlbumFilePhaseHooks(
            resolve_music_file_path=lambda p: "/music/x.mp3",
            build_tag_updates=lambda payload: {"album": "X", "title": "T"},
            update_file_tags=lambda path, tags, **kw: written.append(tags) or True,
        )
        ok, _ = phase.write_album_track_file_tags(
            "t1", {"file_path": "x.mp3"}, {"id": "t1"},
            strip_disc_numbers=False, hooks=hooks,
        )
        assert ok is True
        assert written and written[0]["album"] == "X"


class TestDownloadImportStaysDefault:
    def test_update_file_metadata_writes_with_library_switches_off(self, monkeypatch, tmp_path):
        from services.metadata import tag_file_service as tfs

        _flags(monkeypatch)
        monkeypatch.setattr(
            "helpers.config_helpers.get_tagging_config",
            lambda: {"write_tags_to_file": True},
        )
        seen = []
        monkeypatch.setattr(
            tfs, "write_tags_to_file",
            lambda path, tags: seen.append((path, dict(tags))) or True,
        )

        audio = tmp_path / "download.mp3"
        audio.write_bytes(b"x")
        ok = tfs.update_file_metadata(str(audio), {"title": "Downloaded", "artist": "Artist"})
        assert ok is True
        assert seen
        assert seen[0][1]["title"] == "Downloaded"


class TestEssentiaHonorsConfig:
    def test_skips_when_no_library_file_writes_enabled(self, monkeypatch, tmp_path):
        from services.scanning.pipelines import essentia_scanner as es

        _flags(monkeypatch)
        script = tmp_path / "tag_music.py"
        script.write_text("print('x')", encoding="utf-8")
        monkeypatch.setattr(es, "_write_progress", lambda *a, **k: None)
        monkeypatch.setattr(es, "log_unified", lambda *a, **k: None)
        monkeypatch.setattr(es, "get_db_connection_raw", lambda **k: None)

        result = es.run_essentia_mood_scan(script_path=str(script))

        assert result.get("skipped")
        assert result["scanned_tracks"] == 0

"""Playlist page selection, Manage Navidrome linkage and ZIP export contents."""

from __future__ import annotations

import inspect
import zipfile

from services.playlists import playlist_export_service as export_svc


class TestPlaylistZipManifest:
    def test_manifest_paths_are_relative_to_the_manifest(self):
        job = {
            "name": "Road Trip",
            "entries": [
                {"arcname": "Road Trip/Artist - Song.mp3"},
                {"arcname": "Road Trip/Other - Track.flac"},
            ],
        }
        name, content = export_svc._manifest_arcname_and_content(job)

        assert name == "Road Trip/Road Trip.m3u"
        lines = content.splitlines()
        assert lines[0] == "#EXTM3U"
        assert lines[1] == "#PLAYLIST:Road Trip"
        assert lines[2:] == ["Artist - Song.mp3", "Other - Track.flac"]

    def test_export_worker_writes_the_manifest_into_the_zip(self, tmp_path):
        audio = tmp_path / "song.mp3"
        audio.write_bytes(b"audio")
        zip_path = tmp_path / "Playlist.zip"
        job = {
            "id": "job-1",
            "name": "My Playlist",
            "status": "running",
            "total": 1,
            "done": 0,
            "current": "",
            "skipped": [],
            "zip_path": str(zip_path),
            "error": None,
            "created": 0.0,
            "finished": None,
            "entries": [
                {
                    "file_path": str(audio),
                    "arcname": "My Playlist/Artist - Song.mp3",
                }
            ],
        }

        export_svc._export_worker(job)

        assert job["status"] == "done"
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            assert "My Playlist/Artist - Song.mp3" in names
            assert "My Playlist/My Playlist.m3u" in names
            manifest = archive.read("My Playlist/My Playlist.m3u").decode("utf-8")
        assert "Artist - Song.mp3" in manifest


class TestPlaylistPageSelectionWiring:
    def test_template_links_manage_navidrome_to_the_visible_list(self):
        with open(
            "test_site/templates/Playlists/index.html", encoding="utf-8"
        ) as handle:
            template = handle.read()

        assert 'id="playlistSelectionBar"' in template
        assert 'data-action="playlists-download-selected"' in template
        assert 'data-action="navidrome-manage"' in template
        assert 'id="navidromeManageModal"' not in template
        assert 'id="navidromeManageList"' not in template

    def test_js_uses_the_same_selection_for_zip_and_manage(self):
        with open(
            "test_site/static/js/pages/playlists.js", encoding="utf-8"
        ) as handle:
            source = handle.read()

        for snippet in (
            "function selectedPlaylists()",
            "function downloadSelectedPlaylist()",
            "function toggleNavidromeManageMode()",
            "'playlists-download-selected'",
            "'navidrome-manage': () => toggleNavidromeManageMode()",
            "openNavidromeManageModal",
        ):
            if snippet == "openNavidromeManageModal":
                assert snippet not in source
            else:
                assert snippet in source

    def test_manifest_helper_is_used_by_the_worker(self):
        source = inspect.getsource(export_svc._export_worker)
        assert "_manifest_arcname_and_content" in source

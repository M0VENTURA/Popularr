"""Playlist page selection, Manage Navidrome linkage and ZIP export contents."""

from __future__ import annotations

import csv
import inspect
import io
import json
import zipfile

import pytest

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

    def test_desktop_keeps_both_panes_visible(self):
        with open(
            "test_site/static/js/pages/playlists.js", encoding="utf-8"
        ) as handle:
            source = handle.read()

        assert "function isMobilePlaylistLayout()" in source
        assert "detail.classList.toggle('d-none', isMobilePlaylistLayout())" in source
        assert "function syncPlaylistPanels()" in source

    def test_track_list_and_all_playlists_csv_wiring(self):
        with open(
            "test_site/templates/Playlists/index.html", encoding="utf-8"
        ) as handle:
            template = handle.read()
        with open(
            "test_site/static/js/pages/playlists.js", encoding="utf-8"
        ) as handle:
            source = handle.read()

        assert 'data-action="playlists-export-csv"' in template
        assert 'id="playlistCsvSelectedBtn"' in template
        assert 'href="/api/playlists/export/csv"' in template
        assert "function buildTrackListCsv(" in source
        assert "exportTrackListCsvFor(" in source
        assert "exportSelectedTrackListCsv(" in source
        assert "'playlists-export-csv'" in source


class TestAllPlaylistsCsvExport:
    def test_csv_contains_tracks_for_file_navidrome_and_empty_playlists(
        self, tmp_path, monkeypatch
    ):
        from routes import playlists as pl

        monkeypatch.setenv("MUSIC_FOLDER", str(tmp_path))
        playlist_dir = tmp_path / "Playlists"
        playlist_dir.mkdir()

        m3u_path = playlist_dir / "Mix.m3u"
        m3u_path.write_text(
            "#EXTM3U\n#EXTINF:180,Artist A - Song A\n/music/a.flac\n",
            encoding="utf-8",
        )
        nsp_path = playlist_dir / "Saved.nsp"
        nsp_path.write_text(
            json.dumps({
                "name": "Saved",
                "tracks": [{
                    "id": "t1",
                    "title": "Song B",
                    "artist": "Artist B",
                    "album": "Album B",
                }],
            }),
            encoding="utf-8",
        )
        empty_path = playlist_dir / "Empty.nsp"
        empty_path.write_text(
            json.dumps({"name": "Empty", "tracks": []}),
            encoding="utf-8",
        )

        class _Client:
            def fetch_playlist(self, playlist_id):
                if playlist_id != "nav-1":
                    return {}
                return {
                    "id": "nav-1",
                    "tracks": [{
                        "id": "n1",
                        "title": "Song C",
                        "artist": "Artist C",
                        "album": "Album C",
                        "duration": 240,
                        "userRating": 5,
                    }],
                }

        entries = [
            {
                "source": "file", "id": "file::Mix.m3u", "type": "regular",
                "name": "Mix", "kind": "m3u", "file_path": str(m3u_path),
                "track_count": 1, "rule_based": False,
            },
            {
                "source": "file", "id": "file::Saved.nsp", "type": "smart",
                "name": "Saved", "kind": "nsp", "file_path": str(nsp_path),
                "track_count": 1, "rule_based": False,
            },
            {
                "source": "file", "id": "file::Empty.nsp", "type": "smart",
                "name": "Empty", "kind": "nsp", "file_path": str(empty_path),
                "track_count": 0, "rule_based": False,
            },
            {
                "source": "navidrome", "id": "nav-1", "type": "regular",
                "name": "Nav Playlist", "track_count": 1, "rule_based": False,
            },
        ]

        payload, stats = pl._build_playlists_csv(entries, _Client())
        assert payload.startswith(b"\xef\xbb\xbf")
        rows = list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))
        assert stats == {"playlists": 4, "tracks": 3, "errors": 0}
        assert {row["Playlist"] for row in rows} == {
            "Mix", "Saved", "Empty", "Nav Playlist"
        }
        by_title = {row["Title"]: row for row in rows if row["Title"]}
        assert by_title["Song A"]["Artist"] == "Artist A"
        assert by_title["Song B"]["Track ID"] == "t1"
        assert by_title["Song C"]["Rating"] == "5"
        assert by_title["Song C"]["Duration"] == "4:00"
        empty_row = next(row for row in rows if row["Playlist"] == "Empty")
        assert empty_row["Title"] == ""

    @pytest.mark.asyncio
    async def test_all_playlists_csv_route_returns_download(
        self, client, monkeypatch
    ):
        from routes import playlists as pl

        monkeypatch.setattr(
            pl,
            "_build_all_playlists_csv",
            lambda source: (
                b"\xef\xbb\xbfPlaylist\r\n",
                {"playlists": 1, "tracks": 0, "errors": 0},
            ),
        )
        response = await client.get("/api/playlists/export/csv")
        assert response.status_code == 200
        assert "text/csv" in response.headers.get("Content-Type", "")
        assert "attachment" in response.headers.get("Content-Disposition", "")
        body = await response.get_data()
        assert body.decode("utf-8-sig").startswith("Playlist")

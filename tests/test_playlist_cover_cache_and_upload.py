"""Local playlist cover cache, manual upload, and Playlists layout wiring."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from werkzeug.datastructures import FileStorage

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
HTML = b"<html>not an image</html>"


def _isolate_cache(monkeypatch, tmp_path):
    from services.playlists import playlist_cover_cache as cache

    monkeypatch.setattr(cache, "_cover_dir", lambda: str(tmp_path / "covers"))


class TestLocalCoverCache:
    def test_save_load_and_delete_round_trip(self, monkeypatch, tmp_path):
        _isolate_cache(monkeypatch, tmp_path)
        from services.playlists import playlist_cover_cache as cache

        saved = cache.save_playlist_cover("My Mix", PNG, "image/png", playlist_id="pl-1")
        assert saved["ok"] is True
        assert saved["mime"] == "image/png"
        loaded = cache.load_playlist_cover("My Mix", "pl-1")
        assert loaded is not None
        assert loaded["bytes"] == PNG
        assert loaded["mime"] == "image/png"
        assert cache.has_playlist_cover("My Mix", "pl-1") is True
        assert cache.delete_playlist_cover("My Mix", "pl-1") is True
        assert cache.load_playlist_cover("My Mix", "pl-1") is None

    def test_non_image_payload_is_rejected(self, monkeypatch, tmp_path):
        _isolate_cache(monkeypatch, tmp_path)
        from services.playlists import playlist_cover_cache as cache

        result = cache.save_playlist_cover("Bad", HTML, "text/html")
        assert result["ok"] is False
        assert cache.load_playlist_cover("Bad") is None

    def test_name_lookup_is_case_insensitive(self, monkeypatch, tmp_path):
        _isolate_cache(monkeypatch, tmp_path)
        from services.playlists import playlist_cover_cache as cache

        cache.save_playlist_cover("My Mix", PNG, "image/png")
        assert cache.load_playlist_cover("my mix")["bytes"] == PNG


class TestArtRouteServesLocalCache:
    @pytest.mark.asyncio
    async def test_cached_cover_is_served_without_calling_navidrome(
        self, monkeypatch, tmp_path
    ):
        _isolate_cache(monkeypatch, tmp_path)
        from services.playlists import playlist_cover_cache as cache
        import routes.navidrome as nav_routes

        cache.save_playlist_cover("My Mix", PNG, "image/png")

        def _boom():
            raise AssertionError("Navidrome must not be contacted for a cached cover")

        monkeypatch.setattr(nav_routes, "get_navidrome_client", _boom)

        from app import app
        from routes.playlists import api_playlist_art

        async with app.test_request_context(
            "/api/playlist/art?source=file&id=file%3A%3AMix.nsp&name=My+Mix"
        ):
            response = await api_playlist_art()
        assert response.status_code == 200
        assert await response.get_data() == PNG
        assert response.headers.get("X-Playlist-Cover-Source") == "local-cache"


class TestManualCoverUpload:
    @pytest.mark.asyncio
    async def test_upload_saves_locally_and_serves_it_back(
        self, client, monkeypatch, tmp_path
    ):
        _isolate_cache(monkeypatch, tmp_path)
        import routes.navidrome as nav_routes

        monkeypatch.setattr(nav_routes, "get_navidrome_client", lambda: None)

        upload = FileStorage(
            stream=io.BytesIO(PNG),
            filename="cover.png",
            content_type="image/png",
        )
        resp = await client.post(
            "/api/playlist/upload-cover",
            files={"image": upload},
            form={
                "name": "Manual Mix",
                "source": "file",
                "id": "file::Manual.nsp",
                "file_path": "/music/Playlists/Manual.nsp",
            },
        )
        assert resp.status_code == 200
        body = await resp.get_json()
        assert body["ok"] is True
        assert body["cover_url"].startswith("/api/playlist/art?")

        art = await client.get(body["cover_url"])
        assert art.status_code == 200
        assert await art.get_data() == PNG

    @pytest.mark.asyncio
    async def test_upload_rejects_a_non_image(
        self, client, monkeypatch, tmp_path
    ):
        _isolate_cache(monkeypatch, tmp_path)
        import routes.navidrome as nav_routes

        monkeypatch.setattr(nav_routes, "get_navidrome_client", lambda: None)
        upload = FileStorage(
            stream=io.BytesIO(HTML),
            filename="cover.png",
            content_type="image/png",
        )
        resp = await client.post(
            "/api/playlist/upload-cover",
            files={"image": upload},
            form={"name": "Bad Mix", "source": "file", "id": "x"},
        )
        assert resp.status_code == 400
        assert (await resp.get_json())["ok"] is False

    def test_upload_route_awaits_request_form_and_files(self):
        import inspect

        from routes import playlists as pl

        src = inspect.getsource(pl.api_playlist_upload_cover)
        assert "await request.form" in src
        assert "await request.files" in src
        assert "request.files.get" not in src


class TestGeneratedCoverCaching:
    def test_genre_cover_generation_writes_local_cache(self, monkeypatch, tmp_path):
        _isolate_cache(monkeypatch, tmp_path)
        from services.playlists import genre_cover_service as gcs
        import api_clients.gemini as gemini
        import helpers.config_helpers as ch

        state = tmp_path / "covers.json"
        monkeypatch.setattr(gcs, "_state_path", lambda: str(state))
        monkeypatch.setattr(gcs, "_cover_marker_dir", lambda: str(tmp_path / "markers"))
        monkeypatch.setattr(ch, "get_genre_cover_config", lambda: {
            "enabled": True, "regenerate": False, "prompt_template": "Art for {genre}",
        })
        monkeypatch.setattr(ch, "get_gemini_config", lambda: {
            "enabled": True, "api_key": "k", "model": "m",
        })
        monkeypatch.setattr(gemini, "generate_image", lambda *a, **k: (PNG, "image/png", ""))

        class _Client:
            def find_playlist_by_name(self, name):
                return {"id": "pl-1", "name": name}

            def upload_playlist_cover(self, playlist_id, image, mime="image/png"):
                return True, ""

        result = gcs.generate_genre_cover(
            "Folk Metal", "Folk Metal - Top Tracks", _Client(), playlist_id="pl-1"
        )
        assert result["status"] == "generated"
        from services.playlists.playlist_cover_cache import load_playlist_cover

        cached = load_playlist_cover("Folk Metal - Top Tracks", "pl-1")
        assert cached is not None
        assert cached["bytes"] == PNG


class TestPlaylistNameLayoutAndUploadUI:
    def _read(self, rel):
        return (Path(__file__).resolve().parents[1] / rel).read_text(
            encoding="utf-8", errors="ignore"
        )

    def test_list_titles_wrap_instead_of_truncating(self):
        js = self._read("test_site/static/js/pages/playlists.js")
        css = self._read("test_site/static/css/popularr.css")
        assert "playlist-card-title" in js
        assert "text-truncate\">${esc(playlist.name)}" not in js
        assert ".playlist-card-title" in css
        block = css[css.index(".playlist-card-title {"):]
        block = block[: block.index("}")]
        assert "white-space: normal" in block
        assert "overflow-wrap: anywhere" in block
        assert ".playlist-detail-name" in css

    def test_detail_header_has_manual_cover_upload(self):
        html = self._read("test_site/templates/Playlists/index.html")
        js = self._read("test_site/static/js/pages/playlists.js")
        assert 'id="detailUploadCoverBtn"' in html
        assert 'data-action="playlists-upload-cover"' in html
        assert 'id="detailCoverFile"' in html
        assert 'accept="image/png,image/jpeg,image/webp,image/gif"' in html
        assert "/api/playlist/upload-cover" in js
        assert "function uploadCover(" in js
        assert "applyCoverCacheBust" in js

    def test_cover_url_can_carry_navidrome_cover_id(self):
        from routes import playlists as pl

        url = pl._playlist_cover_url(
            "navidrome", "pl-1", None, "Mix", cover_id="pl-abc"
        )
        assert "cover_id=pl-abc" in url

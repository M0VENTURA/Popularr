"""The Playlists page must list Navidrome smart playlists alongside local files.

Navidrome's Subsonic ``getPlaylists`` does not send ``smart``/``isSmart``/
``criteria``; OpenSubsonic exposes ``readonly`` (and ``validUntil`` for an
evaluated smart playlist), which the client previously ignored.
"""

from __future__ import annotations

import pytest

from api_clients.navidrome import NavidromeClient


class TestNavidromeSmartPlaylistDetection:
    def test_readonly_playlist_is_smart(self):
        assert NavidromeClient._is_smart_playlist({"readonly": True}) is True

    def test_readonly_other_owners_regular_playlist_is_not_smart(self):
        assert NavidromeClient._is_smart_playlist(
            {"readonly": True, "owner": "someone-else"},
            current_username="admin",
        ) is False

    def test_readonly_own_playlist_is_smart_even_without_valid_until(self):
        assert NavidromeClient._is_smart_playlist(
            {"readonly": True, "owner": "admin"},
            current_username="admin",
        ) is True

    def test_fetch_all_playlists_marks_smart_and_regular(self, monkeypatch):
        client = NavidromeClient(
            "http://nav.example", "admin", "pw", use_token_auth=False
        )
        monkeypatch.setattr(
            client,
            "_get_subsonic_response",
            lambda endpoint, **kw: {
                "playlists": {
                    "playlist": [
                        {
                            "id": "s1",
                            "name": "Smart Mix",
                            "owner": "admin",
                            "readonly": True,
                            "validUntil": "2026-12-30T00:00:00Z",
                        },
                        {"id": "r1", "name": "Regular Mix", "owner": "admin"},
                    ]
                }
            },
        )
        got = {p["id"]: p["type"] for p in client.fetch_all_playlists()}
        assert got == {"s1": "smart", "r1": "regular"}


class TestPlaylistsApiListsSmartNavidromePlaylists:
    @pytest.mark.asyncio
    async def test_smart_navidrome_playlist_reaches_the_page(
        self, client, monkeypatch
    ):
        import routes.navidrome as nav_routes
        import routes.playlists as pl
        import services.playlists.playlist_service as ps

        class _FakeNav:
            bypass_import_gate = False

            def fetch_all_playlists(self):
                assert self.bypass_import_gate is True, (
                    "opening the Playlists page must not be deferred by an import"
                )
                return [
                    {"id": "smart-1", "name": "Smart Nav",
                     "songCount": 12, "owner": "admin", "readonly": True},
                    {"id": "reg-1", "name": "Regular Nav",
                     "songCount": 3, "owner": "admin"},
                ]

        monkeypatch.setattr(nav_routes, "get_navidrome_client", lambda: _FakeNav())
        monkeypatch.setattr(ps, "list_nsp_playlists", lambda: [])
        monkeypatch.setattr(pl, "_managed_type_lookup", lambda: {})
        monkeypatch.setattr(pl, "_ai_cover_available", lambda: False)

        resp = await client.get("/api/playlists/all")
        assert resp.status_code == 200
        data = await resp.get_json()
        playlists = data["playlists"]
        assert {p["name"] for p in playlists} == {"Smart Nav", "Regular Nav"}
        by_name = {p["name"]: p for p in playlists}
        assert by_name["Smart Nav"]["type"] == "smart"
        assert by_name["Smart Nav"]["source"] == "navidrome"
        assert by_name["Regular Nav"]["type"] == "regular"


class TestNavidromeClientResolution:
    @pytest.mark.asyncio
    async def test_navidrome_users_url_alias_still_resolves(self, monkeypatch):
        from app import app
        from helpers import config_helpers as ch
        from routes import navidrome as nav_routes

        cfg = {
            "navidrome_users": [
                {
                    "url": "http://nav.example",
                    "username": "admin",
                    "password": "pw",
                }
            ]
        }
        monkeypatch.setattr(ch, "get_config", lambda: cfg)
        monkeypatch.setattr(nav_routes, "get_config", lambda: cfg)

        async with app.test_request_context("/playlists"):
            got = nav_routes.get_navidrome_client()
        assert got is not None
        assert got.base_url == "http://nav.example"
        assert got.username == "admin"
        assert got.password == "pw"

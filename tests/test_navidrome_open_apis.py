"""The newly used Subsonic/OpenSubsonic endpoints on NavidromeClient.

These cover request shape (fullScan, musicFolderId) and response parsing for
lyrics, discovery, activity and bookmarks. No network is involved.
"""

from __future__ import annotations

from api_clients.navidrome import NavidromeClient


def _client(responder, **kwargs) -> NavidromeClient:
    client = NavidromeClient("http://nav.example", "user", "pass", **kwargs)
    client._get_subsonic_response = responder  # type: ignore[method-assign]
    return client


class TestRequestShapes:
    def test_start_scan_can_request_a_full_scan(self):
        calls: list[tuple[str, dict]] = []

        def responder(endpoint, **kwargs):
            calls.append((endpoint, kwargs))
            return {"status": "ok"}

        assert _client(responder).start_scan(full_scan=True) is True
        assert calls[-1][0] == "startScan"
        assert calls[-1][1].get("fullScan") == "true"

    def test_scan_status_preserves_scan_type(self):
        def responder(endpoint, **kwargs):
            assert endpoint == "getScanStatus"
            return {
                "scanStatus": {
                    "scanning": True,
                    "count": 42,
                    "folderCount": 7,
                    "lastScan": "2026-12-30T20:52:20.582Z",
                    "scanType": "quick-selective",
                }
            }

        result = _client(responder).get_scan_status()
        assert result["scanType"] == "quick-selective"
        assert result["scanning"] is True
        assert result["lastScan"] == "2026-12-30T20:52:20.582Z"

    def test_music_folder_scopes_enumeration_and_search(self):
        endpoints: list[tuple[str, dict]] = []

        def responder(endpoint, **kwargs):
            endpoints.append((endpoint, kwargs))
            return {
                "artists": {"index": []},
                "albumList2": {"album": []},
                "searchResult3": {},
            }

        client = _client(responder, music_folder_id="lib-1")
        client.get_artists()
        client.get_album_list2_page()
        client.search("x")

        scoped = [kw for name, kw in endpoints if name in {
            "getArtists", "getAlbumList2", "search3",
        }]
        assert scoped and all(kw.get("musicFolderId") == "lib-1" for kw in scoped)


class TestLyrics:
    def test_structured_synced_lyrics_become_lrc(self):
        def responder(endpoint, **kwargs):
            assert endpoint == "getLyricsBySongId"
            return {
                "lyricsList": {
                    "structuredLyrics": [{
                        "synced": True,
                        "line": [
                            {"start": 1000, "value": "first"},
                            {"start": 62500, "value": "second"},
                        ],
                    }]
                }
            }

        result = _client(responder).get_lyrics_for_song("song-1")
        assert result["source"] == "navidrome"
        assert result["plain"] == "first\nsecond"
        assert result["synced"] == "[00:01.00]first\n[01:02.50]second"

    def test_legacy_get_lyrics_is_the_second_navidrome_attempt(self):
        def responder(endpoint, **kwargs):
            if endpoint == "getLyricsBySongId":
                raise RuntimeError("not supported")
            return {"lyrics": {"value": "plain words"}}

        result = _client(responder).get_lyrics_for_song(
            "song-1", artist="A", title="T"
        )
        assert result == {
            "plain": "plain words", "synced": "", "source": "navidrome",
        }


class TestMusicFolderConfig:
    def test_normalized_user_keeps_the_selected_library(self, monkeypatch):
        import helpers.config_helpers as ch

        monkeypatch.setattr(ch, "get_config", lambda: {
            "navidrome_users": [{
                "base_url": "http://nav.example/",
                "user": "u",
                "pass": "p",
                "music_folder_id": "7",
            }]
        })
        users = ch.get_navidrome_users_normalized()
        assert users[0]["base_url"] == "http://nav.example"
        assert users[0]["music_folder_id"] == "7"


class TestDiscoveryAndActivity:
    def test_discovery_and_activity_shapes(self):
        payloads = {
            "getMusicFolders": {"musicFolders": {"musicFolder": [{"id": "1"}]}},
            "getArtistInfo2": {"artistInfo2": {"biography": "bio"}},
            "getAlbumInfo2": {"albumInfo": {"notes": "notes"}},
            "getSimilarSongs2": {"similarSongs2": {"song": [{"id": "s"}]}},
            "getTopSongs": {"topSongs": {"song": [{"id": "t"}]}},
            "getNowPlaying": {"nowPlaying": {"entry": [{"id": "n"}]}},
            "getPlayQueue": {"playQueue": {"entry": [], "current": "c"}},
            "getBookmarks": {"bookmarks": {"bookmark": [{"id": "b"}]}},
        }

        client = _client(lambda endpoint, **kwargs: payloads[endpoint])

        assert client.get_music_folders() == [{"id": "1"}]
        assert client.get_artist_info2("a")["biography"] == "bio"
        assert client.get_album_info2("a")["notes"] == "notes"
        assert client.get_similar_songs2("a") == [{"id": "s"}]
        assert client.get_top_songs("A") == [{"id": "t"}]
        assert client.get_now_playing() == [{"id": "n"}]
        assert client.get_play_queue()["current"] == "c"
        assert client.get_bookmarks() == [{"id": "b"}]

    def test_save_play_queue_and_bookmarks_send_ids(self):
        calls: list[tuple[str, dict]] = []

        def responder(endpoint, **kwargs):
            calls.append((endpoint, kwargs))
            return {"status": "ok"}

        client = _client(responder)
        assert client.save_play_queue(["a", "b"], current="a", position_ms=1500)
        assert client.create_bookmark("a", 2000, "resume")

        save_endpoint, save_kwargs = calls[0]
        assert save_endpoint == "savePlayQueue"
        assert save_kwargs["id"] == ["a", "b"]
        assert save_kwargs["current"] == "a"
        assert save_kwargs["position"] == 1500

        bookmark_endpoint, bookmark_kwargs = calls[1]
        assert bookmark_endpoint == "createBookmark"
        assert bookmark_kwargs["id"] == "a"
        assert bookmark_kwargs["position"] == 2000
        assert bookmark_kwargs["comment"] == "resume"

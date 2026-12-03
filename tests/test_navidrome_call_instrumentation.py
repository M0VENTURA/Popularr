"""Per-endpoint call count + timing on the Navidrome client.

Read-only instrumentation: it must record what was called (and how long it
took) without changing any request or response.
"""

from __future__ import annotations

from api_clients.navidrome import NavidromeClient


class _Resp:
    def __init__(self, status: str = "ok"):
        self.status_code = 200
        self._status = status
        self.content = b"x"
        self.text = '{"subsonic-response": {"status": "%s"}}' % status

    def json(self):
        return {"subsonic-response": {"status": self._status}}

    def raise_for_status(self):
        return None


class _Session:
    def __init__(self, status: str = "ok"):
        self.status = status
        self.gets: list[tuple] = []
        self.posts: list[str] = []

    def get(self, url, params=None, timeout=None, **_kw):
        self.gets.append((url, params))
        return _Resp(self.status)

    def post(self, url, data=None, timeout=None, files=None, headers=None, **_kw):
        self.posts.append(url)
        return _Resp(self.status)


def _client(session: _Session) -> NavidromeClient:
    return NavidromeClient(
        base_url="http://navidrome:4533",
        username="admin",
        password="secret",
        http_session=session,
        is_import=True,  # never defer; this is the import's own client
        music_folder_id="",
    )


class TestCallInstrumentation:
    def test_a_get_call_is_counted_and_timed(self):
        session = _Session()
        client = _client(session)
        client.get_artists()  # -> GET getArtists
        stats = client.get_api_call_stats()
        assert stats["GET getArtists"]["calls"] == 1
        assert stats["GET getArtists"]["failed"] == 0
        assert stats["GET getArtists"]["total_s"] >= 0.0

    def test_a_post_call_is_counted(self):
        session = _Session()
        client = _client(session)
        client._post_subsonic_response("updatePlaylist", playlistId="p1")
        stats = client.get_api_call_stats()
        assert stats["POST updatePlaylist"]["calls"] == 1
        assert session.posts and session.posts[0].endswith("/rest/updatePlaylist")

    def test_a_failed_subsonic_status_counts_as_failed(self):
        client = _client(_Session(status="failed"))
        client.get_artists()
        assert client.get_api_call_stats()["GET getArtists"]["failed"] == 1

    def test_the_summary_names_the_endpoints(self):
        client = _client(_Session())
        client.get_artists()
        client.get_albums(artist_id="ar-1")  # -> GET getArtist
        summary = client.format_api_call_stats()
        assert "call(s)" in summary
        assert "getArtists" in summary
        assert "getArtist" in summary

    def test_reset_clears_the_counters(self):
        client = _client(_Session())
        client.get_artists()
        client.reset_api_call_stats()
        assert client.get_api_call_stats() == {}
        assert client.format_api_call_stats() == ""

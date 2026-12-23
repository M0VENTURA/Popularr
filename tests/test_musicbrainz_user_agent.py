"""Every MusicBrainz request must send the configured User-Agent."""

from __future__ import annotations

import contextlib

from api_clients import musicbrainz_http as mbh


class _Response:
    status_code = 200
    headers = {"etag": '"ua-etag"'}

    def __init__(self, url):
        self.url = type("U", (), {"path": "/ws/2/recording/x"})()

    def raise_for_status(self):
        return None

    def json(self):
        return {"id": "rec-1", "title": "Song"}


class _Session:
    def __init__(self):
        self.headers: list[dict] = []
        self.params: list[dict] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.headers.append(dict(headers or {}))
        self.params.append(dict(params or {}))
        return _Response(url)


def _client(monkeypatch, user_agent: str):
    from helpers import config_helpers

    monkeypatch.setattr(
        config_helpers,
        "get_musicbrainz_user_agent",
        lambda: user_agent,
    )
    monkeypatch.setattr(mbh, "_strict_throttle", lambda: None)
    monkeypatch.setattr(mbh, "_breaker_open", lambda: False)
    monkeypatch.setattr(mbh, "_close_breaker", lambda: None)
    monkeypatch.setattr(mbh, "_reset_transport_failures", lambda: None)

    @contextlib.contextmanager
    def _noop_turn(*_args, **_kwargs):
        yield

    monkeypatch.setattr(mbh, "_scheduled_turn", _noop_turn)
    mbh._ETAG_CACHE.clear()
    session = _Session()
    client = mbh.MusicBrainzHttpClient(http_session=session)
    return client, session


def test_client_headers_use_the_configured_user_agent(monkeypatch):
    configured = "Popularr/Test ( https://example.test/contact )"
    client, session = _client(monkeypatch, configured)

    client._get_direct("recording/11111111-1111-1111-1111-111111111111", params={"fmt": "json"})

    assert session.headers
    assert session.headers[0]["User-Agent"] == configured
    assert session.headers[0].get("Accept") == "application/json"


def test_client_always_requests_json_even_without_explicit_fmt(monkeypatch):
    configured = "Popularr/Test ( https://example.test/contact )"
    client, session = _client(monkeypatch, configured)

    client._get_direct("recording/11111111-1111-1111-1111-111111111111", params={"inc": "ids"})

    assert session.params[0].get("fmt") == "json"


def test_blank_config_falls_back_to_a_valid_default(monkeypatch):
    from helpers import config_helpers

    monkeypatch.setattr(config_helpers, "get_config", lambda: {"musicbrainz": {"user_agent": "   "}})
    ua = config_helpers.get_musicbrainz_user_agent()
    assert ua == config_helpers._DEFAULT_MUSICBRAINZ_USER_AGENT
    assert ua == "Popularr/1.0 ( https://github.com/M0VENTURA/Popularr )"
    assert " (" in ua and ua.endswith(" )")


def test_cover_art_archive_uses_the_configured_user_agent(monkeypatch):
    from api_clients import coverartarchive

    configured = "Popularr/Test ( https://example.test/contact )"
    monkeypatch.setattr(coverartarchive, "get_user_agent", lambda: configured)
    seen: list[dict] = []

    class _FakeCAA:
        def get(self, url, headers=None):
            seen.append(dict(headers or {}))

            class _R:
                status_code = 200
                content = b"art"

            return _R()

    monkeypatch.setattr(coverartarchive, "_caa_client", _FakeCAA())
    coverartarchive.get_release_group_front_image_bytes("rg-1")

    assert seen and seen[0]["User-Agent"] == configured

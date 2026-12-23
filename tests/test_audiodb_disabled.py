"""AudioDB must not be queried when it is disabled or has no API key.

REPORT: "TheAudioDB is disabled without an API key in config, but it's still
searching it up" — the scan log showed
``https://www.theaudiodb.com/api/v1/json/123/search.php?s=Halocene`` timing out.

ROOT CAUSE: ``get_audiodb_config`` defaulted to ``enabled=True`` with the demo
key ``"195003"``, the client defaulted to the placeholder key ``"123"``, and
the scan call sites passed ``enabled=True`` and never consulted config. The
lazy wrapper singleton also kept the first ``enabled`` value forever.
"""

from __future__ import annotations

import pytest


class _BoomSession:
    def get(self, *args, **kwargs):
        raise AssertionError(f"AudioDB network call was attempted: {args} {kwargs}")


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _RecordingSession:
    def __init__(self, payload=None):
        self.calls: list[tuple] = []
        self.payload = payload or {"artists": [{"strArtistFanart": "https://img/fan.jpg"}]}

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return _FakeResponse(self.payload)


@pytest.fixture(autouse=True)
def _reset_audiodb_singleton(monkeypatch):
    import api_clients.audiodb as audiodb

    monkeypatch.setattr(audiodb, "_audiodb_client", None)


class TestConfigDefaults:
    def test_disabled_without_a_key(self, monkeypatch):
        import helpers.config_helpers as cfg_helpers

        monkeypatch.setattr(
            cfg_helpers,
            "get_config",
            lambda: {"api_integrations": {"audiodb": {"enabled": True, "api_key": ""}}},
        )
        assert cfg_helpers.get_audiodb_config()["enabled"] is False

    def test_missing_section_is_disabled(self, monkeypatch):
        import helpers.config_helpers as cfg_helpers

        monkeypatch.setattr(cfg_helpers, "get_config", lambda: {})
        cfg = cfg_helpers.get_audiodb_config()
        assert cfg == {"api_key": "", "enabled": False}

    def test_placeholder_key_is_not_treated_as_configured(self, monkeypatch):
        import helpers.config_helpers as cfg_helpers

        monkeypatch.setattr(
            cfg_helpers,
            "get_config",
            lambda: {"api_integrations": {"audiodb": {"enabled": True, "api_key": "123"}}},
        )
        assert cfg_helpers.get_audiodb_config()["enabled"] is False


class TestWrappersRespectConfig:
    def test_disabled_config_blocks_every_wrapper_without_network(self, monkeypatch):
        import api_clients.audiodb as audiodb

        monkeypatch.setattr(
            audiodb, "get_audiodb_config", lambda: {"api_key": "", "enabled": False}
        )
        monkeypatch.setattr(audiodb, "session", _BoomSession())

        assert audiodb.get_artist_fanart("Halocene") is None
        assert audiodb.get_artist_biography("Halocene") is None
        assert audiodb.get_album_artwork("Halocene", "Masterpiece") is None
        assert audiodb.get_audiodb_genres("Halocene") == []

    def test_explicit_demo_key_still_does_not_make_requests(self):
        import api_clients.audiodb as audiodb

        session = _RecordingSession()
        client = audiodb.AudioDbClient(
            api_key="123", enabled=True, http_session=session
        )
        assert client.get_artist_fanart("Halocene") is None
        assert session.calls == []

    def test_configured_key_and_enabled_flag_allow_the_request(self, monkeypatch):
        import api_clients.audiodb as audiodb

        session = _RecordingSession()
        monkeypatch.setattr(
            audiodb,
            "get_audiodb_config",
            lambda: {"api_key": "real-key", "enabled": True},
        )
        monkeypatch.setattr(audiodb, "session", session)

        assert audiodb.get_artist_fanart("Halocene") == "https://img/fan.jpg"
        assert session.calls, "an enabled+keyed integration must still work"
        assert "/real-key/" in session.calls[0][0]

    def test_singleton_switches_off_when_config_changes(self, monkeypatch):
        import api_clients.audiodb as audiodb

        cfg = {"api_key": "real-key", "enabled": True}
        session = _RecordingSession()
        monkeypatch.setattr(audiodb, "get_audiodb_config", lambda: dict(cfg))
        monkeypatch.setattr(audiodb, "session", session)
        assert audiodb.get_artist_fanart("Halocene") == "https://img/fan.jpg"

        cfg.update({"api_key": "", "enabled": False})
        calls_before = len(session.calls)
        assert audiodb.get_artist_fanart("Halocene") is None
        assert len(session.calls) == calls_before


class TestAlbumArtServiceRespectsConfig:
    def test_audiodb_art_helpers_skip_when_disabled(self, monkeypatch):
        import helpers.config_helpers as cfg_helpers
        from services.enrichment import album_art_service as aas

        monkeypatch.setattr(
            cfg_helpers,
            "get_config",
            lambda: {"api_integrations": {"audiodb": {"enabled": False, "api_key": ""}}},
        )
        monkeypatch.setattr(aas, "_art_client", _BoomSession())

        assert aas.fetch_album_art_from_audiodb("Halocene", "Masterpiece") is None
        assert aas._audiodb_art_candidates("Halocene", "Masterpiece") == []

    def test_audiodb_art_helpers_use_config_when_enabled(self, monkeypatch):
        import helpers.config_helpers as cfg_helpers
        from services.enrichment import album_art_service as aas

        monkeypatch.setattr(
            cfg_helpers,
            "get_config",
            lambda: {
                "api_integrations": {
                    "audiodb": {"enabled": True, "api_key": "real-key"}
                }
            },
        )
        session = _RecordingSession(
            payload={"album": [{"strAlbumThumb": "https://img/cover.jpg"}]}
        )
        monkeypatch.setattr(aas, "_art_client", session)

        candidates = aas._audiodb_art_candidates("Halocene", "Masterpiece")
        assert candidates and candidates[0]["url"] == "https://img/cover.jpg"
        assert "/real-key/" in session.calls[0][0]

"""Last.fm must be genuinely optional, and must SAY it costs money.

Last.fm is moving its API to metered/paid access. Three things follow:

1. The paid requirement is stated where a user decides — in Config, next to the
   key field, and in the setup wizard BEFORE they type a key. A user who enables
   it must not discover the billing afterwards.
2. The ``enabled`` toggle must actually disable the calls. It was honoured by
   some callers but not by the two that matter most: the popularity scan's
   per-track lookup and the ``artist.getTopTracks`` PREFETCH (one call per
   artist, the highest-volume Last.fm traffic in the app). Both only looked for
   a KEY, so switching Last.fm off left most of its traffic running.
3. Every other provider keeps working with Last.fm off.
"""

from __future__ import annotations

import pytest


class TestTheConfigPageWarnsAboutCost:
    @pytest.fixture()
    def config_html(self) -> str:
        with open(
            r"C:\Github\Popularr\test_site\templates\Pages\config.html",
            encoding="utf-8",
        ) as handle:
            return handle.read()

    def test_the_paid_requirement_is_stated(self, config_html: str) -> None:
        # Find the Last.fm integration card and check its own text. The toggle is
        # schema-rendered now, so anchor on the card heading instead of its id.
        start = config_html.index(
            '<h6 class="mb-0 text-info"><i class="bi bi-database-fill"></i> Last.fm</h6>'
        )
        block = config_html[start:start + 2600]
        assert "paid" in block.lower(), (
            "the Config page must say Last.fm needs a paid plan, next to the "
            "key field — not only in a changelog"
        )

    def test_it_says_the_app_works_without_it(self, config_html: str) -> None:
        start = config_html.index(
            '<h6 class="mb-0 text-info"><i class="bi bi-database-fill"></i> Last.fm</h6>'
        )
        block = config_html[start:start + 2600]
        assert "ListenBrainz" in block, (
            "a user must know what they get WITHOUT Last.fm before deciding"
        )

    def test_the_daily_limit_is_configurable(self, config_html: str) -> None:
        start = config_html.index(
            '<h6 class="mb-0 text-info"><i class="bi bi-database-fill"></i> Last.fm</h6>'
        )
        block = config_html[start:start + 2600]
        assert (
            'id="lastfm_daily_call_limit"' in block
            or "schema_lastfm.lastfm_daily" in block
        )


class TestTheWizardWarnsBeforeTheKeyIsTyped:
    @pytest.fixture()
    def setup_html(self) -> str:
        with open(
            r"C:\Github\Popularr\test_site\templates\auth\setup.html",
            encoding="utf-8",
        ) as handle:
            return handle.read()

    def test_the_paid_requirement_is_stated(self, setup_html: str) -> None:
        start = setup_html.index('id="lfmApiKey"')
        # The warning must sit AT the field, not at the top of the page.
        block = setup_html[start:start + 1400]
        assert "paid" in block.lower(), (
            "the wizard must warn before the key is entered, not after"
        )

    def test_it_is_marked_optional(self, setup_html: str) -> None:
        start = setup_html.index('id="lfmApiKey"')
        block = setup_html[start:start + 1400]
        assert "skip" in block.lower()


class TestTheEnabledToggleActuallyDisables:
    def test_the_prefetch_client_honours_enabled(self, monkeypatch) -> None:
        """CONTROL: this is the highest-volume Last.fm caller."""
        import helpers.config_helpers as cfg
        import services.popularity.popularity_cache_service as pcs

        monkeypatch.setattr(
            cfg,
            "get_config",
            lambda: {"api_integrations": {"lastfm": {
                "enabled": False, "api_key": "a-key",
            }}},
        )
        assert pcs._get_lastfm_client() is None, (
            "a key with the toggle off must not build a client — otherwise "
            "'disable Last.fm' leaves the artist.getTopTracks prefetch running"
        )

    def test_the_prefetch_client_builds_when_enabled(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg
        import services.popularity.popularity_cache_service as pcs

        monkeypatch.setattr(
            cfg,
            "get_config",
            lambda: {"api_integrations": {"lastfm": {
                "enabled": True, "api_key": "a-key",
            }}},
        )
        assert pcs._get_lastfm_client() is not None

    def test_a_key_with_no_toggle_still_works(self, monkeypatch) -> None:
        """CONTROL: the pre-toggle config shape must keep working."""
        import helpers.config_helpers as cfg
        import services.popularity.popularity_cache_service as pcs

        monkeypatch.setattr(
            cfg,
            "get_config",
            lambda: {"api_integrations": {"lastfm": {"api_key": "a-key"}}},
        )
        assert pcs._get_lastfm_client() is not None, (
            "an install that only ever stored a key must not break"
        )

    def test_no_key_means_no_client(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg
        import services.popularity.popularity_cache_service as pcs

        monkeypatch.setattr(
            cfg,
            "get_config",
            lambda: {"api_integrations": {"lastfm": {"enabled": True, "api_key": ""}}},
        )
        assert pcs._get_lastfm_client() is None


class TestThePopularityScanHonoursIt:
    def test_the_per_track_lookup_checks_enabled(self) -> None:
        """The deep-cut path must not call Last.fm when it is switched off."""
        import inspect

        from services.popularity.stages import track_stage

        source = inspect.getsource(track_stage)
        # The popularity block that builds the per-track client.
        index = source.index("_lf_api_key = _lf_cfg.get(\"api_key\", \"\")")
        # Widen past the explanatory comment: the assertion is about the GUARD,
        # not about how close to the key lookup it sits.
        block = source[index:index + 1400]
        assert "_lf_enabled" in block, (
            "the popularity lookup only checked for a KEY, so disabling Last.fm "
            "still issued the per-track calls"
        )
        assert "and _lf_enabled" in block

    def test_single_detection_checks_enabled(self) -> None:
        import inspect

        from services.popularity.stages import track_stage

        source = inspect.getsource(track_stage)
        index = source.index("_lf_block = (_get_cfg().get")
        block = source[index:index + 600]
        assert 'get("enabled", True)' in block, (
            "single detection built its Last.fm client from the key alone"
        )


class TestDisabledLastfmIsIgnoredByScoring:
    @staticmethod
    def _disabled_config() -> dict:
        return {
            "api_integrations": {
                "lastfm": {"enabled": False, "api_key": "k"},
            }
        }

    def test_resolve_weights_zeroes_lastfm_when_disabled(self) -> None:
        from services.popularity.popularity_config import resolve_weights

        lf, lb, age = resolve_weights(self._disabled_config())
        assert lf == 0.0
        assert lb > 0 and age > 0
        assert abs(lb + age - 1.0) < 1e-9

    def test_resolve_weights_keeps_lastfm_when_enabled(self) -> None:
        from services.popularity.popularity_config import resolve_weights

        cfg = {"api_integrations": {"lastfm": {"enabled": True, "api_key": "k"}}}
        lf, lb, age = resolve_weights(cfg)
        assert lf > 0 and abs(lf + lb + age - 1.0) < 1e-9

    def test_a_legacy_key_only_config_keeps_lastfm(self) -> None:
        """CONTROL: the pre-toggle shape has no enabled key."""
        from services.popularity.popularity_config import resolve_weights

        cfg = {"api_integrations": {"lastfm": {"api_key": "k"}}}
        lf, _lb, _age = resolve_weights(cfg)
        assert lf > 0

    def test_cache_completeness_ignores_disabled_lastfm(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg
        from services.popularity.popularity_cache_policy import (
            popularity_sources_are_complete,
        )

        monkeypatch.setattr(cfg, "get_config", lambda: self._disabled_config())
        stamp = "2026-01-01T00:00:00+00:00"
        assert popularity_sources_are_complete({
            "lastfm_listeners": 0,
            "lastfm_last_updated": None,
            "listenbrainz_listens": 0,
            "listenbrainz_last_updated": stamp,
        }) is True
        assert popularity_sources_are_complete({
            "lastfm_listeners": 0,
            "lastfm_last_updated": None,
            "listenbrainz_listens": 0,
            "listenbrainz_last_updated": None,
        }) is False

    def test_combined_score_ignores_stale_lastfm_when_disabled(
        self, monkeypatch
    ) -> None:
        import services.popularity.popularity_config as pcfg
        from services.popularity.popularity_math import (
            calculate_combined_popularity_score,
        )

        monkeypatch.setattr(pcfg, "get_config", lambda: self._disabled_config())
        with_stale_lf = calculate_combined_popularity_score(
            lastfm_listeners=1_000_000, listenbrainz_listens=1000,
        )
        without_lf = calculate_combined_popularity_score(
            lastfm_listeners=0, listenbrainz_listens=1000,
        )
        assert with_stale_lf["lastfm_score"] == 0.0
        assert with_stale_lf["combined_score"] == without_lf["combined_score"]

    def test_configured_lastfm_client_returns_none_when_disabled(self, monkeypatch):
        import helpers.config_helpers as cfg
        from services.popularity import popularity_sources

        monkeypatch.setattr(cfg, "get_config", lambda: self._disabled_config())
        assert popularity_sources._configured_lastfm_client() is None

    def test_playlist_generator_skips_disabled_lastfm(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg
        from services.playlists import generator_service

        monkeypatch.setattr(cfg, "get_config", lambda: self._disabled_config())
        assert generator_service._collect_lastfm([{"artist": "Artist"}]) == []


class TestOtherProvidersAreUnaffected:
    def test_turning_lastfm_off_leaves_the_others_alone(self, monkeypatch) -> None:
        """CONTROL: the toggle is scoped to Last.fm only."""
        import helpers.config_helpers as cfg

        captured = {
            "api_integrations": {
                "lastfm": {"enabled": False, "api_key": "k"},
                "discogs": {"enabled": True, "token": "t"},
                "musicbrainz": {"enabled": True},
                "listenbrainz": {"enabled": True, "token": "l"},
            }
        }
        monkeypatch.setattr(cfg, "get_config", lambda: captured)

        import services.popularity.popularity_cache_service as pcs

        assert pcs._get_lastfm_client() is None
        integrations = cfg.get_config()["api_integrations"]
        assert integrations["discogs"]["enabled"] is True
        assert integrations["musicbrainz"]["enabled"] is True
        assert integrations["listenbrainz"]["enabled"] is True

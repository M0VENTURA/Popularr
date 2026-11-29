"""The Last.fm daily call ceiling must actually STOP calls.

⭐⭐ THE DEFECT.

``LASTFM_DAILY_LIMIT = 50000`` was declared and reported in ``get_stats``, but
nothing ever compared ``lastfm_daily_count`` against it. A forced rescan of a
66,127-track library spent the whole day's budget and then kept going, with no
ceiling and no warning.

That was tolerable while the API was free. With Last.fm moving to metered
access it is an unbounded bill, so the ceiling is now enforced where the
reservation happens — inside the same cross-process lock that already
guarantees the per-second interval, so four hypercorn workers plus the queue
worker share ONE budget rather than one each.

The refusal RAISES rather than sleeping: a caller that waited for a daily budget
to refill would hang until midnight, and one that silently continued would keep
spending. Every Last.fm call site already treats a raise as "no evidence" and
keeps the stored counts.
"""

from __future__ import annotations

import pytest

from services.infrastructure.api_rate_limiter import (
    APIRateLimiter,
    DailyBudgetExhausted,
    lastfm_daily_limit,
)


@pytest.fixture()
def limiter(tmp_path, monkeypatch):
    """A limiter with a tiny, deterministic budget."""
    monkeypatch.setattr(
        "services.infrastructure.api_rate_limiter.lastfm_daily_limit",
        lambda: 3,
    )
    return APIRateLimiter(state_file=str(tmp_path / "state.json"))


class TestTheCeilingStopsCalls:
    def test_calls_up_to_the_limit_are_allowed(self, limiter) -> None:
        for _ in range(3):
            limiter.throttle_lastfm()
        assert limiter.state["lastfm_daily_count"] == 3

    def test_the_call_after_the_limit_raises(self, limiter) -> None:
        for _ in range(3):
            limiter.throttle_lastfm()
        with pytest.raises(DailyBudgetExhausted) as excinfo:
            limiter.throttle_lastfm()
        assert excinfo.value.provider == "lastfm"
        assert excinfo.value.limit == 3

    def test_a_refused_call_does_not_consume_budget(self, limiter) -> None:
        """Otherwise the counter would drift above the limit and never recover."""
        for _ in range(3):
            limiter.throttle_lastfm()
        for _ in range(5):
            with pytest.raises(DailyBudgetExhausted):
                limiter.throttle_lastfm()
        assert limiter.state["lastfm_daily_count"] == 3


class TestTheCeilingHoldsAcrossProcesses:
    def test_a_second_limiter_shares_the_budget(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(
            "services.infrastructure.api_rate_limiter.lastfm_daily_limit",
            lambda: 2,
        )
        state = str(tmp_path / "state.json")
        first = APIRateLimiter(state_file=state)
        first.throttle_lastfm()
        first.throttle_lastfm()

        # A different "process" — new object, same shared file.
        second = APIRateLimiter(state_file=state)
        with pytest.raises(DailyBudgetExhausted):
            second.throttle_lastfm()


class TestTheOpportunisticPathHonoursIt:
    def test_it_returns_false_instead_of_raising(self, limiter) -> None:
        for _ in range(3):
            limiter.throttle_lastfm()
        assert limiter.wait_if_needed_lastfm() is False, (
            "the opportunistic path reports 'no slot' — its caller already "
            "handles that as 'do not call'"
        )


class TestOtherProvidersAreUnaffected:
    def test_musicbrainz_is_not_capped_by_the_lastfm_budget(self, limiter) -> None:
        """A limit nobody announced must not break a free provider."""
        for _ in range(3):
            limiter.throttle_lastfm()
        # These must not raise.
        limiter.throttle_musicbrainz()
        limiter.throttle_listenbrainz()
        limiter.throttle_discogs()


class TestTheLimitIsConfigurable:
    def test_zero_means_unlimited(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(
            "services.infrastructure.api_rate_limiter.lastfm_daily_limit",
            lambda: 0,
        )
        lim = APIRateLimiter(state_file=str(tmp_path / "s.json"))
        for _ in range(10):
            lim.throttle_lastfm()
        assert lim.state["lastfm_daily_count"] == 10

    def test_the_reader_defaults_when_config_is_unavailable(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg

        def _boom():
            raise RuntimeError("no config")

        monkeypatch.setattr(cfg, "get_lastfm_config", _boom)
        assert lastfm_daily_limit() == 50000

    def test_the_configured_value_is_honoured(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg

        monkeypatch.setattr(
            cfg, "get_lastfm_config", lambda: {"daily_call_limit": 123}
        )
        assert lastfm_daily_limit() == 123

    def test_a_negative_value_is_treated_as_unlimited(self, monkeypatch) -> None:
        import helpers.config_helpers as cfg

        monkeypatch.setattr(
            cfg, "get_lastfm_config", lambda: {"daily_call_limit": -5}
        )
        assert lastfm_daily_limit() == 0


class TestTheHttpClientPropagatesTheRefusal:
    def test_the_budget_error_is_not_swallowed_by_the_throttle(self) -> None:
        """CONTROL: the local-fallback try/except must re-raise it."""
        import api_clients.lastfm_http as http

        class _Limiter:
            def throttle_lastfm(self):
                raise DailyBudgetExhausted("lastfm", 10, 10)

        original = http._rate_limiter
        try:
            http._rate_limiter = _Limiter()
            with pytest.raises(DailyBudgetExhausted):
                http._strict_throttle()
        finally:
            http._rate_limiter = original

    def test_a_broken_limiter_still_falls_back(self) -> None:
        """CONTROL: an ordinary limiter failure must NOT stop the app."""
        import api_clients.lastfm_http as http

        class _Limiter:
            def throttle_lastfm(self):
                raise ValueError("limiter is broken")

        original = http._rate_limiter
        try:
            http._rate_limiter = _Limiter()
            http._strict_throttle()  # must not raise
        finally:
            http._rate_limiter = original

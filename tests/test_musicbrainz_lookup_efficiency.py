"""Lookup-efficiency behaviour added on top of the shared cache.

* canonical queue keys (``inc`` token order must not create a second request)
* the breaker-gated recent-failure memo (duplicate lookups for an entity that
  just failed are dropped while the breaker is open, never while it is closed)
* the breaker escalation level persists across brief recoveries
* per-scan lookup accounting
"""

from __future__ import annotations

import time

import pytest


def _reset_breaker(monkeypatch):
    import api_clients.musicbrainz_http as mb

    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_UNTIL", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_LEVEL", 0)
    monkeypatch.setattr(mb, "_CIRCUIT_LAST_OPEN_AT", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_LAST_WARNING_AT", 0.0)
    monkeypatch.setattr(mb, "_CIRCUIT_OPEN_COUNT", 0)
    monkeypatch.setattr(mb, "_HTTP_FAILURES", 0)
    monkeypatch.setattr(mb, "_CIRCUIT_DROP_COUNT", 0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_AT", 0.0)
    monkeypatch.setattr(mb, "_SHARED_BREAKER_CACHE_EPOCH", 0.0)
    mb._RECENT_FAILURES.clear()
    return mb


class TestCanonicalQueueKey:
    def test_inc_token_order_does_not_create_a_different_key(self):
        from services.enrichment.musicbrainz_request_dispatcher import (
            _canonical_params,
        )

        assert _canonical_params({"inc": "releases+artist-credits"}) == _canonical_params(
            {"inc": "artist-credits+releases"}
        )
        assert _canonical_params({"inc": "a+b+a"})["inc"] == "a+b"

    def test_other_params_are_left_alone(self):
        from services.enrichment.musicbrainz_request_dispatcher import (
            _canonical_params,
        )

        assert _canonical_params({"query": "x", "limit": 5}) == {
            "query": "x",
            "limit": 5,
        }


class TestRecentFailureMemo:
    def test_duplicate_background_lookup_is_dropped_while_the_breaker_is_open(
        self, monkeypatch
    ):
        mb = _reset_breaker(monkeypatch)
        monkeypatch.setattr(mb, "_strict_throttle", lambda: None)
        mb._CIRCUIT_OPEN_UNTIL = time.monotonic() + 30
        mb._mark_recent_failure("release-group/", {"query": "x", "fmt": "json"})

        calls = []

        class _Session:
            def get(self, url, **_kwargs):
                calls.append(url)
                return {"ok": True}

        client = mb.MusicBrainzHttpClient(http_session=_Session())
        drops_before = mb.circuit_drop_count()

        assert client.get("release-group/", params={"query": "x"}) == {}
        assert calls == [], "the memoised failure must not reach the wire"
        assert mb.circuit_drop_count() == drops_before + 1

    def test_a_foreground_request_ignores_the_memo(self, monkeypatch):
        mb = _reset_breaker(monkeypatch)
        from services.foreground_priority import foreground_mode

        mb._CIRCUIT_OPEN_UNTIL = time.monotonic() + 30
        mb._mark_recent_failure("release-group/", {"query": "x", "fmt": "json"})

        client = mb.MusicBrainzHttpClient(enabled=True)
        client._get_direct = lambda endpoint, *, params=None, timeout=None: {
            "direct": True
        }

        with foreground_mode(True):
            assert client.get("release-group/", params={"query": "x"}) == {
                "direct": True
            }

    def test_closing_the_breaker_clears_the_memo(self, monkeypatch):
        mb = _reset_breaker(monkeypatch)
        mb._mark_recent_failure("release-group/", {"query": "x", "fmt": "json"})
        assert mb._recent_failure_seen("release-group/", {"query": "x", "fmt": "json"})

        mb._close_breaker()

        assert not mb._recent_failure_seen(
            "release-group/", {"query": "x", "fmt": "json"}
        )

    def test_the_memo_outlasts_the_longest_breaker_window(self, monkeypatch):
        mb = _reset_breaker(monkeypatch)
        assert mb._RECENT_FAILURE_TTL_SECONDS >= max(mb._CIRCUIT_BACKOFF_SECONDS), (
            "a 20 s memo expired inside an escalated 300 s breaker hold"
        )
        key = mb._recent_failure_key("release-group/", {"query": "x", "fmt": "json"})
        mb._RECENT_FAILURES[key] = time.monotonic() - 25.0
        assert mb._recent_failure_seen("release-group/", {"query": "x", "fmt": "json"})


class TestBreakerEscalationPersistence:
    def test_level_is_kept_across_a_brief_recovery(self, monkeypatch):
        mb = _reset_breaker(monkeypatch)

        with mb._CIRCUIT_LOCK:
            _until, first, _warn, _count = mb._open_circuit_locked()
        assert first == 10.0
        assert mb._CIRCUIT_LEVEL == 1

        # One success closes the breaker soon after the open.
        mb._close_breaker()
        assert mb._CIRCUIT_LEVEL == 1, "a brief recovery must not reset the ladder"

        with mb._CIRCUIT_LOCK:
            _until, second, _warn, _count = mb._open_circuit_locked()
        assert second == 30.0, "the next outage must escalate, not restart at 10s"

    def test_level_resets_after_a_sustained_quiet_period(self, monkeypatch):
        mb = _reset_breaker(monkeypatch)

        with mb._CIRCUIT_LOCK:
            mb._open_circuit_locked()
        monkeypatch.setattr(
            mb, "_CIRCUIT_LAST_OPEN_AT", time.monotonic() - 10_000.0
        )

        mb._close_breaker()

        assert mb._CIRCUIT_LEVEL == 0


class TestLookupAccounting:
    def test_snapshot_counts_outcomes_and_endpoint_families(self):
        from api_clients import musicbrainz_http as mb

        mb.lookup_stats_snapshot(reset=True)
        mb.log_musicbrainz_lookup_outcome(
            request_id="a",
            outcome="ok",
            endpoint="recording/abc",
            params={},
            priority=3,
            started=time.monotonic(),
        )
        mb.log_musicbrainz_lookup_outcome(
            request_id="b",
            outcome="http_5xx",
            endpoint="release/xyz",
            params={},
            priority=3,
            started=time.monotonic(),
        )
        mb.log_musicbrainz_lookup_outcome(
            request_id="c",
            outcome="cache",
            endpoint="recording/abc",
            params={},
            priority=3,
            started=time.monotonic(),
        )

        snap = mb.lookup_stats_snapshot(reset=True)
        assert snap["total"] == 3
        assert snap["by_outcome"]["ok"] == 1
        assert snap["by_outcome"]["http_5xx"] == 1
        assert snap["by_endpoint"]["recording"] == 2
        assert snap["by_endpoint"]["release"] == 1
        assert mb.lookup_stats_snapshot()["total"] == 0

    def test_a_detail_cache_hit_is_counted_as_a_cache_lookup(self):
        """get_release() serves from its own LRU — that hit must appear in the summary."""
        from api_clients import musicbrainz_http as mb

        mb.lookup_stats_snapshot(reset=True)
        client = mb.MusicBrainzHttpClient(enabled=True)
        calls: list[str] = []
        client.get = lambda endpoint, **kwargs: (  # type: ignore[method-assign]
            calls.append(endpoint) or {"id": "rid-1", "media": []}
        )
        mb._RELEASE_DETAIL_CACHE.clear()
        rid = "00000000-0000-0000-0000-000000000001"
        try:
            first = client.get_release(rid)
            second = client.get_release(rid)
        finally:
            mb._RELEASE_DETAIL_CACHE.clear()

        assert first and second
        assert len(calls) == 1, "the second fetch must be served from the detail cache"
        snap = mb.lookup_stats_snapshot(reset=True)
        assert snap["by_outcome"].get("cache") == 1
        assert snap["by_endpoint"].get("release", 0) >= 1

    def test_snapshot_reads_counters_written_by_another_process(self):
        from api_clients import musicbrainz_cache_store as store
        from api_clients import musicbrainz_http as mb

        mb.lookup_stats_snapshot(reset=True)
        # Another process (e.g. the dispatcher-owning QueueWorker) logs its
        # outcomes into the shared counters.
        store.increment_many(
            ["lookup:total", "lookup:outcome:ok", "lookup:endpoint:release"]
        )

        snap = mb.lookup_stats_snapshot(reset=True)

        assert snap["total"] == 1
        assert snap["by_outcome"]["ok"] == 1
        assert snap["by_endpoint"]["release"] == 1
        assert mb.lookup_stats_snapshot()["total"] == 0

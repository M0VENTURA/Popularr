"""Negative release-group results in single detection must not poison the cache."""

from __future__ import annotations

import pytest

from api_clients import musicbrainz_http as mbh
from services.enrichment import single_detection_service as sds


class _ScriptedClient:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def search_release_groups(self, query, limit=10):
        self.calls += 1
        action = self.script.pop(0) if self.script else []
        if isinstance(action, Exception):
            raise action
        if callable(action):
            return action()
        return action


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    sds._mb_single_rg_cache.clear()
    sds._mb_single_rg_inflight.clear()
    monkeypatch.setattr(mbh, "circuit_drop_count", lambda: 0)
    monkeypatch.setattr(mbh, "circuit_remaining_seconds", lambda: 0.0)
    yield
    sds._mb_single_rg_cache.clear()
    sds._mb_single_rg_inflight.clear()


def test_a_clean_empty_result_is_cached():
    client = _ScriptedClient([[]])

    assert sds._cached_mb_release_group_search("q", 25, client) == []
    assert sds._cached_mb_release_group_search("q", 25, client) == []
    assert client.calls == 1


def test_provider_drop_is_not_cached_as_an_empty_answer(monkeypatch):
    drops = {"value": 0}
    monkeypatch.setattr(mbh, "circuit_drop_count", lambda: drops["value"])
    client = _ScriptedClient([
        lambda: drops.__setitem__("value", drops["value"] + 1) or [],
        [{"id": "release-group-1"}],
    ])

    assert sds._cached_mb_release_group_search("q", 25, client) == []
    assert sds._cached_mb_release_group_search("q", 25, client) == [
        {"id": "release-group-1"}
    ]
    assert client.calls == 2


def test_an_exception_is_not_cached():
    client = _ScriptedClient([
        RuntimeError("provider offline"),
        [{"id": "release-group-1"}],
    ])

    assert sds._cached_mb_release_group_search("q", 25, client) == []
    assert sds._cached_mb_release_group_search("q", 25, client) == [
        {"id": "release-group-1"}
    ]
    assert client.calls == 2


def test_an_open_breaker_is_not_cached(monkeypatch):
    monkeypatch.setattr(mbh, "circuit_remaining_seconds", lambda: 30.0)
    client = _ScriptedClient([[], [{"id": "release-group-1"}]])

    assert sds._cached_mb_release_group_search("q", 25, client) == []
    assert sds._cached_mb_release_group_search("q", 25, client) == [
        {"id": "release-group-1"}
    ]
    assert client.calls == 2


def test_entries_expire_after_the_ttl(monkeypatch):
    monkeypatch.setattr(sds, "_MB_SINGLE_RG_CACHE_TTL_SECONDS", 0)
    client = _ScriptedClient([[], []])

    sds._cached_mb_release_group_search("q", 25, client)
    sds._cached_mb_release_group_search("q", 25, client)
    assert client.calls == 2


def test_concurrent_identical_searches_share_one_request():
    import threading
    import time

    started = threading.Event()
    release = threading.Event()

    class _SlowClient:
        calls = 0

        def search_release_groups(self, query, limit=10):
            self.calls += 1
            started.set()
            release.wait(timeout=2.0)
            return [{"id": "release-group-1", "title": "Song", "primary-type": "Single"}]

    client = _SlowClient()
    results: list[list[dict]] = []

    first = threading.Thread(
        target=lambda: results.append(
            sds._cached_mb_release_group_search("same-q", 25, client)
        )
    )
    first.start()
    assert started.wait(timeout=2.0)
    second = threading.Thread(
        target=lambda: results.append(
            sds._cached_mb_release_group_search("same-q", 25, client)
        )
    )
    second.start()
    time.sleep(0.05)
    release.set()
    first.join(timeout=3.0)
    second.join(timeout=3.0)

    assert client.calls == 1, "concurrent callers must coalesce one MB search"
    assert all(r == [{"id": "release-group-1", "title": "Song", "primary-type": "Single"}] for r in results)


def test_title_lookup_uses_one_query_and_aborts_on_provider_drop(monkeypatch):
    from api_clients import musicbrainz_http as mbh

    queries: list[str] = []
    drops = {"value": 0}

    class _Client:
        def search_release_groups(self, query, limit=10):
            queries.append(query)
            drops["value"] += 1
            return []

    class _Service:
        def is_single(self, *args, **kwargs):
            raise AssertionError("service fallback must be skipped during an MB outage")

    monkeypatch.setattr(mbh, "circuit_drop_count", lambda: drops["value"])
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_service",
        lambda *a, **k: _Service(),
    )

    result = sds._detect_musicbrainz(
        "Deep Cut",
        "Artist",
        "artist-1",
        album_track_count=12,
        mb_client=_Client(),
    )

    assert result["matched"] is False
    assert len(queries) == 1, "a dropped title query must not trigger more queries"
    assert "primarytype:" not in queries[0]
    assert 'releasegroup:"deep cut"' in queries[0]

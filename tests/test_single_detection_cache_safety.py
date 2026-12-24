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
    monkeypatch.setattr(mbh, "circuit_drop_count", lambda: 0)
    monkeypatch.setattr(mbh, "circuit_remaining_seconds", lambda: 0.0)
    yield
    sds._mb_single_rg_cache.clear()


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

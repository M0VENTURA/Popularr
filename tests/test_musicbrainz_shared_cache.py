"""The MusicBrainz LRU caches are shared across processes via the state-dir store.

The app runs several WebUI workers + the queue worker + the scan process; the
per-process LRUs made each of them re-fetch the same release/recording. The
caches are now layered over a small SQLite store in ``SCAN_STATE_DIR``.
"""

from __future__ import annotations

import os
import time

import pytest


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    from api_clients import musicbrainz_cache_store as store

    monkeypatch.setenv("MUSICBRAINZ_CACHE_DB", str(tmp_path / "mb.sqlite3"))
    store.reset_for_tests()
    yield
    store.reset_for_tests()


def _fresh_cache(namespace: str, **kwargs):
    from api_clients.musicbrainz_http import _LruCache

    return _LruCache(max_size=100, namespace=namespace, **kwargs)


def test_an_entry_set_in_one_cache_is_visible_to_another_instance():
    first = _fresh_cache("shared_test_detail")
    second = _fresh_cache("shared_test_detail")

    first.set("rec-1::inc", {"id": "rec-1", "title": "Song"})

    assert second.get("rec-1::inc") == {"id": "rec-1", "title": "Song"}


def test_namespaces_are_isolated():
    first = _fresh_cache("ns_a")
    second = _fresh_cache("ns_b")

    first.set("k", {"a": 1})

    assert second.get("k") is None


def test_clear_removes_the_shared_entry():
    first = _fresh_cache("shared_clear")
    first.set("k", {"a": 1})

    second = _fresh_cache("shared_clear")
    second.clear()

    third = _fresh_cache("shared_clear")
    assert third.get("k") is None


def test_the_etag_monotonic_stamp_survives_a_cross_process_read():
    first = _fresh_cache("shared_etag", ts_index=2)
    set_at = time.monotonic()
    first.set("etag::release/1::", ['"abc"', {"id": "rel-1"}, set_at])

    # A "different process": fresh LRU, same store. Its age arithmetic must
    # yield ~0, not a huge/negative number from a foreign monotonic clock.
    second = _fresh_cache("shared_etag", ts_index=2)
    value = second.get("etag::release/1::")
    assert value is not None
    assert value[0] == '"abc"'
    assert value[1] == {"id": "rel-1"}
    age = time.monotonic() - float(value[2])
    assert -0.05 <= age <= 5.0, age


def test_a_scalar_not_found_stamp_survives_a_cross_process_read():
    first = _fresh_cache("shared_nf", scalar_ts=True)
    first.set("k", time.monotonic() - 10.0)

    second = _fresh_cache("shared_nf", scalar_ts=True)
    stamp = second.get("k")
    assert stamp is not None
    age = time.monotonic() - float(stamp)
    assert 5.0 <= age <= 60.0, age


def test_an_expired_shared_entry_is_not_served():
    first = _fresh_cache("shared_ttl", shared_ttl_seconds=0.01)
    first.set("k", {"v": 1})
    time.sleep(0.05)

    second = _fresh_cache("shared_ttl", shared_ttl_seconds=0.01)
    assert second.get("k") is None


def test_it_still_works_in_memory_when_the_store_is_unavailable(monkeypatch):
    from api_clients import musicbrainz_cache_store as store

    monkeypatch.setattr(store, "_DISABLED", True)
    cache = _fresh_cache("shared_disabled")
    cache.set("k", {"v": 1})
    assert cache.get("k") == {"v": 1}


def test_maintenance_drops_expired_entries():
    from api_clients import musicbrainz_cache_store as store

    store.set("lifecycle_ns", "old", {"v": 1})
    time.sleep(0.02)

    result = store.maintenance(max_age_seconds=0.001, max_total_bytes=0)

    assert result["removed_expired"] >= 1
    assert store.get("lifecycle_ns", "old") is None


def test_maintenance_enforces_the_total_size_budget():
    from api_clients import musicbrainz_cache_store as store

    store.set("budget_ns", "first", "x" * 2000)
    time.sleep(0.02)
    store.set("budget_ns", "second", "y" * 2000)

    result = store.maintenance(max_age_seconds=3600.0, max_total_bytes=2500)

    assert result["removed_budget"] >= 1
    assert store.get("budget_ns", "first") is None, "the oldest rows go first"
    assert store.get("budget_ns", "second") == "y" * 2000
    assert store.stats()["bytes"] <= 2500


def test_counters_are_shared_and_resettable():
    from api_clients import musicbrainz_cache_store as store

    store.increment_many(
        ["lookup:total", "lookup:outcome:ok", "lookup:endpoint:recording"]
    )
    store.increment("lookup:total")

    counters = store.read_counters("lookup:")
    assert counters == {
        "lookup:total": 2,
        "lookup:outcome:ok": 1,
        "lookup:endpoint:recording": 1,
    }
    assert store.reset_and_read_counters("lookup:") == counters
    assert store.read_counters("lookup:") == {}

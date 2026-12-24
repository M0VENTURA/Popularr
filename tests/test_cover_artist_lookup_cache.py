"""Cover-detector artist lookups are cached process-wide, but never poisoned."""

from __future__ import annotations

import pytest

from services.enrichment import cover_detector_impl as cd


class _FakeMB:
    def __init__(self, *, empty: bool = False):
        self.empty = empty
        self.search_calls = 0
        self.artist_calls = 0

    def search_artists(self, query, limit=10):
        self.search_calls += 1
        if self.empty:
            return []
        return [{"id": "artist-1", "name": "Metallica"}]

    def get_artist(self, artist_id, inc="", timeout=None):
        self.artist_calls += 1
        return {
            "id": artist_id,
            "relations": [
                {
                    "type": "member of band",
                    "artist": {"id": "band-1", "name": "James Hetfield"},
                }
            ],
        }


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    cd._clear_process_artist_caches()
    monkeypatch.setattr(cd, "_raw_mb_circuit_drops", lambda: 0)
    monkeypatch.setattr(cd, "_mb_circuit_remaining", lambda: 0.0)
    yield
    cd._clear_process_artist_caches()


def _detector(monkeypatch, fake):
    monkeypatch.setattr(cd, "get_shared_mb_client", lambda: fake)
    return cd.CoverDetector()


def test_band_members_are_shared_across_detector_instances(monkeypatch):
    fake = _FakeMB()
    first = _detector(monkeypatch, fake)
    second = _detector(monkeypatch, fake)

    assert first._get_band_members("Metallica") == ["James Hetfield"]
    assert second._get_band_members("metallica") == ["James Hetfield"]
    assert fake.search_calls == 1
    assert fake.artist_calls == 1


def test_artist_bands_are_shared_across_detector_instances(monkeypatch):
    fake = _FakeMB()
    first = _detector(monkeypatch, fake)
    second = _detector(monkeypatch, fake)

    assert first._artist_bands("artist-1") == [
        {"id": "band-1", "name": "James Hetfield", "kind": "band"}
    ]
    assert second._artist_bands("artist-1") == first._artist_bands("artist-1")
    assert fake.artist_calls == 1


def test_a_failed_artist_lookup_is_not_cached_process_wide(monkeypatch):
    fake = _FakeMB()
    first = _detector(monkeypatch, fake)
    first._mb_call = lambda *_a, **_k: None

    assert first._get_band_members("Metallica") == []

    second = _detector(monkeypatch, fake)
    assert second._get_band_members("Metallica") == ["James Hetfield"]
    assert fake.search_calls == 1


def test_a_confirmed_empty_artist_lookup_is_cached(monkeypatch):
    fake = _FakeMB(empty=True)
    first = _detector(monkeypatch, fake)
    second = _detector(monkeypatch, fake)

    assert first._get_band_members("Unknown Artist") == []
    assert second._get_band_members("Unknown Artist") == []
    assert fake.search_calls == 1

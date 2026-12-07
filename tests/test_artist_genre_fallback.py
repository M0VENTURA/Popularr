"""Artist genre fallback: external evidence only, classified, deterministic."""

from __future__ import annotations

import pytest

from services.enrichment import genre_aggregation_service as gas


@pytest.fixture(autouse=True)
def _clear_cache():
    gas._ARTIST_GENRE_FALLBACK_CACHE.clear()
    yield
    gas._ARTIST_GENRE_FALLBACK_CACHE.clear()


def test_moods_and_geography_never_fill_an_artist_slot():
    out = gas._merge_artist_genre_sources(
        {"musicbrainz": [
            "Atmospheric", "Energetic", "Dark", "female vocalists",
            "Australian", "Danish", "South Korea", "video games",
            "5+ Wochen", "Eurovision",
        ]},
        max_genres=2,
    )
    assert out == []


def test_a_real_genre_survives_alongside_noise():
    out = gas._merge_artist_genre_sources(
        {"musicbrainz": ["Atmospheric", "Energetic", "Black Metal"]},
        max_genres=2,
    )
    assert out == ["Black Metal"]


def test_the_fallback_is_capped_at_two_slots():
    out = gas._merge_artist_genre_sources(
        {"musicbrainz": [
            "Black Metal", "Death Metal", "Thrash Metal", "Doom Metal",
        ]},
        max_genres=2,
    )
    assert len(out) == 2


def test_popularr_output_is_not_artist_evidence(monkeypatch):
    """The local branch re-fed Popularr's own genres back in."""
    monkeypatch.setattr(
        gas, "_artist_genres_from_library",
        lambda *a, **k: pytest.fail("library genres must not seed the fallback"),
        raising=False,
    )
    monkeypatch.setattr(gas, "_artist_genres_from_musicbrainz", lambda a: ["Black Metal"])
    monkeypatch.setattr(gas, "_artist_genres_from_discogs", lambda a: [])
    monkeypatch.setattr(gas, "_artist_genres_from_lastfm", lambda a: [])

    assert gas.fallback_genres_for_artist("Rammstein") == ["Black Metal"]


def test_the_same_artist_resolves_once(monkeypatch):
    calls = {"n": 0}

    def _mb(_artist):
        calls["n"] += 1
        return ["Black Metal"]

    monkeypatch.setattr(gas, "_artist_genres_from_musicbrainz", _mb)
    monkeypatch.setattr(gas, "_artist_genres_from_discogs", lambda a: [])
    monkeypatch.setattr(gas, "_artist_genres_from_lastfm", lambda a: [])

    first = gas.fallback_genres_for_artist("Korn")
    for _ in range(5):
        assert gas.fallback_genres_for_artist("Korn") == first
    assert calls["n"] == 1, "one provider lookup per artist per run"


def test_an_empty_result_is_cached_too(monkeypatch):
    calls = {"n": 0}

    def _mb(_artist):
        calls["n"] += 1
        return []

    monkeypatch.setattr(gas, "_artist_genres_from_musicbrainz", _mb)
    monkeypatch.setattr(gas, "_artist_genres_from_discogs", lambda a: [])
    monkeypatch.setattr(gas, "_artist_genres_from_lastfm", lambda a: [])

    assert gas.fallback_genres_for_artist("Nirvana") == []
    assert gas.fallback_genres_for_artist("Nirvana") == []
    assert calls["n"] == 1, "a failure must not be re-resolved every track"

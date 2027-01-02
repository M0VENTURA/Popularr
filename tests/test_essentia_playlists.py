"""Tests for the Essentia audio-feature curated playlists.

Covers the config-gated builders in finalise_stage:
  * tempo/dance bands, loudness dynamics, harmonic key, mood pairs
  * ``essentia_playlists_min_stars`` floor (0 disables)
  * ``essentia_playlists_scope`` — system-wide vs genre-wide
  * ``mood_playlists_scope`` — genre-wide prefixes the main genre
"""
from __future__ import annotations

import pytest

from services.popularity.stages import finalise_stage as fs


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []

    def sync(self, name, pool, **_kwargs):
        self.calls.append((name, [str(r.get("id")) for r in pool]))
        return True

    def names(self) -> list[str]:
        return [name for name, _ids in self.calls]


@pytest.fixture
def rec(monkeypatch):
    recorder = _Recorder()
    monkeypatch.setattr(fs, "_sync_single_curated_playlist", recorder.sync)
    monkeypatch.setattr(fs, "_dedupe_curated_pool", lambda pool: list(pool))
    monkeypatch.setattr(fs, "_display_genre", lambda key: str(key).title())
    monkeypatch.setattr(
        fs, "_row_main_genre_label", lambda row: str(row.get("main_genre") or "")
    )
    return recorder


def _row(track_id: str, **overrides):
    base = {
        "id": track_id,
        "stars": 5,
        "bpm": 0.0,
        "danceability": 0.0,
        "loudness_lufs": None,
        "musical_key": None,
        "mood": None,
        "genres": None,
        "main_genre": "",
    }
    base.update(overrides)
    return base


def _batch(prefix: str, count: int, **overrides):
    return [_row(f"{prefix}{i}", **overrides) for i in range(count)]


def _cfg(**overrides):
    base = {
        "essentia_playlists_enabled": True,
        "essentia_playlists_min_stars": 4,
        "essentia_playlists_scope": "system",
        "essentia_tempo_playlists_enabled": False,
        "essentia_dynamics_playlists_enabled": False,
        "essentia_harmonic_playlist_enabled": False,
        "essentia_mood_pair_playlists_enabled": False,
        "essentia_playlists_min_tracks": 5,
        "essentia_playlists_max_tracks": 50,
    }
    base.update(overrides)
    return base


class TestTempoAndDynamics:
    def test_tempo_bands_build_system_wide(self, rec) -> None:
        rows = (
            _batch("cool", 5, bpm=80)
            + _batch("warm", 5, bpm=105)
            + _batch("peak", 5, bpm=128, danceability=0.8)
        )
        written = fs._create_essentia_playlists(
            _cfg(essentia_tempo_playlists_enabled=True), rows
        )
        assert written == 3
        assert rec.names() == ["Cool Down - Mix", "Warm Up - Mix", "Peak Hour - Mix"]
        assert rec.calls[0][1] == [f"cool{i}" for i in range(5)]

    def test_min_stars_floor_is_applied(self, rec) -> None:
        rows = _batch("a", 5, bpm=80) + _batch("b", 3, bpm=80, stars=3)
        fs._create_essentia_playlists(
            _cfg(essentia_tempo_playlists_enabled=True, essentia_playlists_min_stars=4),
            rows,
        )
        assert rec.calls and all(i.startswith("a") for i in rec.calls[0][1])
        assert len(rec.calls[0][1]) == 5

    def test_min_stars_zero_disables_the_floor(self, rec) -> None:
        rows = _batch("a", 3, bpm=80, stars=1) + _batch("b", 2, bpm=80, stars=2)
        written = fs._create_essentia_playlists(
            _cfg(essentia_tempo_playlists_enabled=True, essentia_playlists_min_stars=0),
            rows,
        )
        assert written == 1
        assert len(rec.calls[0][1]) == 5

    def test_dynamics_bands_use_loudness_lufs(self, rec) -> None:
        rows = (
            _batch("q", 5, loudness_lufs=-20.0)
            + _batch("l", 5, loudness_lufs=-6.0)
            + _batch("n", 5, loudness_lufs=None)
        )
        written = fs._create_essentia_playlists(
            _cfg(essentia_dynamics_playlists_enabled=True), rows
        )
        assert written == 2
        assert rec.names() == ["Quiet Wind-down - Mix", "Loud & Raw - Mix"]


class TestScope:
    def test_genre_scope_prefixes_the_main_genre(self, rec) -> None:
        rows = (
            _batch("r", 5, bpm=80, main_genre="Rock")
            + _batch("p", 5, bpm=80, main_genre="Pop")
            + _batch("x", 5, bpm=80, main_genre="")
        )
        written = fs._create_essentia_playlists(
            _cfg(
                essentia_tempo_playlists_enabled=True,
                essentia_playlists_scope="genre",
            ),
            rows,
        )
        assert written == 2
        assert rec.names() == ["Pop - Cool Down - Mix", "Rock - Cool Down - Mix"]
        assert rec.calls[0][1] == [f"p{i}" for i in range(5)]

    def test_rows_without_a_main_genre_are_dropped_in_genre_scope(self, rec) -> None:
        rows = _batch("x", 6, bpm=80, main_genre="")
        written = fs._create_essentia_playlists(
            _cfg(
                essentia_tempo_playlists_enabled=True,
                essentia_playlists_scope="genre",
            ),
            rows,
        )
        assert written == 0 and rec.calls == []


class TestHarmonicAndMoodPairs:
    def test_harmonic_requires_a_musical_key(self, rec) -> None:
        rows = (
            _batch("k", 5, musical_key="C major")
            + _batch("m", 3, musical_key="")
        )
        written = fs._create_essentia_playlists(
            _cfg(essentia_harmonic_playlist_enabled=True), rows
        )
        assert written == 1
        assert rec.names() == ["Harmonic Key Mix"]
        assert rec.calls[0][1] == [f"k{i}" for i in range(5)]

    def test_mood_pairs_need_two_distinct_moods(self, rec) -> None:
        rows = (
            [_row("a", mood='["dark", "epic"]'), _row("b", mood='["epic", "dark"]')]
            + _batch("p", 3, mood='["dark", "epic"]')
            + _batch("s", 3, mood='["dark"]')
        )
        written = fs._create_essentia_playlists(
            _cfg(essentia_mood_pair_playlists_enabled=True), rows
        )
        assert written == 1
        assert rec.names() == ["Dark & Epic - Mix"]


class TestMoodPlaylistScope:
    def test_genre_scope_prefixes_the_main_genre(self, rec) -> None:
        rows = (
            _batch("r", 5, mood="dark", main_genre="Rock")
            + _batch("p", 5, mood="dark", main_genre="Pop")
        )
        written = fs._create_mood_playlists(
            {
                "mood_playlists_enabled": True,
                "mood_playlists_name_template": "{mood} - Mix",
                "mood_playlists_min_tracks": 5,
                "mood_playlists_max_tracks": 50,
                "mood_playlists_scope": "genre",
            },
            rows,
        )
        assert written == 2
        assert rec.names() == ["Pop - Dark - Mix", "Rock - Dark - Mix"]

    def test_system_scope_stays_a_single_playlist(self, rec) -> None:
        rows = (
            _batch("r", 3, mood="dark", main_genre="Rock")
            + _batch("p", 3, mood="dark", main_genre="Pop")
        )
        written = fs._create_mood_playlists(
            {
                "mood_playlists_enabled": True,
                "mood_playlists_name_template": "{mood} - Mix",
                "mood_playlists_min_tracks": 5,
                "mood_playlists_max_tracks": 50,
                "mood_playlists_scope": "system",
            },
            rows,
        )
        assert written == 1
        assert rec.names() == ["Dark - Mix"]

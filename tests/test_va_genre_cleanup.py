"""The VA genre cleanup must clear album-derived values, never exact-song ones."""

from __future__ import annotations

from services.enrichment.va_genre_cleanup_service import (
    cleanup_va_album_genres,
    plan_va_track_cleanup,
    recording_genres_for,
)


def test_album_level_mb_and_discogs_are_cleared_when_the_recording_has_none():
    change = plan_va_track_cleanup(
        musicbrainz_genres='["Rock", "Pop Rock"]',
        discogs_genres='["Rock"]',
        recording_genres=[],
        recording_lookup_ok=True,
    )
    assert change == {"musicbrainz_genres": None, "discogs_genres": None}


def test_the_recording_genres_replace_the_album_genres():
    change = plan_va_track_cleanup(
        musicbrainz_genres='["Rock", "Pop Rock"]',
        discogs_genres='["Rock"]',
        recording_genres=["Punk"],
        recording_lookup_ok=True,
    )
    assert change == {"musicbrainz_genres": '["Punk"]', "discogs_genres": None}


def test_a_failed_lookup_leaves_the_row_alone():
    assert plan_va_track_cleanup(
        musicbrainz_genres='["Rock"]',
        discogs_genres='["Rock"]',
        recording_genres=[],
        recording_lookup_ok=False,
    ) is None


def test_no_change_when_the_recording_and_sources_already_match():
    assert plan_va_track_cleanup(
        musicbrainz_genres='["Punk"]',
        discogs_genres=None,
        recording_genres=["Punk"],
        recording_lookup_ok=True,
    ) is None


def test_match_is_case_insensitive():
    assert plan_va_track_cleanup(
        musicbrainz_genres='["punk"]',
        discogs_genres=None,
        recording_genres=["Punk"],
        recording_lookup_ok=True,
    ) is None


def test_legacy_dict_entries_are_understood():
    assert plan_va_track_cleanup(
        musicbrainz_genres='[{"name": "Rock"}]',
        discogs_genres=None,
        recording_genres=["Rock"],
        recording_lookup_ok=True,
    ) is None


def test_an_affiliation_tag_is_not_a_genre():
    change = plan_va_track_cleanup(
        musicbrainz_genres='["Rock"]',
        discogs_genres=None,
        recording_genres=["Cover"],
        recording_lookup_ok=True,
    )
    assert change == {"musicbrainz_genres": None, "discogs_genres": None}


def test_a_track_without_a_recording_mbid_has_no_exact_song_genres():
    ok, names = recording_genres_for("")

    assert ok is True
    assert names == []


def test_the_cleanup_is_dry_run_by_default(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "services.enrichment.va_genre_cleanup_service.iter_va_tracks",
        lambda **_kwargs: [
            {
                "id": 1,
                "title": "Song",
                "artist": "Artist",
                "album": "Compilation",
                "album_artist": "Various Artists",
                "recording_mbid": "",
                "musicbrainz_genres": '["Rock"]',
                "discogs_genres": '["Rock"]',
            }
        ],
    )
    monkeypatch.setattr(
        "services.enrichment.va_genre_cleanup_service.recording_genres_for",
        lambda _mbid: (True, []),
    )
    monkeypatch.setattr(
        "services.enrichment.va_genre_cleanup_service.db_session",
        lambda: calls.append({}),
    )

    summary = cleanup_va_album_genres()

    assert summary["apply"] is False
    assert summary["changed"] == 1
    assert calls == [], "the dry run opened a write session"

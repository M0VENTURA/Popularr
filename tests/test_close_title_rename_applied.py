"""A close title difference is applied by the scan without a length check.

Reported: the scan left the title change for review on two albums where the
names were plainly the same song — "Fate of Norns" -> "The Fate of Norns" and
"Risen From the Sea (2000)" -> "Risen From the Sea" — while the rest of the
album matched MusicBrainz.

The title gate normally requires a position + length confirmed identity
(``_title_match_confirmed``) before it rewrites a title. A difference that is
only a leading article or a trailing year annotation IS the same title written
two ways, so it is its own confirmation.
"""

from __future__ import annotations

import pytest

import services.popularity.stages.track_stage as track_stage
from helpers.normalization_service import titles_are_close_for_rename


class TestTitlesAreCloseForRename:
    @pytest.mark.parametrize(
        "current, proposed",
        [
            ("Fate of Norns", "The Fate of Norns"),
            ("The Fate of Norns", "Fate of Norns"),
            ("Risen From the Sea (2000)", "Risen From the Sea"),
            ("Risen From the Sea", "Risen From the Sea (2000)"),
            ("Risen From the Sea [2000]", "Risen From the Sea"),
            ("A Fate of Norns", "Fate of Norns"),
        ],
    )
    def test_article_or_year_only_difference_is_close(self, current, proposed):
        assert titles_are_close_for_rename(current, proposed) is True

    @pytest.mark.parametrize(
        "current, proposed",
        [
            ("My First and Last", "My First and Last (Chinese version)"),
            ("Song", "Song (Reprise)"),
            ("Fate of Norns", "Fate of Odin"),
            ("Song", ""),
            ("", "Song"),
        ],
    )
    def test_real_wording_difference_is_not_close(self, current, proposed):
        assert titles_are_close_for_rename(current, proposed) is False


def _batch_key(artist: str, title: str, disc=1, track=1):
    from services.popularity.popularity_sources import album_recording_batch_key

    return album_recording_batch_key(artist, title, disc, track)


def _resolve(monkeypatch, *, local_title, batch_entry):
    monkeypatch.setattr(track_stage, "_has_real_genres", lambda track: True)
    monkeypatch.setattr(
        track_stage,
        "get_shared_mb_service",
        lambda: pytest.fail("batch hit must not search"),
    )
    monkeypatch.setattr(track_stage, "_metadata_update_allowed", lambda: True)
    return track_stage._resolve_track_mb_metadata(
        track_id="t1",
        track={
            "title": local_title,
            "artist": "Amon Amarth",
            "recording_mbid": "00000000-0000-0000-0000-000000000099",
            "musicbrainz_workid": "00000000-0000-0000-0000-0000000000aa",
            "musicbrainz_genres": '["Melodic Death Metal"]',
            "disc_number": 1,
            "track_number": 3,
        },
        track_title=local_title,
        track_artist="Amon Amarth",
        frozen_track=False,
        force_meta=False,
        options={
            "mb_batch_metadata": {
                _batch_key("Amon Amarth", local_title, 1, 3): batch_entry
            }
        },
    )


class TestCloseTitleIsAppliedWithoutLengthConfirmation:
    def test_leading_article_is_applied(self, monkeypatch):
        result = _resolve(
            monkeypatch,
            local_title="Fate of Norns",
            batch_entry={
                "recording_mbid": "00000001-0000-0000-0000-000000000001",
                "artist_mbid": "00000001-0000-0000-0000-0000000000ff",
                "title": "The Fate of Norns",
                "_title_match_confirmed": False,
            },
        )
        assert result["payload"].get("title") == "The Fate of Norns"
        assert result.get("title_recommendation") is None

    def test_trailing_year_annotation_is_applied(self, monkeypatch):
        result = _resolve(
            monkeypatch,
            local_title="Risen From the Sea (2000)",
            batch_entry={
                "recording_mbid": "00000002-0000-0000-0000-000000000002",
                "artist_mbid": "00000002-0000-0000-0000-0000000000ff",
                "title": "Risen From the Sea",
                "_title_match_confirmed": False,
            },
        )
        assert result["payload"].get("title") == "Risen From the Sea"
        assert result.get("title_recommendation") is None

    def test_unrelated_title_is_still_deferred(self, monkeypatch):
        result = _resolve(
            monkeypatch,
            local_title="My First and Last",
            batch_entry={
                "recording_mbid": "00000003-0000-0000-0000-000000000003",
                "artist_mbid": "00000003-0000-0000-0000-0000000000ff",
                "title": "My First and Last (Chinese version)",
                "_title_match_confirmed": False,
            },
        )
        assert "title" not in (result["payload"] or {})
        assert result.get("title_recommendation") is not None

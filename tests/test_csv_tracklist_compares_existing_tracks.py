"""A CSV tracklist import must also compare the tracks you ALREADY have.

⭐⭐ THE DEFECT.

Importing a tracklist only ever computed what was MISSING. A library row whose
title or artist disagreed with the CSV counted as "present" and was silently
kept, so a mislabelled track stayed mislabelled and the import still reported
success:

    "it currently adds in missing tracks, but doesn't compare the artist and
     track names of the existing tracks in the release"

THE COMPARISON IS ADVISORY, NOT A WRITE.

A CSV is a user-supplied file with no provenance. Renaming library rows from it
would be unrecoverable if the wrong file were uploaded, so the import REPORTS the
disagreements and the page offers them for review. That is deliberately
different from the missing-track path, which does persist (a missing track is a
fact the rest of the app acts on).
"""

from __future__ import annotations

import pytest

from services.metadata.album_missing_service import (
    _compare_existing_to_csv,
    compare_csv_track_to_library,
)

ALBUM_ARTIST = "Stray Kids"


def _lib(track_id, title, number, artist=None, disc="1"):
    return {
        "id": track_id,
        "title": title,
        "track_number": number,
        "disc_number": disc,
        "artist": artist if artist is not None else ALBUM_ARTIST,
        "album": "Walkin On Water",
    }


def _csv(title, number, artist=None, disc="1"):
    row = {"title": title, "track_number": number, "disc_number": disc}
    if artist is not None:
        row["artist"] = artist
    return row


class TestATitleThatDisagreesIsReported:
    def test_a_renamed_track_is_flagged(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("t1", "Walkin On Water (Sleigh)", "1")],
            [_csv("Walkin On Water (Sleigh Ver.)", "1")],
            ALBUM_ARTIST,
        )
        assert len(out) == 1
        assert out[0]["title_differs"] is True
        assert out[0]["current_title"] == "Walkin On Water (Sleigh)"
        assert out[0]["csv_title"] == "Walkin On Water (Sleigh Ver.)"

    def test_a_matching_title_is_not_flagged(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("t1", "Walkin On Water", "1")],
            [_csv("Walkin On Water", "1")],
            ALBUM_ARTIST,
        )
        assert out == []

    def test_punctuation_alone_is_not_a_difference(self) -> None:
        """CONTROL: the match key folds case and punctuation."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Love's Tragedy", "1")],
            [_csv("Love’s Tragedy", "1")],
            ALBUM_ARTIST,
        )
        assert out == []


class TestAnArtistThatDisagreesIsReported:
    def test_a_featured_credit_difference_is_flagged(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("t1", "Song", "1", artist="Stray Kids feat. Someone")],
            [_csv("Song", "1", artist="Stray Kids feat. Someone Else")],
            ALBUM_ARTIST,
        )
        assert len(out) == 1
        assert out[0]["artist_differs"] is True

    def test_a_blank_csv_artist_is_not_a_mismatch(self) -> None:
        """Many tracklists carry no artist column at all."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Song", "1", artist="Someone")],
            [_csv("Song", "1")],
            ALBUM_ARTIST,
        )
        assert out == []

    def test_the_album_artist_repeated_on_every_row_is_not_a_mismatch(self) -> None:
        """CONTROL: a CSV that repeats the album artist says nothing about a guest."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Song", "1", artist="A Guest")],
            [_csv("Song", "1", artist=ALBUM_ARTIST)],
            ALBUM_ARTIST,
        )
        assert out == []


class TestThePairing:
    def test_position_pairs_a_renamed_track(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("t1", "Totally Different", "3")],
            [_csv("The Real Title", "3")],
            ALBUM_ARTIST,
        )
        assert len(out) == 1, (
            "a renamed track keeps its number — position is what pairs it"
        )
        assert out[0]["matched_by"] == "position"

    def test_title_pairs_when_the_number_moved(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("t1", "The Real Title", "7")],
            [_csv("The Real Title", "3", artist="Somebody")],
            ALBUM_ARTIST,
        )
        assert len(out) == 1
        assert out[0]["matched_by"] == "title"

    def test_an_unpaired_library_row_is_ignored(self) -> None:
        """It is an EXTRA track, which is a different report."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Not On The Csv At All", "1")],
            [_csv("Something Else Entirely", "5")],
            ALBUM_ARTIST,
        )
        assert out == []

    def test_an_unpaired_csv_row_is_ignored(self) -> None:
        """It is a MISSING track, already reported by the missing path."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Only Track", "1")],
            [_csv("Only Track", "1"), _csv("Absent Track", "2")],
            ALBUM_ARTIST,
        )
        assert out == []


class TestTheReportShape:
    def test_every_row_carries_both_values(self) -> None:
        """A name alone cannot tell a typo from a different edition."""
        out = _compare_existing_to_csv(
            [_lib("t1", "Wrong Title", "1", artist="Wrong Artist")],
            [_csv("Right Title", "1", artist="Right Artist")],
            ALBUM_ARTIST,
        )
        row = out[0]
        for key in (
            "track_id", "track_number", "current_title", "csv_title",
            "current_artist", "csv_artist", "title_differs", "artist_differs",
        ):
            assert key in row, f"{key} missing from the mismatch report"

    def test_the_track_id_lets_the_page_point_at_the_row(self) -> None:
        out = _compare_existing_to_csv(
            [_lib("track-abc", "Wrong", "1")],
            [_csv("Right", "1")],
            ALBUM_ARTIST,
        )
        assert out[0]["track_id"] == "track-abc"


class TestTheMismatchIsShownInline:
    def test_csv_diffs_are_inserted_under_the_track_row(self) -> None:
        import pathlib

        source = (
            pathlib.Path(__file__).resolve().parent.parent
            / "test_site/static/js/pages/album.js"
        ).read_text(encoding="utf-8")
        block = source[source.index("function renderCsvMismatches"):]
        block = block[:block.index("async function uploadAlbumCsvTracklist")]
        assert "csv-diff-row" in block
        assert "renderCsvMismatches" in source
        assert "insertAdjacentElement('afterend', diffRow)" in block, (
            "the CSV diff must go inline under its track, not only in the "
            "upload area"
        )

    def test_each_diff_has_an_apply_action(self) -> None:
        import pathlib

        source = (
            pathlib.Path(__file__).resolve().parent.parent
            / "test_site/static/js/pages/album.js"
        ).read_text(encoding="utf-8")
        assert "csv-apply-one" in source
        assert "csv-dismiss-one" in source
        assert "Apply all CSV corrections" in source
        assert "/api/album/csv/apply" in source
        assert "applyCsvCorrections([correction], { reload: false })" in source, (
            "approving one CSV row must not reload and discard the remaining diffs"
        )
        assert "_resolveOneCsvCorrection" in source
        assert "dismissCsvCorrection" in source


class TestTheImportLoadsTheArtistItCompares:
    def test_the_library_query_selects_artist(self) -> None:
        """Without this column every row compared with a blank artist.

        The comparison requires a LOCAL artist to report a difference; the
        import query used to select title/number/album only, so
        ``artist_differs`` could never become true and the UI said nothing.
        """
        import inspect

        from services.metadata import album_missing_service as mod

        source = inspect.getsource(mod.import_csv_tracklist)
        select = source[source.index("SELECT id, title"):source.index("FROM tracks")]
        assert "artist" in select, select


class TestPlaylistImportFlagsAWrongMatch:
    """The playlist CSV importer must not call every fuzzy match "Found"."""

    def test_a_matching_row_is_not_flagged(self) -> None:
        out = compare_csv_track_to_library(
            {"title": "Song", "artist": "Band"},
            {"title": "Song", "artist": "Band"},
            "Band",
        )
        assert out["mismatch"] is False

    def test_a_different_title_is_flagged(self) -> None:
        out = compare_csv_track_to_library(
            {"title": "Song (Radio Edit)", "artist": "Band"},
            {"title": "Song", "artist": "Band"},
            "Band",
        )
        assert out["title_differs"] is True
        assert out["mismatch"] is True
        assert out["csv_title"] == "Song (Radio Edit)"
        assert out["library_title"] == "Song"

    def test_a_different_artist_is_flagged(self) -> None:
        out = compare_csv_track_to_library(
            {"title": "Song", "artist": "Another Band"},
            {"title": "Song", "artist": "Band"},
            "Band",
        )
        assert out["artist_differs"] is True
        assert out["mismatch"] is True

    def test_punctuation_and_case_are_not_a_mismatch(self) -> None:
        out = compare_csv_track_to_library(
            {"title": "Love's Tragedy", "artist": "BAND"},
            {"title": "Love’s Tragedy", "artist": "Band"},
            "Band",
        )
        assert out["mismatch"] is False

    def test_a_blank_csv_artist_is_not_a_mismatch(self) -> None:
        out = compare_csv_track_to_library(
            {"title": "Song", "artist": ""},
            {"title": "Song", "artist": "Band"},
            "Band",
        )
        assert out["mismatch"] is False


class TestTheImportNeverWritesFromTheCsv:
    def test_the_comparison_is_pure(self) -> None:
        """CONTROL: no DB import, no write — it only builds a report."""
        import inspect

        from services.metadata import album_missing_service as mod

        source = inspect.getsource(mod._compare_existing_to_csv)
        assert "db_session" not in source, (
            "the comparison must be pure: a CSV has no provenance, so writing "
            "library rows from it is unrecoverable if the file was wrong"
        )
        assert "UPDATE" not in source.upper()

"""Lookup MBID must SHOW library tracks that are not on the matched release.

Reported: "When doing a lookup mbid match on the album page, it's matching the
metadata, but not showing tracks that don't belong to the release."

``propose_album_metadata`` already returns the ``extra`` list (rows the
comparison could not pair with any release track) — but the Lookup-MBID review
(``services/metadata-review.js``) never rendered it (only the Compare button
did, through ``album.js``'s ``markExtraTracks``). The review now renders the
extras with the same "Extra" badge/note rows, announces them in the banner,
and marks mismatched pairings ("name differs from release").
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any


class _Row:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[_Row]:
        return [_Row(r) for r in self._rows]


class _Session:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def execute(self, statement: Any, params: Any = None) -> _Result:
        return _Result(self._rows if "FROM tracks" in str(statement) else [])

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _local(**overrides: Any) -> dict[str, Any]:
    row = {
        "id": "t1",
        "title": "Song",
        "track_number": "1",
        "disc_number": "1",
        "mbid": "rec-1",
        "recording_mbid": "rec-1",
        "artist": "Band",
        "album": "Album",
        "album_artist": "Band",
        "musicbrainz_artistid": "",
        "musicbrainz_albumartistid": "",
        "musicbrainz_releasetrackid": "",
        "musicbrainz_workid": "",
        "isrc": "",
        "genres": "",
        "musicbrainz_genres": None,
        "mb_ignored_fields": None,
        "is_cover": 0,
        "writer": "",
    }
    row.update(overrides)
    return row


def _entry(**overrides: Any) -> dict[str, Any]:
    entry = {
        "mb_track_number": 1,
        "mb_disc_number": 1,
        "mb_title": "Song",
        "mb_recording_mbid": "rec-1",
        "mb_duration": 200000,
        "matched": True,
        "library_track_id": "t1",
        "library_title": "Song",
        "library_track_number": "1",
        "release_track_mbid": "reltrack-1",
    }
    entry.update(overrides)
    return entry


def _propose(monkeypatch, local_rows, comparison, extra_tracks, metadata=None):
    proposal = importlib.import_module("services.metadata.metadata_proposal_service")
    mbs = importlib.import_module("services.enrichment.musicbrainz_service")
    monkeypatch.setattr(proposal, "db_session", lambda: _Session(local_rows))
    monkeypatch.setattr(
        mbs, "compare_musicbrainz_release",
        lambda *a, **k: {
            "success": True,
            "mb_release_mbid": "release-1",
            "mb_release_group_mbid": "group-1",
            "comparison": comparison,
            "extra_tracks": extra_tracks,
        },
        raising=False,
    )
    monkeypatch.setattr(
        mbs, "fetch_musicbrainz_release_metadata",
        lambda rid: metadata or {
            "release_mbid": "release-1",
            "release_title": "Album",
            "tracks": [{
                "mb_recording_mbid": "rec-1",
                "mb_title": "Song",
                "mb_track_number": 1,
                "mb_disc_number": 1,
            }],
        },
        raising=False,
    )
    return proposal.propose_album_metadata("Band", "Album", "release-1")


class TestTheProposalCarriesTheExtras:
    def test_extra_tracks_and_count_are_returned(self, monkeypatch):
        extra = [
            {"library_track_id": "x1", "library_title": "Bonus Track",
             "library_track_number": "14", "library_disc_number": "1"},
            {"library_track_id": "x2", "library_title": "Duplicate Copy",
             "library_track_number": "2", "library_disc_number": "1"},
        ]
        result = _propose(monkeypatch, [_local()], [_entry()], extra)

        assert result["success"] is True
        assert [e["library_track_id"] for e in result["extra"]] == ["x1", "x2"]
        assert result["counts"]["extra"] == 2

    def test_extras_are_returned_even_when_nothing_needs_updating(self, monkeypatch):
        """The reported case: metadata matches, foreign tracks must still show."""
        result = _propose(
            monkeypatch,
            [_local(musicbrainz_releasetrackid="reltrack-1")],
            [_entry()],
            [{"library_track_id": "x1", "library_title": "Not On Release",
              "library_track_number": "9", "library_disc_number": "1"}],
            metadata={
                "tracks": [{
                    "mb_recording_mbid": "rec-1",
                    "mb_title": "Song",
                    "mb_track_number": 1,
                    "mb_disc_number": 1,
                }],
            },
        )
        assert result["has_updates"] is False
        assert result["counts"]["extra"] == 1
        assert result["extra"][0]["library_title"] == "Not On Release"


class TestTheLookupReviewRendersTheExtras:
    def _sources(self):
        root = Path(__file__).resolve().parent.parent
        review = (root / "test_site" / "static" / "js" / "services" / "metadata-review.js").read_text(
            encoding="utf-8"
        )
        album = (root / "test_site" / "static" / "js" / "pages" / "album.js").read_text(
            encoding="utf-8"
        )
        return review, album

    def test_the_review_marks_extras_via_the_compare_renderer(self):
        review, album = self._sources()
        assert "renderExtraTracks" in review
        assert "markExtraTracks" in review, (
            "the lookup review must reuse album.js's Extra rows"
        )
        assert "markExtraTracks" in album
        assert "extra" in review and "not in this release" in review
        # both the normal path and the no-updates path call it
        assert review.count("renderExtraTracks(") >= 3

    def test_the_review_flags_mismatched_pairings_on_staged_rows(self):
        review, _album = self._sources()
        assert "entry.mismatch" in review
        assert "name differs from release" in review
        assert "mismatched" in review

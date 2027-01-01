"""A pairing whose local name does not confirm the release track is FLAGGED.

Reported: "When looking up metadata for a release and matching it, items that
don't match the release information should be flagged."

``_match_mb_tracks_to_library`` can pair a release track with a local row by
POSITION or by weak fuzzy similarity. Such a pairing used to look identical to
a name-confirmed match (``matched: True``), so the review proposed renaming the
local track to the release title and the blind writers (Align tracklist / Link
MBIDs) applied it as if it were the same song.

Now every matched entry carries:
  * ``match_method``  — "title" | "position" | "fuzzy"
  * ``title_confirmed`` — the review's own title rule confirms the pairing
  * ``mismatch`` — matched, but the names do NOT confirm (flagged for review)

and the blind writers skip mismatched entries.
"""

from __future__ import annotations

from services.enrichment import musicbrainz_service as mbs
from services.enrichment.musicbrainz_service import (
    _match_mb_tracks_to_library,
    align_album_tracklist,
    link_album_mbids,
)
from services.metadata.metadata_proposal_service import _track_proposals


def _mb(title, number, duration_ms=None, disc=1, rec="rec-1"):
    return {
        "mb_title": title,
        "mb_track_number": number,
        "mb_disc_number": disc,
        "mb_duration": duration_ms,
        "mb_recording_mbid": rec,
        "artist": "Band",
    }


def _library(title, number, duration=None, tid="t1", disc=1):
    return {
        "id": tid,
        "title": title,
        "track_number": number,
        "disc_number": disc,
        "mbid": "",
        "duration": duration,
        "mb_ignored_fields": None,
        "file_path": f"/music/{tid}.mp3",
        "artist": "Band",
        "album_artist": "Band",
    }


def _compare_one(mb_track, library_row):
    comparison, _extra = _match_mb_tracks_to_library([mb_track], [library_row])
    return comparison[0]


class TestMatchFlags:
    def test_an_exact_title_match_is_confirmed(self):
        entry = _compare_one(_mb("Song", 1, 180000), _library("Song", 1, 180))
        assert entry["matched"] is True
        assert entry["match_method"] == "title"
        assert entry["title_confirmed"] is True
        assert entry["mismatch"] is False

    def test_a_soft_version_marker_is_confirmed(self):
        entry = _compare_one(
            _mb("Song", 3, 180000), _library("Song (Radio Edit)", 3, 180)
        )
        assert entry["matched"] is True
        assert entry["mismatch"] is False

    def test_a_fuzzy_pair_with_a_different_name_is_flagged(self):
        # A typo pair: the lookup keys differ, the names are 'similar' enough
        # to pair, and the review's title rule does NOT confirm them.
        entry = _compare_one(
            _mb("Losing My Religion", 6, 250000), _library("Losing My Religon", 4, 250)
        )
        assert entry["matched"] is True
        assert entry["match_method"] == "fuzzy"
        assert entry["title_confirmed"] is False
        assert entry["mismatch"] is True, "a weak name pairing must be flagged"

    def test_a_position_pair_with_a_different_unknown_length_song_is_flagged(self):
        # No duration on either side -> the position fallback may pair rows
        # whose names have nothing to do with each other.
        entry = _compare_one(_mb("Totally Different", 5, None), _library("Other Song", 5, None))
        assert entry["matched"] is True
        assert entry["match_method"] == "position"
        assert entry["mismatch"] is True

    def test_an_unmatched_track_is_not_a_mismatch(self):
        comparison, extra = _match_mb_tracks_to_library(
            [_mb("Missing Song", 1, 180000)], [_library("Other", 7, 200)]
        )
        # "Other" vs "Missing Song" is too different to pair (no shared words).
        assert comparison[0]["matched"] is False
        assert comparison[0]["mismatch"] is False
        assert comparison[0]["match_method"] == ""
        assert len(extra) == 1


class TestTheReviewCarriesTheFlag:
    def test_a_track_proposal_marks_a_mismatched_pairing(self):
        local = {
            "id": "t1",
            "title": "Losing My Religon",
            "track_number": "4",
            "disc_number": "1",
            "mbid": "",
            "writer": "",
            "musicbrainz_genres": "",
            "artist": "Band",
            "album_artist": "Band",
            "duration": 250,
            "mb_ignored_fields": None,
        }
        comparison, _extra = _match_mb_tracks_to_library(
            [_mb("Losing My Religion", 6, 250000)], [dict(local)]
        )
        metadata = {
            "tracks": [{
                "mb_title": "Losing My Religion",
                "mb_recording_mbid": "rec-1",
                "mb_disc_number": 1,
                "mb_track_number": 6,
                "musicbrainz_genres": "",
                "writer": "",
                "artist": "Band",
            }],
        }
        proposals = _track_proposals([local], comparison, metadata)
        assert proposals, "the rename is still offered for review"
        assert proposals[0]["mismatch"] is True
        assert proposals[0]["match_method"] in ("fuzzy", "position")


class TestBlindWritersSkipMismatches:
    def _result(self):
        return {
            "success": True,
            "comparison": [
                {
                    "matched": True,
                    "needs_update": True,
                    "mismatch": True,
                    "match_method": "fuzzy",
                    "library_track_id": "t-mismatch",
                    "library_title": "Old Title",
                    "library_track_number": "4",
                    "library_mbid": "",
                    "mb_title": "New Title",
                    "mb_track_number": 7,
                    "mb_disc_number": 1,
                    "mb_recording_mbid": "rec-x",
                    "diff_fields": ["title"],
                },
                {
                    "matched": True,
                    "needs_update": True,
                    "mismatch": False,
                    "match_method": "title",
                    "library_track_id": "t-clean",
                    "library_title": "Song",
                    "library_track_number": "1",
                    "library_mbid": "",
                    "mb_title": "Song",
                    "mb_track_number": 2,
                    "mb_disc_number": 1,
                    "mb_recording_mbid": "rec-y",
                    "diff_fields": ["track_number"],
                },
            ],
            "extra_tracks": [],
            "total_tracks": 2,
            "release_mbid": "rel-1",
        }

    def test_align_skips_a_mismatched_pairing(self, monkeypatch):
        written: list[tuple[str, dict]] = []
        monkeypatch.setattr(mbs, "compare_musicbrainz_release", lambda *a, **k: self._result())
        monkeypatch.setattr(
            mbs, "_update_track_fields", lambda tid, fields: written.append((tid, fields))
        )

        result = align_album_tracklist("Artist", "Album", "rel-1")

        assert result["aligned"] == 1
        assert result["skipped_mismatched"] == 1
        assert written == [("t-clean", {"track_number": "2", "disc_number": "1"})]

    def test_link_mbids_skips_a_mismatched_pairing(self, monkeypatch):
        written: list[tuple[str, dict]] = []
        monkeypatch.setattr(mbs, "compare_musicbrainz_release", lambda *a, **k: self._result())
        monkeypatch.setattr(
            mbs, "_update_track_fields", lambda tid, fields: written.append((tid, fields))
        )

        result = link_album_mbids("Artist", "Album", "rel-1")

        assert result["linked"] == 1
        assert result["skipped_mismatched"] == 1
        assert written == [("t-clean", {"mbid": "rec-y"})]

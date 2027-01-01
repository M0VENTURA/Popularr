"""A "(Live)" suffix beside a LIVE release's plain title is the same track.

Reported: after an MBID lookup on Bodyjar — "Is It Alive" (a live album) the
page marked tracks "Sequel (Live)", "Not the Same (Live)", "Outside In (Live)",
"Hazy Shade of Winter (… Cover) (Live)" as **Extra** ("not found in the
MusicBrainz tracklist") and showed phantom **Missing** rows for the release's
plain "Sequel" etc.

The release is a LIVE release, so its track titles carry no "(Live)" word and
its track lengths differ from the rip by tens of seconds. The version-marker
guard treated the local "(Live)" as a different-recording marker and let the
contradicting length veto the pairing. On a live release that marker says
nothing — every track is live.
"""

from __future__ import annotations

from services.enrichment import musicbrainz_service as mbs


class TestPairingGuardOnALiveRelease:
    def test_live_suffix_no_longer_vetoed_by_length(self):
        assert mbs._track_number_pairing_allowed(
            "Sequel (Live)", "Sequel", 189, 148_000
        ) is False, "a non-live release still lets the length decide"

        assert mbs._track_number_pairing_allowed(
            "Sequel (Live)", "Sequel", 189, 148_000, release_is_live=True
        ) is True

    def test_other_version_markers_still_vetoed_on_a_live_release(self):
        assert mbs._track_number_pairing_allowed(
            "Sequel (slow version)", "Sequel", 189, 148_000, release_is_live=True
        ) is False

    def test_cover_annotation_with_live_is_fine_on_a_live_release(self):
        assert mbs._track_number_pairing_allowed(
            "Hazy Shade of Winter (Simon & Garfunkel Cover) (Live)",
            "Hazy Shade of Winter",
            179,
            132_000,
            release_is_live=True,
        ) is True


class TestTheComparisonPairsLiveTracks:
    MB_TRACKS = [
        {"mb_title": "Sequel", "mb_track_number": 1, "mb_disc_number": 1,
         "mb_duration": 148_000, "mb_recording_mbid": "rec-1", "artist": "Bodyjar"},
        {"mb_title": "Another Minute", "mb_track_number": 2, "mb_disc_number": 1,
         "mb_duration": 199_000, "mb_recording_mbid": "rec-2", "artist": "Bodyjar"},
    ]
    LIBRARY = [
        {"id": "t1", "title": "Sequel (Live)", "track_number": "1", "disc_number": "1",
         "duration": 189, "artist": "Bodyjar", "album_artist": "Bodyjar"},
        {"id": "t2", "title": "Another Minute (Live)", "track_number": "2",
         "disc_number": "1", "duration": 199, "artist": "Bodyjar", "album_artist": "Bodyjar"},
    ]

    def test_non_live_release_still_refuses_the_length_mismatch(self):
        comparison, extra = mbs._match_mb_tracks_to_library(
            self.MB_TRACKS, self.LIBRARY
        )
        assert comparison[0]["matched"] is False
        assert len(extra) == 1

    def test_live_release_pairs_both_tracks(self):
        comparison, extra = mbs._match_mb_tracks_to_library(
            self.MB_TRACKS, self.LIBRARY, release_is_live=True
        )
        assert all(entry["matched"] for entry in comparison)
        assert extra == []
        assert comparison[0]["library_track_id"] == "t1"

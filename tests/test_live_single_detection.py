"""Live-original singles are allowed through recording-scoped confirmation."""

from __future__ import annotations

from services.enrichment.single_detection_service import (
    detect_single_for_track,
    should_skip_single_detection,
)


class _FakeMB:
    def __init__(self, *, by_id=None, by_isrc=None):
        self.by_id = by_id or {}
        self.by_isrc = by_isrc or {}

    def get_recording(self, mbid):
        return self.by_id.get(mbid)

    def lookup_by_isrc(self, isrc, inc="releases"):
        return self.by_isrc.get(isrc, [])


def _single_recording(rec_id="rec-live", *, title="No Leaf Clover"):
    return {
        "id": rec_id,
        "title": title,
        "releases": [
            {
                "date": "1999-10-11",
                "release-group": {"primary-type": "Single"},
            }
        ],
    }


class TestLiveSingleDetection:
    def test_generic_live_tracks_are_still_skipped(self):
        assert should_skip_single_detection("Some Song", "album+live") is True
        assert should_skip_single_detection("Some Song (Live)", None) is True

    def test_live_original_single_is_detected_by_recording_mbid(self):
        mb = _FakeMB(by_id={"rec-live": _single_recording()})
        result = detect_single_for_track(
            title="No Leaf Clover (Live)",
            artist="Metallica",
            album="S&M",
            album_type="album+live",
            recording_mbid="rec-live",
            mb_client=mb,
            persist_result=False,
        )
        assert result["is_single"] is True
        assert result["confidence"] == "high"
        assert result["single_status"] == "high"
        assert result["single_confidence_class"]
        assert "live_recording_single" in result["reasons"]
        assert result["recording_mbid"] == "rec-live"

    def test_live_original_single_is_detected_by_isrc(self):
        mb = _FakeMB(by_isrc={"USSM19909999": [_single_recording("rec-isrc")]})
        result = detect_single_for_track(
            title="No Leaf Clover - Live",
            artist="Metallica",
            album="S&M",
            album_type="album+live",
            isrc="USSM19909999",
            mb_client=mb,
            persist_result=False,
        )
        assert result["is_single"] is True
        assert result["confidence"] == "high"

    def test_live_version_of_a_studio_single_is_not_confirmed_by_title(self):
        live_not_single = {
            "id": "rec-live-sandman",
            "title": "Enter Sandman",
            "releases": [
                {"date": "2020-09-11", "release-group": {"primary-type": "Album"}}
            ],
        }
        mb = _FakeMB(by_id={"rec-live-sandman": live_not_single})
        result = detect_single_for_track(
            title="Enter Sandman (Live)",
            artist="Metallica",
            album="S&M2",
            album_type="album+live",
            recording_mbid="rec-live-sandman",
            mb_client=mb,
            persist_result=False,
        )
        assert result["is_single"] is False
        assert "alternate_or_live_version" in result["reasons"]

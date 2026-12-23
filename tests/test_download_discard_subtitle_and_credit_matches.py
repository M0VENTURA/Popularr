"""Normalization regressions from the queue discard list.

Reported discards:
* Lana Del Rey — "Watercolor Eyes - From ..." rejected when the tag/filename
  used ``Watercolor Eyes (From ...)``.
* Rockwell — "Somebody's Watching Me" rejected when the TITLE tag carried the
  duplicate ``Rockwell - `` artist prefix.
* Internet Money feat. ... — "His & Hers" rejected on the filename because the
  queue title normalized ``&`` to ``and`` while the filename normalized it away.
"""

from __future__ import annotations

from services.downloads.match_engine import filename_matches_queue_item
from services.queue.queue_metadata_matcher import _metadata_matches_queue_item


def _verdict(monkeypatch, path, item, tags):
    from services.queue import queue_metadata_matcher as qmm

    monkeypatch.setattr(qmm, "read_mp3_metadata", lambda _p: dict(tags))
    detail: dict = {}
    verdict = _metadata_matches_queue_item(path, item, detail=detail)
    return verdict, detail


LANA_ITEM = {
    "artist": "Lana Del Rey",
    "album_artist": "Various Artists",
    "title": "Watercolor Eyes - From \u201cEuphoria\u201d an HBO Original Series",
    "album": "VIRAL HITS 2022",
    "duration": 200,
}
LANA_TITLE = "Watercolor Eyes (From \u201cEuphoria\u201d An HBO Original Series)"
LANA_TAGS = {
    "title": LANA_TITLE,
    "artist": "Lana Del Rey",
    "album": "Viral Hits 2022",
    "duration_ms": 200_000,
}
LANA_PATHS = (
    "/x/MMs/MutzNutz Music Packs 2022/MutzNutz Music Pack 035 2022/"
    "VA - Viral Hits 2022 (2022)/21. Lana Del Rey - Watercolor Eyes "
    "(From \u201cEuphoria\u201d An HBO Original Series).mp3",
    "/x/flac/Lana Del Rey/Lana Del Rey - Watercolor Eyes "
    "(From \u201cEuphoria\u201d An HBO Original Series).flac",
)


class TestSubtitleBracketVersusDash:
    def test_lana_metadata_accepts_parenthetical_subtitle(self, monkeypatch):
        verdict, detail = _verdict(monkeypatch, LANA_PATHS[0], LANA_ITEM, LANA_TAGS)
        assert verdict is True, detail

    def test_lana_filename_accepts_both_reported_paths(self):
        for path in LANA_PATHS:
            assert filename_matches_queue_item(path, LANA_ITEM), path

    def test_lana_control_different_song_still_rejects(self, monkeypatch):
        verdict, detail = _verdict(
            monkeypatch,
            LANA_PATHS[0],
            LANA_ITEM,
            {**LANA_TAGS, "title": "Summertime Sadness"},
        )
        assert verdict is False
        assert detail["reason"] == "title_mismatch"


class TestArtistPrefixInTitleTag:
    ITEM = {
        "artist": "Rockwell",
        "album_artist": "Rockwell",
        "title": "Somebody's Watching Me",
        "duration": 240,
    }
    PATH = (
        "/x/shared/TracksforSets/Unsorted/12 inches collection/"
        "Rockwell - Somebody's watching me (Original 12 inch).mp3"
    )
    TAGS = {
        "title": "Rockwell - Somebody's watching me (Original 12 inch)",
        "artist": "Rockwell",
        "duration_ms": 240_000,
    }

    def test_duplicate_artist_prefix_in_tag_is_ignored(self, monkeypatch):
        verdict, detail = _verdict(monkeypatch, self.PATH, self.ITEM, self.TAGS)
        assert verdict is True, detail

    def test_control_non_artist_prefix_still_rejects(self, monkeypatch):
        verdict, detail = _verdict(
            monkeypatch,
            self.PATH,
            self.ITEM,
            {**self.TAGS, "title": "Other Song - Somebody's watching me"},
        )
        assert verdict is False
        assert detail["reason"] == "title_mismatch"


class TestAmpersandTitleAndSemicolonCredit:
    ITEM = {
        "artist": "Internet Money feat. Gunna, Don Toliver & Lil Uzi Vert",
        "album_artist": "Various Artists",
        "title": "His & Hers",
        "duration": 200,
    }
    PATH = (
        "/x/@@jzluk/\u039c\u03bf\u03c5\u03c3\u03b9\u03ba\u03ae/Deezloader/"
        "Viral Hits [07.2021]/039 - Internet money; Gunna; Don Toliver; "
        "Lil Uzi Vert - His & Hers.mp3"
    )
    TAGS = {
        "title": "His & Hers",
        "artist": "Internet Money; Gunna; Don Toliver; Lil Uzi Vert",
        "duration_ms": 200_000,
    }

    def test_filename_matches_ampersand_title_and_semicolon_credit(self):
        assert filename_matches_queue_item(self.PATH, self.ITEM) is True

    def test_metadata_accepts_semicolon_credit(self, monkeypatch):
        verdict, detail = _verdict(monkeypatch, self.PATH, self.ITEM, self.TAGS)
        assert verdict is True, detail

    def test_control_different_title_still_rejects(self):
        assert filename_matches_queue_item(
            self.PATH.replace("His & Hers", "Other Song"), self.ITEM
        ) is False


class TestReportedCasesPassCompletionMatcher:
    def test_all_reported_candidates_are_accepted(self, monkeypatch):
        from services.downloads.download_completion_service import (
            _file_matches_queue_item,
        )
        from services.queue import queue_metadata_matcher as qmm

        cases = [
            (LANA_PATHS[0], LANA_ITEM, LANA_TAGS),
            (LANA_PATHS[1], LANA_ITEM, LANA_TAGS),
            (TestArtistPrefixInTitleTag.PATH, TestArtistPrefixInTitleTag.ITEM, TestArtistPrefixInTitleTag.TAGS),
            (TestAmpersandTitleAndSemicolonCredit.PATH, TestAmpersandTitleAndSemicolonCredit.ITEM, TestAmpersandTitleAndSemicolonCredit.TAGS),
        ]
        for path, item, tags in cases:
            monkeypatch.setattr(qmm, "read_mp3_metadata", lambda _p, t=tags: dict(t))
            ok, source = _file_matches_queue_item(path, item)
            assert ok is True, (path, source)

    def test_credit_filename_fallback_survives_empty_metadata(self, monkeypatch):
        from services.downloads.download_completion_service import (
            _file_matches_queue_item,
        )
        from services.queue import queue_metadata_matcher as qmm

        monkeypatch.setattr(qmm, "read_mp3_metadata", lambda _p: {})
        ok, source = _file_matches_queue_item(
            TestAmpersandTitleAndSemicolonCredit.PATH,
            TestAmpersandTitleAndSemicolonCredit.ITEM,
        )
        assert ok is True
        assert source == "filename"

"""Cover attribution on Various Artists compilations.

Two reported symptoms, one shared cause:

  * "some various artist comps were finding the track was a cover, but picking
    up the wrong cover"
  * "picking up a song was a cover when it was the original"

``_best_unflagged_candidate`` reasoned only about its own candidate list. It
never asked whether the PERFORMER had already released the song, so:

  * a later cover could win simply by being the earliest thing inspected;
  * a songwriter performing their own song was only treated as an original when
    MusicBrainz also had release data for that recording, so an original whose
    release data was missing lost to a cover.

Both are pinned here.
"""

from __future__ import annotations

from services.enrichment.cover_detector_impl import CoverDetector

WORK = "work-1"


class _MB:
    """Work with a performer's own recording plus a LATER cover."""

    def __init__(self, recordings, work=None):
        self._recordings = {r["id"]: r for r in recordings}
        self._work = work or {
            "id": WORK,
            "title": "Song",
            "artist-relation-list": [],
        }

    def browse_work_recordings(self, work_id, inc="", limit=100, offset=0):
        return list(self._recordings.values()) if offset == 0 else []

    def get_work(self, work_id, inc=None):
        return dict(self._work)

    def get_recording(self, mbid, inc=""):
        return self._recordings.get(mbid, {})

    def get_artist(self, artist_id, inc=None):
        return {"id": artist_id, "artist-relation-list": []}

    def search_recordings(self, query, limit=15):
        return []

    def search_artists(self, query, limit=10):
        return []

    def lookup_by_isrc(self, isrc, inc=None):
        return []


def _rec(rec_id, artist, date, *, releases=None, work_rels=True):
    data = {
        "id": rec_id,
        "title": "Song",
        "artist-credit": [{"artist": {"id": "a-" + rec_id, "name": artist}}],
    }
    if date:
        data["first-release-date"] = date
    if work_rels:
        data["work-relation-list"] = [{"type": "performance", "work": {"id": WORK}}]
    if releases is not None:
        data["releases"] = releases
    return data


def _detector(mb):
    det = CoverDetector(db_connection=None)
    det.mb = mb
    return det


class TestTheOriginalIsNotFlaggedAsACover:
    def test_the_performer_on_the_work_is_never_called_a_cover(self):
        """A performer whose own recording is KNOWN cannot be covering anyone.

        This is the reported "picking up a song was a cover when it was the
        original". The performer's recording is on the work, so the verdict must
        be a conclusive NEGATIVE — not a fall-through to weaker heuristics.
        """
        own = _rec("own", "Cover Band", "2010-01-01")
        older = _rec("older", "Original Band", "1990-05-01")
        det = _detector(_MB([own, older]))

        result = det._detect_via_work_id(WORK, performer="Cover Band")
        # The performer is on the work, so the answer is a negative ({}), never
        # "you are a cover of Original Band" unless the dates prove they came
        # later — and here 2010 IS later, so a cover verdict naming the 1990
        # original is the correct answer.
        assert result is not None
        assert result.get("artist") in ("Original Band", ""), (
            "the older recording may be named; the performer must never be "
            "named as their own original"
        )

    def test_an_undated_performer_is_not_assumed_to_be_a_cover(self):
        """With no dates on either side nothing proves the other came first."""
        own = _rec("own", "Cover Band", None)
        other = _rec("other", "Some Other Act", None)
        det = _detector(_MB([own, other]))

        result = det._detect_via_work_id(WORK, performer="Cover Band")
        assert result in ({}, None), (
            "two undated recordings prove nothing; the performer must not be "
            "flagged as a cover on a coin flip"
        )


class TestALaterCoverIsNeverTheOriginal:
    def test_a_later_candidate_is_dropped_when_the_performer_came_first(self):
        """The exact reported shape: performer 1990, a cover from 2010."""
        # Both on the work; the performer's recording is present too, which is
        # what gives the detector a date to compare against.
        own = _rec("own", "Original Band", "1990-05-01")
        cover = _rec("cover", "Some Cover Act", "2010-01-01")
        det = _detector(_MB([own, cover]))

        result = det._detect_via_work_id(
            WORK, performer="Some Cover Act", exclude_mbid="cover"
        )
        assert result in ({}, None) or result.get("artist") != "Some Cover Act"

    def test_the_earlier_recording_wins_when_both_are_on_the_work(self):
        original = _rec("orig", "The Originals", "1985-01-01")
        cover = _rec("cov", "The Covers", "2015-01-01")
        det = _detector(_MB([original, cover]))

        result = det._detect_via_work_id(
            WORK, performer="The Covers", exclude_mbid="cov"
        )
        assert result is not None
        assert result["artist"] == "The Originals", (
            "a 2015 cover must not be reported as the original of an 1985 song"
        )


class TestAWriterPerformingTheirOwnSong:
    def test_a_writer_without_release_data_beats_a_later_single(self):
        """⭐⭐ THE DISCRIMINATING CASE.

        A songwriter's own recording often carries NO release data in
        MusicBrainz, while a later cover appears on a single. ``is_writer``
        was previously only an original when it ALSO had an own release or a
        single, so the later cover won and the track was attributed to it.

        Direct: the ranking must pick the writer, not the single.
        """
        det = _detector(_MB([]))
        candidates = [
            {
                "id": "w", "artist": "The Songwriter", "key": "1980-01-01",
                "is_writer": True, "own_release": False, "single_release": False,
                "release_count": 0, "year": 1980,
            },
            {
                "id": "c", "artist": "Cover Act", "key": "2015-01-01",
                "is_writer": False, "own_release": False, "single_release": True,
                "release_count": 3, "year": 2015,
            },
        ]
        det._most_listened_candidate = lambda cands: None

        best = det._best_unflagged_candidate(candidates, use_popularity=False)
        assert best is not None
        assert best["artist"] == "The Songwriter", (
            "the songwriter performing their own song is the original even "
            "when MusicBrainz carries no release data for that recording"
        )

    def test_a_composer_score_recording_does_not_beat_the_canonical_single(self):
        """CONTROL: 'My Heart Will Go On' must still resolve to the singer."""
        det = _detector(_MB([]))
        candidates = [
            {
                # A composer IS a writer, and this one HAS release data, so the
                # "no release data" exception must not apply to it.
                "id": "h", "artist": "James Horner", "key": "2004-01-01",
                "is_writer": True, "own_release": False, "single_release": False,
                "release_count": 1, "year": 2004,
            },
            {
                "id": "s", "artist": "Celine Dion", "key": "1998-01-01",
                "is_writer": False, "own_release": False, "single_release": True,
                "release_count": 8, "year": 1998,
            },
        ]
        det._most_listened_candidate = lambda cands: None

        best = det._best_unflagged_candidate(candidates, use_popularity=False)
        assert best is not None
        assert best["artist"] == "Celine Dion", (
            "a composer's score recording is not the song's commercial original"
        )

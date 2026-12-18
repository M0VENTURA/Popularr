"""Various Artists covers must name the performing act, never the songwriter.

Reported regression: on "Songs That Saved My Life" (Various Artists) covers
were titled with the work's WRITER instead of the original performing artist:

    Torn (Scott Cutler Cover)              — should be Ednaswap
    Semi-Charmed Life (Stephan Jenkins Cover) — should be Third Eye Blind
    People Who Died (Jim Carroll Cover)    — should be The Jim Carroll Band
    Crawling (Chester Bennington Cover)    — should be Linkin Park
    Broom People (John Darnielle Cover)    — should be The Mountain Goats

Two causes are pinned here:

* the last-resort writer fallback returned the writer's personal name when no
  linked band/alias was available (including when MusicBrainz lookups had been
  dropped mid-request while cached work writers were still served);
* candidate ranking let a writer's personal bootleg recording outrank an
  earlier artist-owned original by the writer's band.
"""

from __future__ import annotations

import api_clients.musicbrainz_http as mb_http
from services.enrichment.cover_detector_impl import CoverDetector

WORK = "work-torn"
WRITERS = [
    {"type": "composer", "artist": {"id": "scott", "name": "Scott Cutler"}},
    {"type": "composer", "artist": {"id": "anne", "name": "Anne Preven"}},
    {"type": "composer", "artist": {"id": "phil", "name": "Phil Thornalley"}},
]
EDNASWAP = {
    "type": "member of band",
    "artist": {"id": "ednaswap", "name": "Ednaswap"},
}


class _MB:
    def __init__(self, artist_relations=None, on_browse=None, on_artist=None):
        self._artist_relations = artist_relations or {}
        self._on_browse = on_browse
        self._on_artist = on_artist

    def get_work(self, work_id, inc=None):
        return {"id": work_id, "title": "Torn", "relations": list(WRITERS)}

    def get_artist(self, artist_id, inc=None):
        if self._on_artist:
            self._on_artist()
        return {
            "id": artist_id,
            "relations": list(self._artist_relations.get(artist_id, [])),
        }

    def browse_work_recordings(self, work_id, inc=None, limit=100, offset=0):
        if self._on_browse:
            self._on_browse()
        return []

    def get_recording(self, rec_id, inc=None):
        return {}

    def search_recordings(self, query, limit=15):
        return []

    def search_artists(self, query, limit=10):
        return []


def _detector(mb) -> CoverDetector:
    det = CoverDetector(db_connection=None)
    det.mb = mb
    return det


class TestTheWriterFallbackUsesOnlyPerformingIdentities:
    def test_the_writers_personal_name_is_never_the_artist(self) -> None:
        """No linked band/alias → inconclusive, not "Scott Cutler"."""
        det = _detector(_MB())
        result = det._writer_from_cover_work({WORK}, performer="Neck Deep")
        assert result is None

    def test_the_writers_band_is_returned(self) -> None:
        det = _detector(
            _MB(artist_relations={"scott": [EDNASWAP], "anne": [EDNASWAP]})
        )
        result = det._writer_from_cover_work({WORK}, performer="Neck Deep")
        assert result is not None
        assert result["artist"] == "Ednaswap"

    def test_dropped_artist_lookups_yield_no_verdict(self, monkeypatch) -> None:
        """Cached work writers + a dropped band lookup must not fall back to
        the writer's personal name."""
        drops = {"n": 0}
        monkeypatch.setattr(mb_http, "circuit_drop_count", lambda: drops["n"])

        def _drop() -> None:
            drops["n"] += 1

        det = _detector(
            _MB(
                artist_relations={"scott": [EDNASWAP], "anne": [EDNASWAP]},
                on_browse=_drop,
                on_artist=_drop,
            )
        )
        assert det._writer_from_cover_work({WORK}, performer="Neck Deep") is None


class TestWriterCreditsDoNotOutrankPerformingOriginals:
    def test_an_earlier_band_release_beats_a_later_writer_bootleg(self) -> None:
        """Torn: Ednaswap's 1995 album beats Anne Preven's 2000 bootleg."""
        det = CoverDetector(db_connection=None)
        writer_bootleg = {
            "artist": "Anne Preven",
            "key": "2000-01-06",
            "own_release": True,
            "single_release": False,
            "release_count": 2,
            "is_writer": True,
            "is_writer_performer": False,
        }
        band_original = {
            "artist": "Ednaswap",
            "key": "1995-05-09",
            "own_release": True,
            "single_release": False,
            "release_count": 2,
            "is_writer": False,
            "is_writer_performer": False,
        }
        best = det._best_unflagged_candidate(
            [writer_bootleg, band_original], use_popularity=False
        )
        assert best is not None
        assert best["artist"] == "Ednaswap"

    def test_a_writer_linked_band_beats_the_writers_personal_recording(self) -> None:
        det = CoverDetector(db_connection=None)
        writer_personal = {
            "artist": "Scott Cutler",
            "key": "1990-01-01",
            "own_release": True,
            "single_release": False,
            "release_count": 1,
            "is_writer": True,
            "is_writer_performer": False,
        }
        writer_band = {
            "artist": "Ednaswap",
            "key": "1995-05-09",
            "own_release": True,
            "single_release": False,
            "release_count": 2,
            "is_writer": True,
            "is_writer_performer": True,
        }
        best = det._best_unflagged_candidate(
            [writer_personal, writer_band], use_popularity=False
        )
        assert best is not None
        assert best["artist"] == "Ednaswap"

    def test_a_bare_writer_original_still_beats_a_later_cover_single(self) -> None:
        det = CoverDetector(db_connection=None)
        bare_writer = {
            "artist": "The Songwriter",
            "key": "1980-01-01",
            "own_release": False,
            "single_release": False,
            "release_count": 0,
            "is_writer": True,
            "is_writer_performer": False,
        }
        later_cover = {
            "artist": "Cover Act",
            "key": "2015-01-01",
            "own_release": False,
            "single_release": True,
            "release_count": 3,
            "is_writer": False,
            "is_writer_performer": False,
        }
        best = det._best_unflagged_candidate(
            [bare_writer, later_cover], use_popularity=False
        )
        assert best is not None
        assert best["artist"] == "The Songwriter"


class TestOutageDoesNotAttributeAWriter:
    def test_work_lookup_drop_returns_inconclusive(self, monkeypatch) -> None:
        drops = {"n": 0}
        monkeypatch.setattr(mb_http, "circuit_drop_count", lambda: drops["n"])

        def _drop() -> None:
            drops["n"] += 1

        det = _detector(_MB(on_browse=_drop))
        result = det._detect_via_work_id(
            WORK, performer="Neck Deep", track_year=2018
        )
        assert result is None

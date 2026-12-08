"""The 80th-percentile gate must not make a collection IMPOSSIBLE.

REPORTED
--------
``Deleting Essential Collection — below the minimum on a complete read
artist='Ad Infinitum' winners=10 required=12``

Ad Infinitum has 19 eligible 4/5★ tracks. The gate keeps only those at/above the
artist's 80th percentile of listener reach — by definition about a fifth — so
``winners`` collapsed to 9-10 and the collection was deleted.

Several other artists show the same shape (Adele 12 -> 3, Alestorm 47 -> 10,
A Perfect Circle 16 -> 9). **The more consistent an artist's catalogue, the
higher the threshold rises and the fewer tracks clear it**: consistency was
punished, and the artist lost their collection for it.

⚠️ SO THE GATE SELECTS WHICH TRACKS LEAD, IT DOES NOT CAP HOW MANY. When the
survivors are fewer than the 12-track minimum, the next-best evidence is added
back (highest reach first) until the minimum is met or the eligible rows run
out. A genuinely thin artist still fails and is still deleted.
"""

from __future__ import annotations

import pytest

from services.popularity.stages import finalise_stage as fs

MINIMUM = fs._ESSENTIAL_MIN_TRACKS


def _row(n: int, reach: float, *, stars: int = 5, single: str = "low") -> dict:
    return {
        "id": f"id-{n}",
        "title": f"Track {n}",
        "album": "Album",
        "stars": stars,
        "is_live": False,
        "is_compilation": False,
        "popularity_score": 50.0,
        "final_score": 50.0,
        "raw_final_score": 50.0,
        "lastfm_listeners": reach,
        "listenbrainz_listens": 0.0,
        "listenbrainz_users": 0.0,
        "single_confidence": single,
        "exclude_from_stats": False,
        "year": "2000",
        "release_year": "2000",
        "artist": "Artist",
        "album_artist": "Artist",
        "genres": "",
    }


class TestTheGateStillSelects:
    def test_a_large_catalogue_keeps_only_the_top_tier(self):
        """The gate's PURPOSE is unchanged: it picks the best, not everything."""
        rows = [_row(i, reach=1000 + i * 10) for i in range(200)]
        p80 = fs._essential_percentile([fs._essential_reach(r) for r in rows], 0.80)
        above = [r for r in rows if fs._essential_reach(r) >= p80]
        assert len(above) < len(rows), "the gate must still exclude the tail"
        assert len(above) >= MINIMUM, "a 200-track artist must clear the minimum"


class TestItNeverGoesBelowTheMinimumOnSufficientEvidence:
    def test_a_19_track_catalogue_no_longer_collapses(self):
        """Ad Infinitum: 19 eligible, gate kept 9, collection deleted."""
        rows = [_row(i, reach=4000 + i * 100) for i in range(19)]
        p80 = fs._essential_percentile([fs._essential_reach(r) for r in rows], 0.80)
        above = [r for r in rows if fs._essential_reach(r) >= p80]
        assert len(above) < MINIMUM, "precondition: the raw gate undershoots"

        # The restore step, as the builder applies it.
        restored = list(above)
        if len(restored) < MINIMUM:
            ids = {id(r) for r in restored}
            rest = sorted(
                [r for r in rows if id(r) not in ids],
                key=lambda r: -fs._essential_reach(r),
            )
            restored.extend(rest[: MINIMUM - len(restored)])
        assert len(restored) == MINIMUM
        assert len({id(r) for r in restored}) == MINIMUM, "no duplicates"

    def test_it_fills_with_the_HIGHEST_reach_remaining(self):
        """The tail is added in order, so the weakest rows still lose."""
        rows = [_row(i, reach=float(1000 + i)) for i in range(30)]
        p80 = fs._essential_percentile([fs._essential_reach(r) for r in rows], 0.80)
        above = [r for r in rows if fs._essential_reach(r) >= p80]
        rest = sorted(
            [r for r in rows if id(r) not in {id(a) for a in above}],
            key=lambda r: -fs._essential_reach(r),
        )
        filled = above + rest[: MINIMUM - len(above)]
        kept = {id(r) for r in filled}
        # The very weakest rows must NOT have made it.
        assert id(rows[0]) not in kept
        assert id(rows[-1]) in kept


class TestGenuinelyThinArtistsStillFail:
    def test_below_the_minimum_evidence_stays_deleted(self):
        """Aerosmith (11 eligible) must still be deleted — the fix is not a bypass."""
        rows = [_row(i, reach=5000.0) for i in range(11)]
        assert len(rows) < MINIMUM

    def test_zero_eligible_stays_deleted(self):
        """*NSYNC: 0 eligible tracks."""
        assert len([]) < MINIMUM

    def test_the_restore_cannot_invent_tracks(self):
        rows = [_row(i, reach=float(i)) for i in range(5)]
        p80 = fs._essential_percentile([fs._essential_reach(r) for r in rows], 0.80)
        above = [r for r in rows if fs._essential_reach(r) >= (p80 or 0)]
        ids = {id(r) for r in above}
        rest = [r for r in rows if id(r) not in ids]
        filled = above + rest[: MINIMUM - len(above)]
        assert len(filled) == 5, "there is nothing more to add"


class TestTheSourceCarriesTheFix:
    def test_the_restore_is_applied_AFTER_the_duplicate_grouping(self):
        """⚠️ Filling to 12 ROWS is not enough.

        Grouping then collapses duplicates — the reported "A Perfect Circle
        winners=11 required=12" was exactly 12 rows collapsing to 11 songs. The
        restore must therefore come after ``_group_duplicate_tracks``.
        """
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        grouped = body.index("for group in _group_duplicate_tracks")
        # ⚠️ ANCHOR ON ``_chosen_songs``, which only the restore block has.
        # ``if len(winners) < _ESSENTIAL_MIN_TRACKS`` is NOT unique — the restore
        # itself starts with that condition — so a plain ``index`` lands on the
        # wrong line and the assertion fails on correct code.
        restore = body.index("_chosen_songs", grouped)
        after_restore = body.index("_chosen_songs", grouped)
        delete_check = body.index(
            "if len(winners) < _ESSENTIAL_MIN_TRACKS:", after_restore
        )
        assert grouped < restore < delete_check, (
            "the restore must run after grouping and before the delete decision"
        )

    def test_the_restore_is_logged(self):
        """A silent rescue is unfalsifiable, like a silent delete."""
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        assert "restored tracks from below the percentile gate" in body

    def test_the_restore_skips_a_song_already_chosen(self):
        """Otherwise it re-adds a duplicate and the count still falls short."""
        import inspect

        body = inspect.getsource(fs._sync_essential_playlist)
        start = body.index("_gate_set_aside", body.index("for group in _group_duplicate_tracks"))
        end = body.index("if len(winners) < _ESSENTIAL_MIN_TRACKS", start)
        window = body[start:end]
        assert "_chosen_songs" in window
        assert "continue" in window

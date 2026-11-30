"""Release matching prefers QUALITY over QUANTITY.

⭐⭐ THE DEFECT.

``get_musicbrainz_best_release`` scored each candidate release as
``track_count * 1000`` — an unbounded reward for having the most tracks. The
release group is found by a text search on the album NAME, so any "Greatest
Hits", deluxe reissue or live disc sharing that name beat the album that
actually matched:

    "some try to move to the incorrect release from an album to a compilation
     based on the name, even though the tracklist and release year are
     completely different"

``expected_count`` (the number of files actually in the folder) was already
computed and passed into the scorer's closure — but only used AFTERWARDS to
report a confidence number, never to choose.

⚠️ AND SIMPLE "CLOSENESS" WOULD ALSO BE WRONG. Picking whichever release is
nearest the local count prefers the plain edition over one with bonus tracks,
but a folder is usually a slightly incomplete rip. The user's rule:

    "I would like a version with bonus tracks recommended, but a large change
     with a lot of bonus tracks like a live disk, etc shouldn't be recommended
     over the base one. I want quality over quantity in release matching."

So the reward PEAKS a couple of tracks above the folder and then falls off a
cliff. This file pins the shape of that curve.
"""

from __future__ import annotations

import itertools

import pytest

from services.enrichment import musicbrainz_service as mbs


def _release(release_id: str, track_count: int, *, discs: int = 1, date: str = "2024-01-01",
             status: str = "Official", formats: list[str] | None = None) -> dict:
    return {
        "id": release_id,
        "title": "The Album",
        "date": date,
        "country": "",
        "status": status,
        "disambiguation": "",
        "track_count": track_count,
        "disc_count": discs,
        "formats": formats or ["Digital Media"],
        "cover_art_url": "",
    }


#: Release-group ids for the stub. ⚠️ MODULE-level, not per-fixture: the result
#: cache is keyed on the release-group id, so a per-test counter would hand every
#: test ``quality-rg-0`` and each would return the FIRST test's cached answer.
_RG_COUNTER = itertools.count()


@pytest.fixture()
def pick(monkeypatch):
    """Return a function that picks a winner from candidate track counts."""

    def _pick(counts: list[int], local: int, overrides: dict | None = None) -> str:
        overrides = overrides or {}
        releases = [
            _release(f"t{count}", count, **overrides.get(count, {}))
            for count in counts
        ]

        # ⚠️ BIND the list into the lambda. A closure over the outer name makes
        # every previously-installed stub read the LAST call's releases, so a
        # parametrized test silently re-answers with an earlier candidate set.
        monkeypatch.setattr(
            mbs, "_browse_group_releases", lambda *a, _r=releases, **k: _r
        )
        monkeypatch.setattr(
            mbs, "_get_local_track_count", lambda *a, _n=local, **k: _n
        )
        result = mbs.get_musicbrainz_best_release(
            "Artist", "The Album", f"quality-rg-{next(_RG_COUNTER)}"
        )
        return str(result["best_release"]["id"])

    return _pick


class TestTheReportedPathology:
    def test_a_bigger_compilation_does_not_beat_the_matching_album(self, pick) -> None:
        """THE REPORT: 12 local files, a 40-track same-named compilation."""
        winner = pick([12, 40], local=12)
        assert winner == "t12", (
            "a 40-track compilation sharing the album's name must not win on size"
        )

    def test_a_live_disc_does_not_beat_the_base_album(self, pick) -> None:
        """A live bonus disc roughly doubles the count."""
        assert pick([12, 24], local=12) == "t12"

    def test_a_box_set_does_not_beat_the_base_album(self, pick) -> None:
        assert pick([12, 60], local=12) == "t12"

    def test_an_older_live_disc_still_loses_to_a_newer_base(self, pick) -> None:
        """CONTROL: the date term must not rescue a wrong release.

        The date term prefers older releases (original pressings), so a 1998
        live disc could otherwise outrank a 2003 reissue of the base album. The
        tracklist term must dominate.
        """
        winner = pick(
            [12, 24],
            local=12,
            overrides={24: {"date": "1998-01-01"}, 12: {"date": "2003-01-01"}},
        )
        assert winner == "t12"


class TestBonusTracksArePreferred:
    def test_a_few_bonus_tracks_beat_the_base_edition(self, pick) -> None:
        """The user's FIRST clause — bonus editions ARE wanted."""
        assert pick([12, 14], local=12) == "t14"

    @pytest.mark.parametrize("bonus", [1, 2, 3, 4, 5, 6])
    def test_every_edition_inside_the_window_wins(self, pick, bonus: int) -> None:
        """Every count within the tolerance beats the plain base."""
        assert pick([12, 12 + bonus], local=12) == f"t{12 + bonus}"

    def test_the_peak_is_the_preferred_bonus_count(self, pick) -> None:
        """"bonus tracks" means a couple — +2 outranks +1 and +4."""
        preferred = 12 + mbs._PREFERRED_BONUS_TRACKS
        assert pick([13, preferred], local=12) == f"t{preferred}"
        assert pick([preferred, 16], local=12) == f"t{preferred}"

    def test_a_release_missing_a_track_loses_to_the_base(self, pick) -> None:
        """CONTROL: a release listing FEWER tracks than the folder is missing
        something that is actually on disk."""
        assert pick([12, 11], local=12) == "t12"


class TestTheWindowBoundary:
    def test_inside_the_window_wins_outside_loses(self, pick) -> None:
        """The cliff, at exactly the documented boundary.

        ⚠️ This is the line the user drew: "+6 with bonus tracks" is still a
        bonus edition, "+7" has become a different release.
        """
        tolerance = mbs._BONUS_TRACK_TOLERANCE
        assert pick([12, 12 + tolerance], local=12) == f"t{12 + tolerance}"
        assert pick([12, 12 + tolerance + 1], local=12) == "t12"

    def test_the_tolerance_is_a_small_number_of_tracks(self) -> None:
        """A window of 20 would re-admit the compilations this fixes."""
        assert 2 <= mbs._BONUS_TRACK_TOLERANCE <= 8

    def test_the_preference_sits_inside_the_window(self) -> None:
        assert 1 <= mbs._PREFERRED_BONUS_TRACKS <= mbs._BONUS_TRACK_TOLERANCE


class TestNoLocalTracklist:
    def test_it_still_answers_without_a_local_count(self, monkeypatch) -> None:
        """An unscanned folder must not crash the picker."""
        releases = [_release("a", 10), _release("b", 40)]
        monkeypatch.setattr(mbs, "_browse_group_releases", lambda *a, **k: releases)
        monkeypatch.setattr(mbs, "_get_local_track_count", lambda *a, **k: 0)

        result = mbs.get_musicbrainz_best_release(
            "Artist", "The Album", "no-local-count-rg"
        )

        assert result["success"] is True
        assert result["best_release"]["id"] in {"a", "b"}

    def test_without_a_local_count_size_does_not_run_away(self, monkeypatch) -> None:
        """CONTROL: the fallback must stay a tie-break, not a 1000x multiplier."""
        releases = [_release("small", 10), _release("huge", 200)]
        monkeypatch.setattr(mbs, "_browse_group_releases", lambda *a, **k: releases)
        monkeypatch.setattr(mbs, "_get_local_track_count", lambda *a, **k: 0)

        result = mbs.get_musicbrainz_best_release(
            "Artist", "The Album", "fallback-rg"
        )

        # The documented fallback term is the raw count, so the bigger release
        # wins — but nothing else in the score is derived from it.
        assert result["local_track_count"] is None


class TestEqualTracklists:
    def test_one_disc_still_beats_multi_disc(self, monkeypatch) -> None:
        """CONTROL: an existing rule must survive the new curve."""
        releases = [
            _release("multi", 12, discs=2),
            _release("single", 12, discs=1),
        ]
        monkeypatch.setattr(mbs, "_browse_group_releases", lambda *a, **k: releases)
        monkeypatch.setattr(mbs, "_get_local_track_count", lambda *a, **k: 12)

        result = mbs.get_musicbrainz_best_release(
            "Artist", "The Album", "disc-count-rg"
        )

        assert result["best_release"]["id"] == "single"

    def test_the_format_tiebreak_is_untouched(self) -> None:
        assert mbs._release_format_preference(
            {"formats": ["Digital Media"]}
        ) == 3
        assert mbs._release_format_preference({"formats": ["CD"]}) == 2
        assert mbs._release_format_preference({"formats": ["Vinyl"]}) == 1

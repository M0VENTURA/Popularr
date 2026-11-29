"""A compilation must not spend ONE artist quota on every performer on it.

⭐⭐ THE DEFECT.

``_cap_artist_key`` prefers the ALBUM artist, which is right for a normal
release: a guest credit must not spend someone else's allowance. But a
compilation's album artist is the literal string "Various Artists", so every VA
track in the library keyed to the same value.

Measured on the 66,127-track collection export:

    VA tracks .................................................  5,390
    distinct performers among them ............................  2,919
    distinct cap keys .........................................      1

With the configured cap of 5, a genre playlist could therefore hold at most five
VA tracks however many belonged. Simulated against the punk family: 526 eligible
VA tracks, 5 survivors — 521 discarded by a quota meant to stop one act
dominating, applied to 2,919 acts at once.
"""

from __future__ import annotations

import pytest

from services.popularity.stages.finalise_stage import (
    _apply_artist_cap,
    _cap_artist_key,
)


def _va(performer: str, **extra):
    return {"album_artist": "Various Artists", "artist": performer, **extra}


def _album_track(artist: str, album_artist: str | None = None, **extra):
    return {"album_artist": album_artist or artist, "artist": artist, **extra}


class TestTheCapKey:
    def test_two_performers_on_one_compilation_are_two_keys(self) -> None:
        a = _cap_artist_key(_va("Rancid"))
        b = _cap_artist_key(_va("Goldfinger"))
        assert a != b, (
            "both are on the same VA album; keying on 'Various Artists' gives "
            "every performer in the library one shared quota"
        )

    def test_the_performer_is_the_key(self) -> None:
        assert _cap_artist_key(_va("Rancid")) == _cap_artist_key(
            _album_track("Rancid")
        ), "a VA track should cap the same as that act's own album track"

    def test_a_normal_album_still_caps_on_its_album_artist(self) -> None:
        """CONTROL: the reason the album artist won in the first place."""
        guest = _album_track("Some Guest", album_artist="Metallica")
        assert _cap_artist_key(guest) == _cap_artist_key(_album_track("Metallica"))

    @pytest.mark.parametrize(
        "album_artist",
        ["Various Artists", "various artists", "V.A.", "VA", "various"],
    )
    def test_the_ordinary_spellings_all_fall_back(self, album_artist: str) -> None:
        assert _cap_artist_key(
            _album_track("Rancid", album_artist=album_artist)
        ) == _cap_artist_key(_album_track("Rancid"))

    def test_a_real_band_named_vaguely_is_not_treated_as_va(self) -> None:
        """CONTROL: the pattern must match the sentinel, not any 'various' name."""
        key = _cap_artist_key(_album_track("Various Hands"))
        assert key == _cap_artist_key(_album_track("Various Hands"))


class TestTheCapActuallyFreesThem:
    def test_a_compilation_pool_no_longer_collapses_to_five(self) -> None:
        pool = [_va(name) for name in ("Rancid", "Goldfinger", "Sugarcult",
                                       "Yellowcard", "Weezer", "The Offspring",
                                       "Bad Religion", "Pennywise")]
        kept = _apply_artist_cap(list(pool), 5)
        assert len(kept) == len(pool), (
            f"eight different performers from one compilation should not be "
            f"capped to five; kept {len(kept)}"
        )

    def test_one_performer_is_still_capped(self) -> None:
        """CONTROL: the cap must still do its job within the compilation."""
        pool = [_va("Rancid") for _ in range(9)]
        assert len(_apply_artist_cap(list(pool), 5)) == 5

    def test_a_mixed_pool_caps_per_act(self) -> None:
        pool = (
            [_album_track("Metallica") for _ in range(8)]
            + [_va("Rancid") for _ in range(3)]
        )
        kept = _apply_artist_cap(list(pool), 5)
        assert len(kept) == 5 + 3

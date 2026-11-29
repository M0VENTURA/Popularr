"""One act must have ONE cap key however its name is joined.

⭐⭐ THE DEFECT.

``strip_guest_credit`` removes ``feat.``/``ft.``/``featuring`` but leaves every
other conjunction alone, so the same band keyed differently depending on how a
tag happened to spell it:

    "Nick Cave & the Bad Seeds"           -> nick cave & the bad seeds
    "Nick Cave and the Bad Seeds"         -> nick cave and the bad seeds
    "Nick Cave featuring the Bad Seeds"   -> nick cave          <- strips!

That is THREE keys for one act, so "1980s - Top Tracks" held seven Nick Cave
tracks against a cap of five. Measured on the 66,127-track export: 17 acts are
stored under more than one conjunction spelling — Animals As Leaders, Beast In
Black, Motionless In White, Light The Torch among them.

⚠️ THE BOUNDARY THIS MUST NOT CROSS.

Folding ``&`` to ``and`` is a SPELLING normalisation, not a split. "Simon &
Garfunkel" and "Simon and Garfunkel" are one duo and must share one key, but
"Simon" alone must remain a DIFFERENT key — otherwise one half of a duo spends
the other's allowance, which is the exact failure ``strip_guest_credit`` exists
to prevent.
"""

from __future__ import annotations

import pytest

from services.popularity.stages.finalise_stage import _cap_artist_key


def _key(name: str) -> str:
    return _cap_artist_key({"album_artist": name, "artist": name})


class TestTheSameActHasOneKey:
    @pytest.mark.parametrize(
        "first,second",
        [
            ("Nick Cave & the Bad Seeds", "Nick Cave and the Bad Seeds"),
            ("Animals As Leaders", "Animals as Leaders"),
            ("Beast In Black", "Beast in Black"),
            ("Motionless In White", "Motionless in White"),
            ("Light The Torch", "Light the Torch"),
            ("Simon & Garfunkel", "Simon and Garfunkel"),
            ("Hall & Oates", "Hall and Oates"),
        ],
    )
    def test_a_conjunction_spelling_does_not_split_the_key(
        self, first: str, second: str
    ) -> None:
        assert _key(first) == _key(second), (
            f"{first!r} and {second!r} are the same act; two keys means it gets "
            "the per-artist cap twice"
        )

    def test_the_plus_and_times_forms_also_fold(self) -> None:
        assert _key("Neil Finn + Paul Kelly") == _key("Neil Finn and Paul Kelly")
        assert _key("Bad Omens \u00d7 Poppy") == _key("Bad Omens and Poppy")

    def test_a_featured_spelling_still_collapses_to_the_host(self) -> None:
        """CONTROL: the existing ``feat.`` behaviour must be unaffected."""
        assert _key("Nick Cave featuring the Bad Seeds") == _key("Nick Cave")


class TestTheFoldNeverSplitsAnAct:
    """The distinction that makes this safe."""

    @pytest.mark.parametrize(
        "duo,member",
        [
            ("Simon & Garfunkel", "Simon"),
            ("Simon & Garfunkel", "Garfunkel"),
            ("Hall & Oates", "Oates"),
            ("Echo & the Bunnymen", "Echo"),
            ("Nick Cave & the Bad Seeds", "Nick Cave"),
        ],
    )
    def test_a_duo_stays_distinct_from_each_member(
        self, duo: str, member: str
    ) -> None:
        assert _key(duo) != _key(member), (
            f"{duo!r} and {member!r} must not share a key: folding the "
            "conjunction normalises the spelling, it must never drop half the name"
        )

    def test_a_band_named_with_and_keeps_its_full_name(self) -> None:
        assert _key("Florence and the Machine") == "florence and the machine"


class TestTheCapStillHoldsAcrossSpellings:
    def test_seven_tracks_in_two_spellings_are_capped_at_five(self) -> None:
        from services.popularity.stages.finalise_stage import _apply_artist_cap

        rows = [
            {"title": f"a{i}", "album_artist": "Nick Cave & the Bad Seeds",
             "artist": "Nick Cave & the Bad Seeds"}
            for i in range(5)
        ] + [
            {"title": f"b{i}", "album_artist": "Nick Cave and the Bad Seeds",
             "artist": "Nick Cave and the Bad Seeds"}
            for i in range(2)
        ]
        assert len(_apply_artist_cap(rows, 5)) == 5, (
            "the second spelling must spend the same allowance, not a fresh one"
        )


class TestTheEarlierFixesAreIntact:
    def test_various_artists_still_falls_back_to_the_performer(self) -> None:
        assert _cap_artist_key(
            {"album_artist": "Various Artists", "artist": "Rancid"}
        ) == _key("Rancid")

    def test_the_album_artist_still_wins_for_a_guest(self) -> None:
        assert _cap_artist_key(
            {"album_artist": "Metallica", "artist": "Some Guest"}
        ) == _key("Metallica")

"""A registered artist alias decides the per-artist cap key.

⭐⭐ THE GAP.

``_cap_artist_key`` guesses how a credit is WRITTEN: it strips a guest/reinterp
suffix, then folds a conjunction. Neither guess can tell a genuine band name from
a guest list:

    Nick Cave & the Bad Seeds          -> nick cave and the bad seeds
    Nick Cave featuring the Bad Seeds  -> nick cave        <- WRONG, same act
    Nick Cave                          -> nick cave        <- genuinely solo

So "Nick Cave featuring the Bad Seeds" collided with Nick Cave's solo catalogue
and both shared one allowance.

NO REGEX CAN FIX THAT. "featuring" really does introduce a guest in the general
case — ``Bloodywood feat. BABYMETAL`` must collapse onto Bloodywood — so widening
the strip would break the common case to serve the rare one.

``artist_aliases`` is where the user states the answer, so it is consulted FIRST,
on the RAW name. Two properties matter and are both tested here:

  * the alias is looked up on the spelling the user SEES, not on whatever the
    strip left behind;
  * nothing changes when no alias is registered — the feature is opt-in and a
    library that never uses it must behave exactly as before.
"""

from __future__ import annotations

import pytest

from services.metadata import artist_alias_service
from services.popularity.stages import finalise_stage


def _key(name: str) -> str:
    return finalise_stage._cap_artist_key({"album_artist": name})


@pytest.fixture()
def aliases(monkeypatch):
    """Install a fake alias map; yields a setter."""
    mapping: dict[str, str] = {}
    monkeypatch.setattr(
        artist_alias_service, "_get_map", lambda: dict(mapping)
    )

    def _register(alias: str, canonical: str) -> None:
        mapping[artist_alias_service._key(alias)] = canonical

    return _register


class TestWithNoAliasesRegistered:
    """CONTROL: the opt-in feature must not change an untouched library."""

    def test_the_conjunction_still_folds(self, aliases) -> None:
        assert _key("Nick Cave & the Bad Seeds") == _key(
            "Nick Cave and the Bad Seeds"
        )

    def test_a_guest_credit_still_strips(self, aliases) -> None:
        assert _key("Bloodywood feat. BABYMETAL") == "bloodywood"

    def test_a_duo_keeps_its_own_key(self, aliases) -> None:
        """Simon & Garfunkel is an act, not Simon plus a guest."""
        assert _key("Simon & Garfunkel") != _key("Simon")

    def test_the_unfixed_case_is_still_unfixed(self, aliases) -> None:
        """Pin the limitation: without an alias this still collides.

        Asserting it keeps the reason for the alias lookup visible — if a future
        change made this pass on its own, the comment above would be wrong.
        """
        assert _key("Nick Cave featuring the Bad Seeds") == _key("Nick Cave")


class TestWithAnAliasRegistered:
    def test_it_merges_the_two_spellings_of_the_band(self, aliases) -> None:
        aliases("Nick Cave featuring the Bad Seeds", "Nick Cave & the Bad Seeds")
        assert _key("Nick Cave featuring the Bad Seeds") == _key(
            "Nick Cave & the Bad Seeds"
        )

    def test_it_does_not_merge_the_solo_artist(self, aliases) -> None:
        """⭐ The reason the alias is needed at all."""
        aliases("Nick Cave featuring the Bad Seeds", "Nick Cave & the Bad Seeds")
        assert _key("Nick Cave featuring the Bad Seeds") != _key("Nick Cave")

    def test_the_alias_is_read_from_the_raw_name(self, aliases) -> None:
        """⚠️ NOT the stripped remainder.

        Looking it up after the strip would ask for "nick cave" — a key that
        either misses the alias entirely or, worse, matches a different one
        registered against the solo artist.
        """
        aliases("Nick Cave featuring the Bad Seeds", "Nick Cave & the Bad Seeds")
        # The alias is registered on the FULL credit; the lookup must see it.
        assert _key("Nick Cave featuring the Bad Seeds") == (
            "nick cave and the bad seeds"
        )

    def test_unrelated_artists_are_untouched(self, aliases) -> None:
        aliases("Nick Cave featuring the Bad Seeds", "Nick Cave & the Bad Seeds")
        assert _key("Bloodywood feat. BABYMETAL") == "bloodywood"
        assert _key("Simon & Garfunkel") == "simon and garfunkel"

    def test_an_alias_to_the_same_name_is_a_no_op(self, aliases) -> None:
        aliases("Papa Roach feat. Maria Brink", "Papa Roach feat. Maria Brink")
        assert _key("Papa Roach feat. Maria Brink") == "papa roach"


class TestItCannotBreakAPlaylistBuild:
    def test_a_missing_alias_table_falls_through(self, monkeypatch) -> None:
        """Pre-bootstrap (or a DB blip) must not stop a playlist build."""

        def _boom():
            raise RuntimeError("no such table: artist_aliases")

        monkeypatch.setattr(artist_alias_service, "_get_map", _boom)
        monkeypatch.setattr(
            artist_alias_service, "resolve_artist_alias",
            lambda name: (_ for _ in ()).throw(RuntimeError("db down")),
        )

        # The heuristic still answers.
        assert _key("Bloodywood feat. BABYMETAL") == "bloodywood"

    def test_an_empty_name_does_not_crash(self, aliases) -> None:
        assert _key("") == ""

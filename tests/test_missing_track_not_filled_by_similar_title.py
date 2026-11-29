"""A missing track must not cause the wrong file to be moved into its slot.

⭐⭐ THE DEFECT.

``Normalize_title_for_lookup`` strips the parenthesised qualifier, and
``_title_adds_a_second_song`` treats "version"/"edit"/"mix"/"live" as ignorable
extension tokens. So

    "Wicked Witch (slow version)"  -> wicked witch
    "Wicked Witch"                 -> wicked witch

compare as an EXACT match. On "Touched by the Crimson King" the slow version was
genuinely missing from the library and only the regular copy existed. The matcher
handed that regular file to the slow version's slot and proposed a rename plus a
duration change — "it would try and move the wrong one to take its place" — while
the track that really is missing was never reported as missing.

The rule now: when the LOOKUP keys agree but the VERBATIM keys do not, the titles
differ by exactly such a marker, so the release's own length has to confirm the
pairing. A marker with a matching length (a remaster) still pairs; a marker with a
contradicting length (a live cut, a slow version) does not.
"""

from __future__ import annotations

import pytest

from services.enrichment.musicbrainz_service import _match_mb_tracks_to_library


def _lib(track_id, title, duration, number="9"):
    return {
        "id": track_id,
        "title": title,
        "artist": "Demons & Wizards",
        "album_artist": "Demons & Wizards",
        "track_number": number,
        "disc_number": "1",
        "duration": duration,
    }


def _mb(number, title, duration):
    return {
        "mb_track_number": number,
        "mb_disc_number": 1,
        "mb_title": title,
        "mb_duration": duration,
    }


def _run(library, mb):
    comparison, extra = _match_mb_tracks_to_library(
        [dict(t) for t in mb], [dict(r) for r in library]
    )
    return comparison, extra


class TestAMissingVersionIsNotFilledByItsSibling:
    def test_the_regular_copy_does_not_take_the_slow_versions_slot(self) -> None:
        comparison, _ = _run(
            [_lib("A", "Wicked Witch", 212, number="9")],
            [
                _mb("9", "Wicked Witch (slow version)", 236),
                _mb("10", "Wicked Witch", 212),
            ],
        )
        slow, regular = comparison
        assert slow["matched"] is False, (
            "the slow version is missing; the regular file must not be moved "
            "into its slot and renamed"
        )
        assert regular["matched"] is True
        assert regular.get("library_track_id") == "A", (
            "the regular copy belongs to its OWN slot"
        )

    def test_the_surviving_copy_is_only_renumbered(self) -> None:
        """It may be at the wrong number — that is a renumber, not a rename."""
        comparison, _ = _run(
            [_lib("A", "Wicked Witch", 212, number="9")],
            [_mb("9", "Wicked Witch (slow version)", 236),
             _mb("10", "Wicked Witch", 212)],
        )
        regular = comparison[1]
        assert "title" not in (regular.get("diff_fields") or []), (
            "proposing a title change here would rename a correct track"
        )

    def test_a_missing_live_cut_is_not_filled_by_the_studio_file(self) -> None:
        comparison, _ = _run(
            [_lib("A", "Song", 200, number="1")],
            [_mb("1", "Song (Live)", 340)],
        )
        assert comparison[0]["matched"] is False


class TestTheLegitimatePairingsStillWork:
    def test_both_copies_present_still_pair_correctly(self) -> None:
        """CONTROL: the case that already worked must keep working."""
        comparison, _ = _run(
            [
                _lib("slow", "Wicked Witch (slow version)", 236, number="9"),
                _lib("reg", "Wicked Witch", 212, number="10"),
            ],
            [
                _mb("9", "Wicked Witch (slow version)", 236),
                _mb("10", "Wicked Witch", 212),
            ],
        )
        assert {c.get("library_track_id") for c in comparison} == {"slow", "reg"}

    def test_a_remaster_with_a_matching_length_still_pairs(self) -> None:
        """A marker is not disqualifying when the release agrees on the length."""
        comparison, _ = _run(
            [_lib("A", "Song", 200, number="1")],
            [_mb("1", "Song (Remastered 2011)", 201)],
        )
        assert comparison[0]["matched"] is True, (
            "a remaster is the same recording; the length confirms it"
        )

    def test_an_unknown_length_stays_permissive(self) -> None:
        """CONTROL: with no durations there is nothing to contradict."""
        comparison, _ = _run(
            [_lib("A", "Wicked Witch", None, number="9")],
            [_mb("9", "Wicked Witch (slow version)", None)],
        )
        assert comparison[0]["matched"] is True

    def test_an_identical_title_always_pairs(self) -> None:
        """CONTROL: a differing length with an identical title is inconclusive."""
        comparison, _ = _run(
            [_lib("A", "Song", 200, number="1")],
            [_mb("1", "Song", 400)],
        )
        assert comparison[0]["matched"] is True


class TestThePairingRuleItself:
    @pytest.mark.parametrize(
        "library_title,mb_title,library_duration,mb_duration,want",
        [
            # A version marker with a contradicting length: refuse.
            ("Song", "Song (Live)", 200, 340, False),
            ("Song", "Song (slow version)", 212, 236, False),
            ("Song", "Song (edit)", 312, 220, False),
            # A version marker with an agreeing length: allow.
            ("Song", "Song (Remastered 2011)", 200, 201, True),
            # Identical titles: always allow.
            ("Song", "Song", 200, 400, True),
            # No lengths: allow.
            ("Song", "Song (Live)", None, None, True),
        ],
    )
    def test_the_rule(
        self, library_title, mb_title, library_duration, mb_duration, want
    ) -> None:
        from services.enrichment.musicbrainz_service import (
            _track_number_pairing_allowed,
        )

        assert (
            _track_number_pairing_allowed(
                library_title, mb_title, library_duration, mb_duration
            )
            is want
        )

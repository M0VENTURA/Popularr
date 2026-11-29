"""Each version on a remix EP must pair with its OWN file.

⭐⭐ THE DEFECT.

``Normalize_title_for_lookup`` strips the parenthesised qualifier, so every
version of one song shares a lookup key:

    "Walkin On Water (Sleigh Ver.)"   -> walkin on water
    "Walkin On Water (Sway Ver.)"     -> walkin on water
    "Walkin On Water (Sped Up Ver.)"  -> walkin on water
    "Walkin On Water (Instrumental)"  -> walkin on water

The matcher then had only the LENGTH to separate them, and on Stray Kids'
"Walkin On Water (Remixes)" the plain track, the Sway version and the
Instrumental were all 228 seconds. Nothing was rejected, so the first eligible
row won:

    MB "Walkin On Water"            -> the Sway file      (proposes a RENAME)
    MB "Walkin On Water (Sway)"     -> the Instrumental   (proposes a RENAME)
    MB "Walkin On Water (Instr.)"   -> unmatched

That is the reported "keep trying to rename these": correct files offered a
title change they must never get, and one real track left unmatched.

THE RULE.

Version words are identity, not decoration. A candidate must carry the SAME set
of version words as the MusicBrainz track (or none at all), unless a file
matches the title verbatim. "sleigh" and "sway" are different recordings even at
identical lengths.
"""

from __future__ import annotations

import pytest

from services.enrichment.musicbrainz_service import (
    _match_mb_tracks_to_library,
    _version_marker_tokens,
)

ARTIST = "Stray Kids"


def _lib(track_id, title, duration, number):
    return {
        "id": track_id,
        "title": title,
        "artist": ARTIST,
        "album_artist": ARTIST,
        "track_number": str(number),
        "disc_number": "1",
        "duration": duration,
    }


def _mb(number, title, duration):
    return {
        "mb_track_number": str(number),
        "mb_disc_number": 1,
        "mb_title": title,
        "mb_duration": duration,
    }


def _run(library, mb):
    comparison, extra = _match_mb_tracks_to_library(
        [dict(t) for t in mb], [dict(r) for r in library]
    )
    return comparison, extra


#: Durations read off the album page: Sleigh 235, Sway 228, Sped Up 209,
#: Instrumental 228. The plain track is genuinely missing from the library.
LIBRARY = [
    _lib("t2", "Walkin On Water (Sleigh Ver.)", 235, 2),
    _lib("t3", "Walkin On Water (Sway Ver.)", 228, 3),
    _lib("t4", "Walkin On Water (Sped Up Ver.)", 209, 4),
    _lib("t5", "Walkin On Water (Instrumental)", 228, 5),
]
RELEASE = [
    _mb(1, "Walkin On Water", 228),
    _mb(2, "Walkin On Water (Sleigh Ver.)", 235),
    _mb(3, "Walkin On Water (Sway Ver.)", 228),
    _mb(4, "Walkin On Water (Sped Up Ver.)", 224),
    _mb(5, "Walkin On Water (Instrumental)", 209),
]


class TestEveryVersionLandsOnItsOwnFile:
    def test_the_versions_pair_with_the_matching_files(self) -> None:
        comparison, _ = _run(LIBRARY, RELEASE)
        # ``mb_track_number`` comes back as an int from the matcher.
        by_number = {int(c["mb_track_number"]): c for c in comparison}
        for number, expected_id in ((2, "t2"), (3, "t3"), (4, "t4"), (5, "t5")):
            assert by_number[number].get("library_track_id") == expected_id, (
                f"MB #{number} {by_number[number]['mb_title']!r} was paired with "
                f"{by_number[number].get('library_title')!r}"
            )

    def test_no_version_track_is_offered_a_rename(self) -> None:
        """The reported symptom: correct files proposed a title change."""
        comparison, _ = _run(LIBRARY, RELEASE)
        for entry in comparison:
            if int(entry["mb_track_number"]) == 1:
                continue  # the plain track really is missing
            assert "title" not in (entry.get("diff_fields") or []), (
                f"{entry['mb_title']!r} was offered a rename of "
                f"{entry.get('library_title')!r}"
            )

    def test_the_genuinely_missing_plain_track_is_unmatched(self) -> None:
        comparison, _ = _run(LIBRARY, RELEASE)
        plain = comparison[0]
        assert plain["matched"] is False, (
            "the plain track is not in the library; a version file must not "
            "stand in for it"
        )

    def test_same_length_versions_do_not_swap(self) -> None:
        """Sway and Instrumental are BOTH 228s — length cannot separate them."""
        comparison, _ = _run(LIBRARY, RELEASE)
        by_number = {int(c["mb_track_number"]): c for c in comparison}
        assert by_number[3].get("library_track_id") != by_number[5].get(
            "library_track_id"
        )


class TestTheMarkerTokens:
    @pytest.mark.parametrize(
        "title,want",
        [
            ("Walkin On Water", frozenset()),
            ("Walkin On Water (Sleigh Ver.)", frozenset({"sleigh"})),
            ("Walkin On Water (Sway Ver.)", frozenset({"sway"})),
            ("Walkin On Water (Sped Up Ver.)", frozenset({"sped", "up"})),
            ("Walkin On Water (Instrumental)", frozenset({"instrumental"})),
        ],
    )
    def test_the_version_words(self, title, want) -> None:
        assert _version_marker_tokens(title) == want

    def test_a_bare_version_suffix_is_not_an_identity(self) -> None:
        """CONTROL: "(Ver.)" alone must not make a title look like a variant."""
        assert _version_marker_tokens("Song (Ver.)") == frozenset()


class TestTheEarlierCasesStillWork:
    def test_a_slow_version_is_not_filled_by_the_plain_file(self) -> None:
        comparison, _ = _run(
            [_lib("a", "Wicked Witch", 212, 9)],
            [_mb(9, "Wicked Witch (slow version)", 236),
             _mb(10, "Wicked Witch", 212)],
        )
        assert comparison[0]["matched"] is False
        assert comparison[1].get("library_track_id") == "a"

    def test_both_copies_still_pair(self) -> None:
        comparison, _ = _run(
            [
                _lib("slow", "Wicked Witch (slow version)", 236, 9),
                _lib("reg", "Wicked Witch", 212, 10),
            ],
            [_mb(9, "Wicked Witch (slow version)", 236),
             _mb(10, "Wicked Witch", 212)],
        )
        assert {c.get("library_track_id") for c in comparison} == {"slow", "reg"}

    def test_a_plain_release_still_pairs_normally(self) -> None:
        """CONTROL: ordinary albums carry no markers and are unaffected."""
        comparison, _ = _run(
            [_lib("x", "Song", 200, 1), _lib("y", "Other", 210, 2)],
            [_mb(1, "Song", 200), _mb(2, "Other", 210)],
        )
        assert [c.get("library_track_id") for c in comparison] == ["x", "y"]

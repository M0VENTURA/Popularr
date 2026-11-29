"""A one-disc release must not keep a disc number, even with no ``disctotal``.

⭐⭐ THE DEFECT.

``build_track_payload`` cleared ``disc_number`` only when the ``disctotal`` TAG
said 1:

    if _disc_total == 1:
        payload["disc_number"] = None

A Soulseek rip of a single-disc album normally carries ``discnumber=1`` and NO
``disctotal`` at all — most rippers omit it. The total therefore came back 0, the
branch never ran, and every such album imported with a disc number of 1 on a
one-disc release. That is the reported "albums with single disk releases are
importing from soulseek with a disk number of one rather than clearing it", and
it is also what makes Navidrome mislabel the album ("disc 1 and disc 0").

THE FIX.

The album's own track list answers the question without guessing: if any track
reports disc 2 or higher the release really is multi-disc, so a genuine disc 1
must be kept — a two-disc rip with no ``disctotal`` would otherwise collide disc
1's track 5 with disc 2's track 5. Everything else treats disc 1 as the
meaningless default position and clears it.
"""

from __future__ import annotations

import pytest

from services.scanning.payload_builder import build_track_payload

ARTIST = "Test Artist"
ALBUM = "Test Album"


def _payload(*, disc_number, album_tags=None, multi_disc=None, track_id="t1"):
    return build_track_payload(
        track={"id": track_id, "title": "Song", "discNumber": disc_number},
        album_name=ALBUM,
        album_artist_value=ARTIST,
        canonical_artist_name=ARTIST,
        extracted={"disc_number": disc_number, "title": "Song"},
        album_tags=album_tags or {},
        album_multi_disc=multi_disc,
    )


class TestASoulseekRipOfASingleDiscAlbum:
    def test_disc_one_is_cleared_with_no_disctotal_tag(self) -> None:
        """THE REPORTED CASE: discnumber=1, no disctotal anywhere."""
        payload = _payload(disc_number=1, album_tags={}, multi_disc=False)
        assert payload["disc_number"] is None, (
            "a one-disc release has no meaningful disc position; keeping 1 "
            "makes Navidrome show 'disc 1 and disc 0'"
        )

    def test_disc_one_is_cleared_when_disctotal_says_one(self) -> None:
        """CONTROL: the branch that already worked must keep working."""
        payload = _payload(disc_number=1, album_tags={"disctotal": 1}, multi_disc=False)
        assert payload["disc_number"] is None


class TestAGenuineMultiDiscRelease:
    def test_disc_one_is_KEPT(self) -> None:
        """A two-disc rip must not lose disc 1 — its track numbers collide."""
        payload = _payload(disc_number=1, album_tags={}, multi_disc=True)
        assert payload["disc_number"] == "1", (
            "clearing disc 1 on a real two-disc release makes disc 1 track 5 "
            "and disc 2 track 5 indistinguishable"
        )

    def test_disc_two_is_kept(self) -> None:
        payload = _payload(disc_number=2, album_tags={}, multi_disc=True)
        assert payload["disc_number"] == "2"

    def test_a_multi_disc_release_with_no_disctotal_still_keeps_disc_one(self) -> None:
        """The guard the fix must not break: total unknown is NOT total one."""
        payload = _payload(disc_number=1, album_tags={}, multi_disc=True)
        assert payload["disc_number"] == "1"


class TestTheUnknownCaseIsUnchanged:
    def test_no_album_judgement_falls_back_to_the_tag_rule(self) -> None:
        """CONTROL: ``multi_disc=None`` means the caller had nothing to add."""
        payload = _payload(disc_number=1, album_tags={}, multi_disc=None)
        assert payload["disc_number"] == 1, (
            "with no album-level judgement the previous behaviour must stand"
        )


class TestTheAlbumJudgement:
    """The caller derives ``album_multi_disc`` from the album's own track list."""

    @pytest.mark.parametrize(
        "disc_numbers,want",
        [
            ([1, 1, 1], False),
            ([1, 2], True),
            ([2, 3], True),
            ([None, None], False),
            ([1, None], False),
        ],
    )
    def test_any_disc_two_or_higher_means_multi_disc(
        self, disc_numbers, want
    ) -> None:
        from services.metadata.disc_number import disc_number_int

        result = any(disc_number_int(n) >= 2 for n in disc_numbers)
        assert result is want

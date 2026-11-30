"""MusicBrainz's compilation verdict beats the album-name guess.

⭐⭐ THE DEFECT.

``detect_greatest_hits_album`` is a bare substring match on the album TITLE:

    _GREATEST_HITS_TOKENS = ("greatest hits", "best of", "anthology",
                             "collection", "singles")

so it fires on real STUDIO albums whose names merely contain a token:

    "Best of Both Worlds"   matched "best of"
    "The Best of Me"        matched "best of"
    "Collection"            matched "collection"

``classify_compilation_category`` then OR'd that guess together with the type
tag:

    if is_compilation_type_tag or detect_greatest_hits_album(album, artist):

An OR can never be contradicted, so a wrong name guess won even against a
definitive MusicBrainz "plain Album".

⭐ WHY MUSICBRAINZ IS THE AUTHORITY HERE.

Compilation is modelled in MusicBrainz as a SECONDARY TYPE on the release group,
set by editors with the whole release in front of them: the tracklist, the
credits, the release history. A substring on the folder name has none of that.
The name check still earns its place as the fallback for an album that has not
been enriched yet — which is the case it was written for, and it is untouched.
"""

from __future__ import annotations

import pytest

from services.catalog.album_classification_service import (
    classify_compilation_category,
    detect_greatest_hits_album,
)


def _cat(album: str, type_text: str | None = None, *, tracks=None, artist="Artist"):
    return classify_compilation_category(
        artist=artist,
        album=album,
        tracks=tracks or [],
        type_text=type_text,
    )


class TestTheNameHeuristicIsStillWrongOnItsOwn:
    """CONTROL: the reason a better signal is needed.

    These assertions pin the heuristic's behaviour so nobody mistakes the fix for
    "the heuristic got smarter" — it did not; it simply no longer overrules a
    real answer.
    """

    @pytest.mark.parametrize(
        "album",
        ["Best of Both Worlds", "The Best of Me", "Collection", "Anthology", "Singles"],
    )
    def test_a_studio_album_name_still_matches_the_token(self, album: str) -> None:
        assert detect_greatest_hits_album(album, "Artist") is True


class TestMusicBrainzWinsWhenPresent:
    @pytest.mark.parametrize(
        "album",
        ["Best of Both Worlds", "The Best of Me", "Collection", "Anthology"],
    )
    def test_a_plain_album_type_clears_a_false_name_match(self, album: str) -> None:
        """⭐ THE FIX: "album" is itself the statement "not a compilation"."""
        assert _cat(album, "album") == ""

    def test_a_compilation_type_is_honoured(self) -> None:
        assert _cat("Greatest Hits", "album+compilation") == "single_artist"

    def test_musicbrainz_can_overrule_a_compilation_sounding_name(self) -> None:
        """CONTROL: even an obviously-compilation name yields to the type."""
        assert _cat("Greatest Hits", "album") == ""

    def test_musicbrainz_can_confirm_an_unremarkable_name(self) -> None:
        """The reverse direction: a plain name MB knows is a compilation."""
        assert _cat("Actual Album", "album+compilation") == "single_artist"

    def test_live_and_remix_types_are_also_definitive(self) -> None:
        """Any type is evidence — "album+live" is not a compilation."""
        assert _cat("Best of Both Worlds", "album+live") == ""
        assert _cat("Greatest Hits", "album+remix") == ""


class TestTheHeuristicNoLongerClassifies:
    """⚠️ INVERTED FROM THE OLD EXPECTATION.

    This class used to pin the name heuristic as the FALLBACK for an unenriched
    album — "without a type, the name still decides". That fallback has been
    removed on request:

        "I'm happy to remove the manual lookup and ignore compilation with no
         musicbrainz data."

    So without a type, nothing is a compilation. The heuristic's own verdict is
    still tested below (it is an accurate description of the NAME), but it no
    longer reaches the classifier.
    """

    def test_without_a_type_a_hits_name_is_not_a_compilation(self) -> None:
        assert _cat("Greatest Hits", None) == ""

    def test_without_a_type_a_plain_name_is_not_a_compilation(self) -> None:
        assert _cat("Actual Album", None) == ""

    def test_the_former_false_positive_is_gone(self) -> None:
        """The reported studio albums are no longer misread — with or without a
        type. Adding the type only confirms what the name no longer decides."""
        for album in ("The Best of Me", "Best of Both Worlds", "Collection"):
            assert _cat(album, None) == "", album
            assert _cat(album, "album") == "", album


class TestVariousArtistsStillWins:
    """The VA checks run BEFORE any of this and must be unaffected."""

    def test_a_va_album_artist_is_still_va(self) -> None:
        """⚠️ The VA check reads ALBUM ARTIST, not the track artist."""
        assert classify_compilation_category(
            artist="Some Performer",
            album="Some Album",
            tracks=[],
            album_artist="Various Artists",
            type_text="album",
        ) == "va"

    def test_a_many_artist_release_is_still_va(self) -> None:
        tracks = [{"artist": name} for name in ("A", "B", "C", "D")]
        assert _cat("Some Album", "album", tracks=tracks) == "va"

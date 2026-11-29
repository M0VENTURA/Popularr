"""A marker must be appended ONCE, however many spellings name it.

⭐⭐ TWO INDEPENDENT DEFECTS produced ``['Christmas', 'Christmas']`` on a seasonal
track, both from the same root cause: work was done on the raw VALUE instead of
the genre the value resolves to.

1. ``split_markers`` looked the value up in a DISPLAY map only. "Holiday" is an
   ALIAS of the ``christmas`` marker, so it was not found, was treated as a
   musical genre, and kept a slot it must never take. It then canonicalised to
   "Christmas" and sat next to the real marker.

2. The restore-after-condensing path re-selected from ``_pre_condense_pool``,
   which is snapshotted BEFORE ``split_markers`` runs — so it handed the marker
   back into the slot pool, and the appending stage added a second copy.

The observed value, straight from the collection export:

    genres = "Pop; Pop Rock; Christmas; Christmas; Holiday"
"""

from __future__ import annotations

import json
import pathlib

from services.enrichment import genre_vocabulary as gv
from services.enrichment.genre_scope import split_markers
from services.enrichment.genre_selection import select_album_or_track_genres


def _vocab() -> gv.Vocabulary:
    return gv.get_vocabulary()


def _no_duplicate_casefold(values: list[str]) -> bool:
    folded = [v.casefold() for v in values]
    return len(folded) == len(set(folded))


class TestSplitMarkersResolvesAliases:
    def test_a_marker_alias_is_not_musical(self) -> None:
        vocab = _vocab()
        musical, markers = split_markers(["Holiday", "Pop"], vocab, max_markers=2)
        assert "Holiday" not in musical, (
            "Holiday is an alias of the christmas marker; treating it as musical "
            "gives it a slot AND a second copy once it canonicalises"
        )
        assert "Holiday" in markers

    def test_a_real_genre_is_still_musical(self) -> None:
        """CONTROL: the alias rule must not sweep up ordinary genres."""
        vocab = _vocab()
        musical, markers = split_markers(["Pop", "Rock"], vocab, max_markers=2)
        assert musical == ["Pop", "Rock"]
        assert markers == []

    def test_an_unknown_value_is_musical(self) -> None:
        """CONTROL: an unrecognised name is left to the caller, not guessed at."""
        vocab = _vocab()
        musical, _ = split_markers(["Some Unlisted Thing"], vocab, max_markers=2)
        assert musical == ["Some Unlisted Thing"]


class TestTheFinalGenresCarryNoDuplicate:
    def test_a_christmas_track_does_not_repeat_the_marker(self) -> None:
        result = select_album_or_track_genres(
            {
                "discogs@album": ["Pop", "Pop Rock"],
                "musicbrainz@track": ["Christmas", "Holiday"],
            },
            max_genres=3,
            album_title="A Christmas Album",
            track_title="Have Yourself a Merry Little Christmas",
        )
        genres = result.get("genres") or []
        assert _no_duplicate_casefold(genres), f"duplicate marker in {genres}"

    def test_the_marker_survives_exactly_once(self) -> None:
        """The fix must reduce the list to one Christmas, not remove it."""
        result = select_album_or_track_genres(
            {
                "discogs@album": ["Pop", "Pop Rock"],
                "musicbrainz@track": ["Christmas", "Holiday"],
            },
            max_genres=3,
            album_title="A Christmas Album",
            track_title="Have Yourself a Merry Little Christmas",
        )
        genres = result.get("genres") or []
        christmas = [g for g in genres if g.casefold() == "christmas"]
        assert len(christmas) == 1, f"expected one Christmas marker, got {genres}"

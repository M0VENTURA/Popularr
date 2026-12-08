"""albumartistsort must follow the ALBUM artist, not the track artist.

Reported: a Various Artists compilation imported from the download queue showed

    albumartist:      Various Artists
    albumartistsort:  Franz Ferdinand      ← the TRACK artist

Nothing in this app ever DERIVED a sort name — every occurrence only read one
from an existing file or forwarded what a release supplied — so the bad value
survived the import and the album "resave" (which never sends a sort name at
all, so the stale frame was left untouched).

``services.metadata.sort_names`` derives it, and ``_write_tags_to_file_impl``
applies it at the single funnel every tag write passes through.
"""

from __future__ import annotations

import pytest

from services.metadata import sort_names


class TestSortNameDerivation:
    def test_a_leading_article_moves_to_the_end(self):
        assert sort_names.derive_sort_name("The Beatles") == "Beatles, The"
        assert sort_names.derive_sort_name("A Perfect Circle") == "Perfect Circle, A"
        assert sort_names.derive_sort_name("An Horse") == "Horse, An"

    def test_a_plain_name_is_unchanged(self):
        assert sort_names.derive_sort_name("Franz Ferdinand") == "Franz Ferdinand"
        assert sort_names.derive_sort_name("Slipknot") == "Slipknot"

    def test_an_already_sorted_name_is_not_transformed_again(self):
        assert sort_names.derive_sort_name("Beatles, The") == "Beatles, The"

    def test_lowercase_article_keeps_its_case(self):
        assert sort_names.derive_sort_name("the beatles") == "beatles, the"

    def test_empty_is_empty(self):
        assert sort_names.derive_sort_name("") == ""
        assert sort_names.derive_sort_name(None) == ""


class TestWhatGetsWritten:
    def test_a_missing_sort_name_is_supplied(self):
        assert (
            sort_names.sort_name_for_album_artist("Various Artists", existing_sort="")
            == "Various Artists"
        )

    def test_an_already_correct_sort_name_is_left_alone(self):
        """A scan must not churn every file it touches."""
        assert (
            sort_names.sort_name_for_album_artist(
                "The Beatles", existing_sort="Beatles, The"
            )
            == ""
        )

    def test_the_reported_contamination_is_corrected(self):
        """The album artist is 'Various Artists'; the stored sort is the track's."""
        assert (
            sort_names.sort_name_for_album_artist(
                "Various Artists",
                existing_sort="Franz Ferdinand",
                track_artist="Franz Ferdinand",
            )
            == "Various Artists"
        )

    def test_a_track_artist_DIFFERING_from_the_album_artist_is_the_signal(self):
        """When both are the same artist the stored value is already right."""
        assert (
            sort_names.sort_name_for_album_artist(
                "The Beatles",
                existing_sort="The Beatles",
                track_artist="The Beatles",
            )
            == ""
        )

    def test_a_curated_sort_name_is_respected(self):
        """MusicBrainz/hand-supplied values must survive."""
        assert (
            sort_names.sort_name_for_album_artist(
                "50 Cent", existing_sort="Fifty Cent", track_artist="50 Cent"
            )
            == ""
        )

    def test_no_album_artist_writes_nothing(self):
        assert (
            sort_names.sort_name_for_album_artist("", existing_sort="Whatever") == ""
        )


class TestItIsAppliedOnTheWritePath:
    def test_the_writer_derives_the_sort_name(self):
        """The derivation must sit on the ONE funnel, not in a caller."""
        import inspect

        from services.metadata import tag_file_service as tfs

        body = inspect.getsource(tfs._write_tags_to_file_impl)
        assert "sort_name_for_album_artist" in body, (
            "the write funnel must derive the sort name, or a new import path "
            "will silently skip it again"
        )
        # And AFTER the fill-missing filter, which would otherwise drop the
        # correction for a file that already has the wrong value.
        assert body.index("sort_name_for_album_artist") > body.index(
            "fill_missing_only"
        ), "the derivation must run after the fill-missing filter"

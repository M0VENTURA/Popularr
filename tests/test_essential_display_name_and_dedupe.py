"""Essential names use the DISPLAY artist name, and one act gets one collection.

REPORTED
--------
    "Anix, The", "Cardigans, The", "Pretty Reckless, The"   vs   "The Superjesus"

The playlist name was built with ``normalize_the_prefix``, which is the SORT form
("The Offspring" -> "Offspring, The"). The library, Navidrome, the artist page
and every report use the DISPLAY form ("The Offspring"), so:

  * the collection could not be found under the artist it belongs to;
  * one act could end up with TWO collections, one under each spelling;
  * the coverage report counted that act twice.

The direction is not a matter of taste — the report says to use the display name.
"""

from __future__ import annotations

import pytest

from helpers.normalization_service import (
    essential_artist_key,
    essential_display_artist_name,
    normalize_the_prefix,
)
from services.popularity.stages.finalise_stage import _essential_playlist_name


class TestTheDisplayNameIsUsed:
    def test_a_the_prefix_is_kept(self):
        """The reported defect: the sort form was used for a user-facing name."""
        assert essential_display_artist_name("The Anix") == "The Anix"
        assert essential_display_artist_name("The Cardigans") == "The Cardigans"
        assert essential_display_artist_name("The Superjesus") == "The Superjesus"

    def test_whitespace_and_punctuation_are_collapsed(self):
        assert essential_display_artist_name("  The   Anix ") == "The Anix"
        assert essential_display_artist_name("The Anix\u00a0") == "The Anix"

    def test_the_old_helper_is_unchanged_for_its_own_callers(self):
        """``normalize_the_prefix`` is still the sort form — used elsewhere."""
        assert normalize_the_prefix("The Offspring") == "Offspring, The"


class TestThePlaylistName:
    def test_it_uses_the_display_form(self):
        assert _essential_playlist_name("The Anix") == "The Anix - Essential Collection"

    def test_it_does_not_use_the_sort_form(self):
        assert "Anix, The" not in _essential_playlist_name("The Anix")

    @pytest.mark.parametrize(
        "artist", ["The Cardigans", "The Pretty Reckless", "The Superjesus"]
    )
    def test_every_reported_artist_reads_naturally(self, artist):
        name = _essential_playlist_name(artist)
        assert name == f"{artist} - Essential Collection"


class TestTheIdentityKeyMergesTheTwoSpellings:
    """One act stored two ways must not become two collections."""

    @pytest.mark.parametrize(
        "left, right",
        [
            ("The Anix", "Anix, The"),
            ("The Cardigans", "Cardigans, The"),
            ("The Pretty Reckless", "Pretty Reckless, The"),
            ("The Offspring", "Offspring, The"),
        ],
    )
    def test_the_two_stored_spellings_collapse(self, left, right):
        assert essential_artist_key(left) == essential_artist_key(right)

    def test_different_acts_do_not(self):
        assert essential_artist_key("The Anix") != essential_artist_key("The Cardigans")

    def test_case_and_punctuation_do_not_split_an_act(self):
        assert essential_artist_key("THE ANIX") == essential_artist_key("The Anix")
        assert essential_artist_key("The Anix!") == essential_artist_key("The Anix")

    def test_a_non_the_artist_is_its_own_key(self):
        assert essential_artist_key("Radiohead") == "radiohead"

    def test_leading_the_is_not_part_of_the_identity(self):
        assert essential_artist_key("The Offspring") == essential_artist_key("Offspring")
        assert essential_artist_key("The Offspring") == essential_artist_key("Offspring, The")

    def test_unicode_hyphens_and_apostrophes_collapse(self):
        assert essential_artist_key("blink\u2010182") == essential_artist_key("blink-182")
        assert essential_artist_key("Leaves\u2019 Eyes") == essential_artist_key("Leaves' Eyes")
        assert essential_display_artist_name("blink\u2010182") == "blink-182"
        assert essential_display_artist_name("Leaves\u2019 Eyes") == "Leaves' Eyes"

    def test_a_sort_form_display_name_is_restored(self):
        assert essential_display_artist_name("Anix, The") == "The Anix"


class TestPlaylistIdentityKey:
    def test_all_spellings_share_one_key(self):
        from services.popularity.stages.finalise_stage import _essential_playlist_name_key

        names = [
            "The Offspring - Essential Collection",
            "Offspring - Essential Collection",
            "Offspring, The - Essential Collection",
        ]
        assert len({_essential_playlist_name_key(n) for n in names}) == 1

    def test_unicode_variant_shares_the_key(self):
        from services.popularity.stages.finalise_stage import _essential_playlist_name_key

        assert _essential_playlist_name_key(
            "blink\u2010182 - Essential Collection"
        ) == _essential_playlist_name_key("blink-182 - Essential Collection")

    def test_vocalist_family_keeps_its_own_key(self):
        from services.popularity.stages.finalise_stage import _essential_playlist_name_key

        assert _essential_playlist_name_key(
            "The Offspring - Essential Vocalist Collection"
        ) != _essential_playlist_name_key("The Offspring - Essential Collection")

    def test_sync_matches_and_renames_a_legacy_name(self):
        from services.playlists import playlist_navidrome_service as pns
        from services.popularity.stages.finalise_stage import _essential_playlist_name_key

        class _Client:
            def __init__(self):
                self.renamed = []

            def fetch_all_playlists(self):
                return [{"id": "p1", "name": "Offspring - Essential Collection"}]

            def fetch_playlist(self, playlist_id):
                return {"tracks": [{"id": "a"}]}

            def rename_playlist(self, playlist_id, new_name):
                self.renamed.append((playlist_id, new_name))
                return True

            def update_playlist_songs(self, *a, **k):
                raise AssertionError("membership was already correct")

        client = _Client()
        result = pns.sync_playlist_by_name(
            client,
            "The Offspring - Essential Collection",
            ["a"],
            name_key=_essential_playlist_name_key,
        )
        assert client.renamed == [("p1", "The Offspring - Essential Collection")]
        assert result["unchanged"] is True
        assert result.get("renamed_from") == "Offspring - Essential Collection"


class TestTheDuplicateMergeInTheRefresh:
    def test_it_dedupes_on_identity_not_the_raw_string(self):
        import inspect

        from services.popularity.stages import finalise_stage as fs

        body = inspect.getsource(fs._refresh_all_essential_collections)
        assert "essential_artist_key" in body, (
            "casefold alone treats 'The Anix' and 'Anix, The' as two artists"
        )

    def test_the_display_spelling_wins_the_slot(self):
        import inspect

        from services.popularity.stages import finalise_stage as fs

        body = inspect.getsource(fs._refresh_all_essential_collections)
        assert "_is_sort_form" in body, (
            "the sort-form duplicate must never win the slot"
        )


class TestTheReverseLookupAcceptsBothSpellings:
    """⚠️ Renaming the template would orphan every existing playlist unless the
    lookup still resolves the old names."""

    def test_the_old_and_new_names_both_resolve(self, monkeypatch):
        from services.popularity.stages import finalise_stage as fs

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, *a, **k):
                class _R:
                    def fetchall(self):
                        return [("The Anix",)]

                return _R()

        monkeypatch.setattr(fs, "db_session", lambda: _Session())
        assert fs._artist_for_essential_playlist(
            "The Anix - Essential Collection"
        ) == "The Anix"
        assert fs._artist_for_essential_playlist(
            "Anix, The - Essential Collection"
        ) == "The Anix"

    def test_leading_the_and_unicode_variants_resolve_to_the_artist(self, monkeypatch):
        from services.popularity.stages import finalise_stage as fs

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, *a, **k):
                class _R:
                    def fetchall(self):
                        return [("The Offspring",), ("blink-182",)]

                return _R()

        monkeypatch.setattr(fs, "db_session", lambda: _Session())
        assert fs._artist_for_essential_playlist(
            "Offspring - Essential Collection"
        ) == "The Offspring"
        assert fs._artist_for_essential_playlist(
            "Offspring, The - Essential Collection"
        ) == "The Offspring"
        assert fs._artist_for_essential_playlist(
            "blink\u2010182 - Essential Collection"
        ) == "blink-182"

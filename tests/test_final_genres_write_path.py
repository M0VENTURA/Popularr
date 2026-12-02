"""Final Genres — the §2 write path, rule by rule.

The specification is ``documentation/genre-playlist-selection-spec.md``. These
tests cover the WRITE half (§2): canonical spelling, the tags/music split, the
three-music-genre ceiling with generic parents removed, the album/artist
fallback, Christmas detection, de-duplication, and the
``enforce_on_write`` validation that refuses a broken value.
"""

from __future__ import annotations

import pytest

from services.enrichment import final_genres as fg
from services.enrichment.final_genres import (
    FinalGenres,
    build_final_genres,
    canonical_genre,
    christmas_by_title,
    final_genre_value,
    order_tags,
    remove_generic_parents,
    split_tags_and_music,
    title_case_genre,
    validate_final_genres,
    enforce_final_genres,
)


# ---------------------------------------------------------------------------
# §2.2 Canonical spelling
# ---------------------------------------------------------------------------

class TestCanonicalSpelling:
    def test_a_raw_lowercase_value_is_title_cased(self):
        """§2.2: "Write canonical Title Case, never raw lowercase"."""
        assert canonical_genre("melodic death metal") == "Melodic Death Metal"

    def test_acronyms_survive(self):
        for raw, expected in (
            ("ebm", "EBM"),
            ("idm", "IDM"),
            ("uk garage", "UK Garage"),
            ("k-pop", "K-Pop"),
            ("r&b", "R&B"),
        ):
            assert canonical_genre(raw) == expected, raw

    def test_a_unicode_hyphen_is_folded_to_ascii(self):
        """§2.2: ``‐``→``-``."""
        assert canonical_genre("post\u2010punk") == "Post-Punk"

    def test_synonyms_are_applied(self):
        """§1 ``genres.synonyms``: hip hop / britpop / synth-pop resolve."""
        config = {"synonyms": {"hip hop": "Hip-Hop", "britpop": "Brit Pop", "synth pop": "Synthpop"}}
        assert canonical_genre("hip hop", config) == "Hip-Hop"
        assert canonical_genre("britpop", config) == "Brit Pop"
        assert canonical_genre("synth pop", config) == "Synthpop"

    def test_small_words_stay_lower_inside_a_name(self):
        assert title_case_genre("drum and bass") == "Drum and Bass"
        assert title_case_genre("rock & roll") == "Rock & Roll"

    def test_an_empty_value_stays_empty(self):
        assert canonical_genre("   ") == ""


# ---------------------------------------------------------------------------
# §2.3 / §2.6 / §2.7 Tags vs music, order, dedupe
# ---------------------------------------------------------------------------

class TestTagsAndMusic:
    def test_tags_are_split_from_music(self):
        music, tags = split_tags_and_music(["Heavy Metal", "Cover", "Live"])
        assert music == ["Heavy Metal"]
        assert tags == ["Cover", "Live"]

    def test_tags_are_ordered_by_the_configured_order(self):
        """§2.7: ``Heavy Metal; Progressive Metal; Cover; Live``."""
        _music, tags = split_tags_and_music(["Live", "Cover"])
        assert tags == ["Cover", "Live"]

    def test_holiday_aliases_collapse_to_one_christmas_never_both(self):
        """§2.6: "Holiday→Christmas (never both)"."""
        music, tags = split_tags_and_music(["Pop", "Holiday", "Christmas", "Xmas"])
        assert music == ["Pop"]
        assert tags == ["Christmas"]

    def test_an_alias_mapped_to_null_is_dropped(self):
        """``comedy rock: null`` is neither a tag nor a music genre."""
        music, tags = split_tags_and_music(["Comedy Rock", "Pop"])
        assert music == ["Pop"]
        assert tags == []

    def test_tag_order_keeps_unknown_tags_after_the_known_ones(self):
        assert order_tags(["Zebra", "Cover", "Acoustic"]) == ["Cover", "Acoustic", "Zebra"]

    def test_duplicate_tags_are_deduplicated_case_insensitively(self):
        assert order_tags(["cover", "Cover", "COVER"]) == ["Cover"]


# ---------------------------------------------------------------------------
# §2.4 The music ceiling and generic parents
# ---------------------------------------------------------------------------

class TestMusicCeiling:
    def test_at_most_three_music_genres(self):
        result = build_final_genres(
            ["Rock", "Pop", "Punk", "Metal", "Jazz", "Blues", "Folk"]
        )
        assert len(result.music) <= 3

    def test_a_generic_root_is_removed_beside_its_own_subgenre(self):
        assert remove_generic_parents(["Metal", "Melodic Death Metal"]) == [
            "Melodic Death Metal"
        ]

    def test_two_specific_genres_of_one_family_both_survive(self):
        """``Heavy Metal`` + ``Progressive Metal`` is TWO readings."""
        assert remove_generic_parents(["Heavy Metal", "Progressive Metal"]) == [
            "Heavy Metal",
            "Progressive Metal",
        ]

    def test_an_unknown_genre_is_never_removed(self):
        assert remove_generic_parents(["Not A Real Genre", "Metal"]) == [
            "Not A Real Genre",
            "Metal",
        ]


# ---------------------------------------------------------------------------
# §2.5 Fallback
# ---------------------------------------------------------------------------

class TestFallback:
    def test_the_album_genre_is_used_when_the_track_has_no_music_genre(self):
        result = build_final_genres(
            ["Cover"],
            album_track_genres=[["Punk"], ["Punk"], ["Punk"], ["Pop"]],
        )
        assert result.music == ["Punk"]
        assert result.tags == ["Cover"]

    def test_the_album_share_floor_is_respected(self):
        """A genre on ONE of four tracks is not the album's genre (50%)."""
        result = build_final_genres(
            ["Cover"],
            album_track_genres=[["Punk"], ["Indie Rock"], ["Folk"], ["Jazz"]],
        )
        assert result.music == []

    def test_the_artist_fallback_runs_after_the_album_one(self):
        result = build_final_genres(
            [],
            album_track_genres=None,
            artist_track_genres=[
                ["Synthpop"], ["Synthpop"], ["New Wave"], ["Art Pop"],
            ],
        )
        assert result.music[0] == "Synthpop"

    def test_no_music_genre_is_reported_and_logged(self, capsys):
        """⭐ structlog writes to STDOUT, so the log line is read there."""
        fg.reset_report()
        result = build_final_genres([], title="Untitled", album="Unknown")
        assert result.no_music_genre is True
        assert "NO_MUSIC_GENRE" in capsys.readouterr().out
        assert fg.report_snapshot()["NO_MUSIC_GENRE"] >= 1

    def test_the_fallback_order_is_configurable(self):
        config = {
            "max_genres": 3,
            "remove_generic_parents": True,
            "enforce_on_write": True,
            "tag_order": ["Cover", "Live", "Acoustic", "Remix", "Christmas"],
            "tag_aliases": {},
            "fallback": {"order": ["artist"], "album_min_share": 0.5, "artist_top_n": 1},
            "synonyms": {},
        }
        result = build_final_genres(
            [],
            config=config,
            album_track_genres=[["Punk"]],
            artist_track_genres=[["Jazz"]],
        )
        assert result.music == ["Jazz"]


# ---------------------------------------------------------------------------
# Christmas detection
# ---------------------------------------------------------------------------

class TestChristmasByTitle:
    @pytest.mark.parametrize(
        "title,album",
        [
            ("All I Want for Christmas Is You", ""),
            ("", "A Very Special Christmas"),
            ("Rudolph the Red-Nosed Reindeer", ""),
            ("Feliz Navidad", ""),
            ("Winter Wonderland", ""),
        ],
    )
    def test_seasonal_wording_is_detected(self, title, album):
        assert christmas_by_title(title, album) is True

    def test_an_ordinary_track_is_not_seasonal(self):
        assert christmas_by_title("Red Right Hand", "Let Love In") is False

    def test_a_title_match_adds_the_tag_and_logs_it(self, capsys):
        fg.reset_report()
        result = build_final_genres(["Pop"], title="Silent Night")
        assert "Christmas" in result.tags
        assert result.christmas_by_title is True
        assert "CHRISTMAS_BY_TITLE" in capsys.readouterr().out
        assert fg.report_snapshot()["CHRISTMAS_BY_TITLE"] == 1

    def test_the_title_match_does_not_duplicate_an_existing_tag(self):
        result = build_final_genres(["Pop", "Christmas"], title="Silent Night")
        assert result.tags == ["Christmas"]


# ---------------------------------------------------------------------------
# §2.8 Validation + enforce_on_write
# ---------------------------------------------------------------------------

class TestValidation:
    def test_a_well_formed_value_has_no_violations(self):
        assert validate_final_genres("Heavy Metal, Progressive Metal, Cover") == []

    def test_a_tag_before_the_music_is_a_violation(self):
        violations = validate_final_genres("Cover, Heavy Metal")
        assert violations and "before a music genre" in violations[0]

    def test_a_lowercase_entry_is_a_violation(self):
        violations = validate_final_genres("alternative rock")
        assert any("lowercase" in v for v in violations)

    def test_duplicates_are_a_violation(self):
        violations = validate_final_genres("Alternative Rock, alternative rock")
        assert any("duplicate" in v for v in violations)

    def test_more_than_three_music_genres_is_a_violation(self):
        violations = validate_final_genres("Rock, Pop, Punk, Metal")
        assert any("maximum of 3" in v for v in violations)

    def test_enforce_refuses_to_write_an_invalid_value(self, capsys):
        result = FinalGenres(music=["Rock", "Pop", "Punk", "Metal"], tags=[])
        result.violations = validate_final_genres(result)
        assert enforce_final_genres(result, config={"enforce_on_write": True}) == ""
        assert "Final genre validation failed" in capsys.readouterr().out

    def test_enforcement_can_be_switched_off_but_still_logs(self, capsys):
        result = FinalGenres(music=["Rock", "Pop", "Punk", "Metal"], tags=[])
        result.violations = validate_final_genres(result)
        value = enforce_final_genres(result, config={"enforce_on_write": False})
        assert value
        assert "Final genre validation failed" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The write path itself
# ---------------------------------------------------------------------------

class TestTheWritePathUsesTheSameFunction:
    def test_the_album_blend_keeps_music_first_then_tags(self):
        from services.metadata import album_tag_sync_service as svc

        assert svc._merge_album_blend_with_affiliations(
            "Progressive Metal", ["Cover"]
        ) == "Progressive Metal, Cover"

    def test_the_ma_ebab_blend_is_deduplicated(self):
        from services.metadata import album_tag_sync_service as svc

        merged = svc._merge_album_blend_with_affiliations(
            "Progressive Metal, cover", ["Cover"]
        )
        assert merged.casefold().count("cover") == 1, merged

    def test_a_holiday_tag_becomes_christmas_not_both(self):
        from services.metadata import album_tag_sync_service as svc

        merged = svc._merge_album_blend_with_affiliations("Pop", ["Holiday"])
        assert merged == "Pop, Christmas"

    def test_final_genre_value_is_the_single_formatter(self):
        assert final_genre_value(["Cover", "Heavy Metal"]) == "Heavy Metal, Cover"

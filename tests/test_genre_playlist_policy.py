"""Genre families, eligibility, duplicate merge, selection and ordering (§3–§7).

Pure-policy tests: no database, no Navidrome. The report counts (§9) are pinned
here too, because they are the numbers the Config page shows.
"""

from __future__ import annotations

import datetime as dt

import pytest

from services.playlists.genre_families import (
    FAMILY_CHILDRENS,
    FAMILY_CLASSICAL,
    FAMILY_COUNTRY,
    FAMILY_ELECTRONIC,
    FAMILY_FOLK,
    FAMILY_HIP_HOP,
    FAMILY_JAZZ,
    FAMILY_METAL,
    FAMILY_POP,
    FAMILY_PUNK,
    FAMILY_ROCK,
    FAMILY_SOUL_BLUES,
    FAMILY_UNCLASSIFIED,
    classify_family,
    family_of,
    playlist_family,
)
from services.playlists.genre_playlist_policy import (
    DECISION_CREATE,
    DECISION_DELETE,
    DECISION_KEEP,
    DECISION_SKIP,
    PlaylistPlan,
    canonical_rank,
    christmas_eligible,
    cover_eligible,
    duplicate_key,
    decide,
    genre_eligible,
    interleave_artists,
    iso_week,
    merge_duplicates,
    normalize_artist,
    normalize_title,
    plan_christmas_playlists,
    plan_cover_playlists,
    plan_genre_playlist,
    plan_report,
    select_tracks,
    shuffle_seed,
    weekly_shuffle,
)


def row(
    track_id: str,
    artist: str = "Artist",
    title: str = "Song",
    genres: str = "Rock",
    *,
    stars: int = 5,
    album: str = "Album",
    final_score: float = 50.0,
    listeners: int = 1000,
    **extra,
) -> dict:
    base = {
        "id": track_id,
        "artist": artist,
        "album_artist": artist,
        "album": album,
        "title": title,
        "genres": genres,
        "stars": stars,
        "final_score": final_score,
        "lastfm_listeners": listeners,
        "is_live": 0,
        "is_compilation": 0,
    }
    base.update(extra)
    return base


DEDUPE = {
    "enabled": True,
    "key": ["artist_normalised", "title_normalised"],
    "strip_title_qualifiers": [
        "remaster", "remastered", "radio edit", "single version", "album version",
        "deluxe", "edition", "extended", "explicit", "clean", "live",
    ],
    "keep_separate_tags": ["Live", "Acoustic", "Remix"],
    "canonical_preference": ["non_live", "studio", "highest_stars", "highest_final_score"],
}


# ---------------------------------------------------------------------------
# §3 Families
# ---------------------------------------------------------------------------

class TestFamilies:
    @pytest.mark.parametrize(
        "genre,family",
        [
            ("Punk", FAMILY_PUNK),
            ("Punk Rock", FAMILY_PUNK),
            ("Hardcore Punk", FAMILY_PUNK),
            ("Hardcore", FAMILY_PUNK),
            ("Pop Punk", FAMILY_PUNK),
            ("Heavy Metal", FAMILY_METAL),
            ("Metalcore", FAMILY_METAL),
            ("Deathcore", FAMILY_METAL),
            ("Djent", FAMILY_METAL),
            ("Hip-Hop", FAMILY_HIP_HOP),
            ("Trap", FAMILY_HIP_HOP),
            ("Grime", FAMILY_HIP_HOP),
            ("Grunge", FAMILY_ROCK),
            ("Shoegaze", FAMILY_ROCK),
            ("Brit Pop", FAMILY_ROCK),
            ("Synthpop", FAMILY_POP),
            ("K-Pop", FAMILY_POP),
            ("Disco", FAMILY_POP),
            ("Bluegrass", FAMILY_COUNTRY),
            ("Swing", FAMILY_JAZZ),
            ("Funk", FAMILY_SOUL_BLUES),
            ("Techno", FAMILY_ELECTRONIC),
            ("EBM", FAMILY_ELECTRONIC),
            ("Neofolk", FAMILY_FOLK),
            ("Opera", FAMILY_CLASSICAL),
            ("Children's Music", FAMILY_CHILDRENS),
        ],
    )
    def test_the_specs_own_examples(self, genre, family):
        assert classify_family(genre) == family, genre

    def test_punk_is_checked_before_the_core_rule(self):
        """"Hardcore Punk" ends in "core" but belongs to Punk (§3)."""
        assert classify_family("Hardcore Punk") == FAMILY_PUNK
        assert classify_family("Metalcore") == FAMILY_METAL

    def test_parent_overrides_decide_the_family(self):
        """``Post-Punk: Alternative Rock`` → Rock, NOT Punk."""
        assert classify_family("Post-Punk") == FAMILY_ROCK
        assert classify_family("Gothic Rock") == FAMILY_ROCK
        assert classify_family("Dance-Punk") == FAMILY_ROCK

    def test_an_unmatched_genre_has_no_family(self):
        assert classify_family("Field Recording") is None
        assert family_of("Field Recording") == FAMILY_UNCLASSIFIED

    def test_the_playlist_family_is_the_most_common_of_three(self):
        assert playlist_family(["Heavy Metal", "Progressive Metal"]) == FAMILY_METAL
        assert playlist_family(["Pop Punk", "Punk", "Alternative Rock"]) == FAMILY_PUNK

    def test_a_tie_resolves_to_the_first_listed_genre(self):
        assert playlist_family(["Heavy Metal", "Pop"]) == FAMILY_METAL
        assert playlist_family(["Pop", "Heavy Metal"]) == FAMILY_POP

    def test_no_music_genres_is_unclassified(self):
        assert playlist_family([]) == FAMILY_UNCLASSIFIED


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

class TestNormalisation:
    def test_accents_case_and_guest_credits_are_removed(self):
        assert normalize_artist("Motörhead") == normalize_artist("MOTORHEAD")
        assert normalize_artist("Band feat. Guest") == normalize_artist("Band")
        assert normalize_artist("Band ft. Someone") == normalize_artist("Band")

    def test_ampersand_and_the_word_and_are_one_artist(self):
        assert normalize_artist("Nick Cave & the Bad Seeds") == normalize_artist(
            "Nick Cave and the Bad Seeds"
        )

    def test_a_duo_keeps_its_own_key(self):
        """Folding "&" must not split a duo into its members."""
        assert normalize_artist("Simon & Garfunkel") != normalize_artist("Simon")

    def test_title_qualifiers_are_stripped(self):
        qualifiers = ["remaster", "remastered", "radio edit", "album version"]
        assert normalize_title("Song (Remastered 2011)", qualifiers=qualifiers) == "song"
        assert normalize_title("Song - Radio Edit", qualifiers=qualifiers) == "song"
        assert normalize_title("Song (Album Version)", qualifiers=qualifiers) == "song"

    def test_performance_qualifiers_stay_in_the_title_key(self):
        qualifiers = ["remaster", "radio edit"]
        assert normalize_title("Song (Live)", qualifiers=qualifiers) == "song live"
        assert normalize_title("Song (Acoustic)", qualifiers=qualifiers) == "song acoustic"

    def test_the_dedupe_key_appends_a_kept_separate_tag(self):
        studio = duplicate_key(row("a", "Band", "Song", "Rock"), dedupe=DEDUPE)
        live = duplicate_key(row("b", "Band", "Song", "Rock; Live"), dedupe=DEDUPE)
        assert studio != live
        assert live[1].endswith("::live")


# ---------------------------------------------------------------------------
# §6 Duplicate merge
# ---------------------------------------------------------------------------

class TestDuplicateMerge:
    def test_the_same_recording_becomes_one_row(self):
        merged = merge_duplicates(
            [row("a", "Band", "Song", stars=5), row("b", "Band", "Song", stars=4)],
            dedupe=DEDUPE,
        )
        assert len(merged) == 1
        assert merged[0]["_merged_count"] == 2

    def test_the_canonical_copy_inherits_the_highest_stars(self):
        """§6: "All copies inherit canonical stars for playlist purposes"."""
        merged = merge_duplicates(
            [
                row("single", "Band", "Song", stars=3, album="Song - Single"),
                row("comp", "Band", "Song", stars=5, album="Greatest Hits", is_compilation=1),
            ],
            dedupe=DEDUPE,
        )
        assert len(merged) == 1
        # The STUDIO original is the canonical copy (§6's "original studio over
        # compilation"), and it takes the group's highest tier.
        assert merged[0]["id"] == "single"
        assert merged[0]["stars"] == 5

    def test_the_studio_original_beats_a_compilation_copy(self):
        merged = merge_duplicates(
            [
                row("comp", "Band", "Song", stars=5, album="Greatest Hits", is_compilation=1),
                row("studio", "Band", "Song", stars=4, album="Album"),
            ],
            dedupe=DEDUPE,
        )
        assert merged[0]["id"] == "studio"
        assert merged[0]["stars"] == 5

    def test_a_live_take_is_not_merged_with_the_studio_recording(self):
        merged = merge_duplicates(
            [
                row("studio", "Band", "Song", stars=4),
                row("live", "Band", "Song", stars=5, genres="Rock; Live"),
            ],
            dedupe=DEDUPE,
        )
        assert {r["id"] for r in merged} == {"studio", "live"}

    def test_a_non_live_copy_is_preferred(self):
        merged = merge_duplicates(
            [
                row("live", "Band", "Song", stars=5, is_live=1),
                row("studio", "Band", "Song", stars=4),
            ],
            dedupe=DEDUPE,
        )
        assert merged[0]["id"] == "studio"

    def test_different_artists_are_never_merged(self):
        merged = merge_duplicates(
            [row("a", "One", "Song"), row("b", "Two", "Song")], dedupe=DEDUPE
        )
        assert len(merged) == 2

    def test_canonical_rank_is_public_and_stable(self):
        assert canonical_rank(row("a", "Band", "Song", stars=5)) == canonical_rank(
            row("a", "Band", "Song", stars=5)
        )


# ---------------------------------------------------------------------------
# §4 Eligibility
# ---------------------------------------------------------------------------

class TestGenreEligibility:
    def test_a_specific_genre_needs_only_presence(self):
        assert genre_eligible(row("1", genres="Post-Hardcore; Rock"), "Post-Hardcore")

    def test_a_genre_the_track_does_not_carry_is_never_eligible(self):
        assert not genre_eligible(row("1", genres="Rock"), "Punk")

    def test_a_tag_never_matches_a_genre(self):
        assert not genre_eligible(row("1", genres="Cover"), "Cover")

    def test_a_broad_genre_is_eligible_when_it_is_the_only_music_genre(self):
        assert genre_eligible(row("1", genres="Rock"), "Rock")

    def test_a_broad_genre_is_eligible_when_a_same_family_genre_is_present(self):
        assert genre_eligible(row("1", genres="Hard Rock; Grunge"), "Hard Rock")

    def test_a_broad_genre_is_not_eligible_when_another_family_leads(self):
        assert not genre_eligible(row("1", genres="Pop Punk; Rock"), "Rock")

    def test_punk_is_not_eligible_for_a_single_hardcore_punk_genre(self):
        """"Converge: Hardcore Punk; Metalcore" — not Punk (§8.8)."""
        converge = row("1", genres="Hardcore Punk; Metalcore")
        assert not genre_eligible(converge, "Punk")

    def test_punk_is_eligible_with_two_punk_family_genres(self):
        assert genre_eligible(row("1", genres="Punk; Pop Punk"), "Punk")

    def test_punk_rock_presence_makes_punk_rock_eligible(self):
        """"Punk Rock" is the §4.1 pair-mate of "Punk"; its presence is enough."""
        assert genre_eligible(row("1", genres="Punk Rock; Heavy Metal"), "Punk Rock")

    def test_a_lone_punk_beside_a_foreign_family_is_not_enough(self):
        assert not genre_eligible(row("1", genres="Punk; Heavy Metal"), "Punk")

    def test_an_excluded_tag_bars_the_row(self):
        assert not genre_eligible(
            row("1", genres="Rock; Christmas"), "Rock", exclude_tags=("Christmas",)
        )

    def test_only_the_first_three_music_genres_are_considered(self):
        assert not genre_eligible(
            row("1", genres="Pop; Jazz; Folk; Rock"), "Rock", considered=3
        )


class TestCoverEligibility:
    def test_a_cover_of_the_matching_family_qualifies(self):
        assert cover_eligible(row("1", genres="Rock; Cover"), FAMILY_ROCK)

    def test_the_wrong_family_does_not_qualify(self):
        assert not cover_eligible(row("1", genres="Rock; Cover"), FAMILY_METAL)

    def test_a_christmas_cover_is_excluded(self):
        assert not cover_eligible(row("1", genres="Rock; Cover; Christmas"), FAMILY_ROCK)

    def test_an_unclassified_cover_is_excluded(self):
        assert not cover_eligible(row("1", genres="Cover"), FAMILY_UNCLASSIFIED)

    def test_a_non_cover_is_excluded(self):
        assert not cover_eligible(row("1", genres="Rock"), FAMILY_ROCK)


class TestChristmasEligibility:
    def test_the_tag_is_required(self):
        assert christmas_eligible(row("1", genres="Pop; Christmas"))
        assert not christmas_eligible(row("1", genres="Pop"))

    def test_a_family_list_requires_the_family(self):
        assert christmas_eligible(row("1", genres="Pop; Christmas"), family=FAMILY_POP)
        assert not christmas_eligible(row("1", genres="Pop; Christmas"), family=FAMILY_METAL)


# ---------------------------------------------------------------------------
# §5 Selection
# ---------------------------------------------------------------------------

class TestSelection:
    def test_tiers_are_walked_from_five_down(self):
        rows = [
            row("4a", stars=4, final_score=99.0),
            row("5a", stars=5, final_score=1.0),
            row("3a", stars=3, final_score=100.0),
        ]
        selected = select_tracks(rows, allowed_stars=(5, 4), max_tracks=10, max_per_artist=0)
        assert [r["id"] for r in selected] == ["5a", "4a"]

    def test_within_a_tier_the_final_score_leads(self):
        rows = [row("low", final_score=10.0), row("high", final_score=90.0)]
        selected = select_tracks(rows, max_tracks=10, max_per_artist=0)
        assert [r["id"] for r in selected] == ["high", "low"]

    def test_listeners_break_a_score_tie(self):
        rows = [
            row("fewer", final_score=50.0, listeners=10),
            row("more", final_score=50.0, listeners=10_000),
        ]
        selected = select_tracks(rows, max_tracks=10, max_per_artist=0)
        assert [r["id"] for r in selected] == ["more", "fewer"]

    def test_the_artist_cap_is_skipped_not_stopped(self):
        rows = [row(f"a{i}", artist="A", final_score=100 - i) for i in range(4)]
        rows.append(row("b0", artist="B", final_score=1.0))
        selected = select_tracks(rows, max_tracks=10, max_per_artist=2)
        assert [r["id"] for r in selected] == ["a0", "a1", "b0"]

    def test_the_cap_counts_a_normalised_primary_artist(self):
        rows = [
            row("a1", artist="Band", final_score=100.0),
            row("a2", artist="Band feat. Guest", final_score=99.0),
            row("a3", artist="BAND", final_score=98.0),
        ]
        selected = select_tracks(rows, max_tracks=10, max_per_artist=2)
        assert len(selected) == 2

    def test_the_max_tracks_ceiling_stops_the_walk(self):
        rows = [row(f"t{i}", artist=f"A{i}", final_score=100 - i) for i in range(10)]
        assert len(select_tracks(rows, max_tracks=3, max_per_artist=0)) == 3


# ---------------------------------------------------------------------------
# §7 Ordering
# ---------------------------------------------------------------------------

class TestOrdering:
    def test_the_seed_is_the_iso_week_plus_the_playlist_name(self):
        moment = dt.datetime(2026, 11, 4)
        assert iso_week(moment) == "2026-W45"
        # The NAME is casefolded so two spellings of one playlist rotate together.
        assert shuffle_seed("Rock - Top Tracks", when=moment) == "2026-W45::rock - top tracks"

    def test_the_order_is_stable_within_a_week(self):
        rows = [row(f"t{i}") for i in range(8)]
        monday = dt.datetime(2026, 11, 2)
        friday = dt.datetime(2026, 11, 6)
        assert [r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=monday)] == [
            r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=friday)
        ]

    def test_the_order_changes_the_next_week(self):
        rows = [row(f"t{i}") for i in range(8)]
        this_week = weekly_shuffle(rows, "Rock - Top Tracks", when=dt.datetime(2026, 11, 4))
        next_week = weekly_shuffle(rows, "Rock - Top Tracks", when=dt.datetime(2026, 11, 11))
        assert [r["id"] for r in this_week] != [r["id"] for r in next_week]

    def test_two_playlists_do_not_share_an_order(self):
        rows = [row(f"t{i}") for i in range(12)]
        one = [r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=dt.datetime(2026, 11, 4))]
        two = [r["id"] for r in weekly_shuffle(rows, "Pop - Top Tracks", when=dt.datetime(2026, 11, 4))]
        assert one != two

    def test_interleave_breaks_an_adjacent_same_artist_run(self):
        rows = [
            row("a1", artist="A"),
            row("a2", artist="A"),
            row("b1", artist="B"),
        ]
        assert [r["artist"] for r in interleave_artists(rows)] == ["A", "B", "A"]

    def test_interleave_leaves_no_run_it_cannot_break(self):
        rows = [row("a1", artist="A"), row("a2", artist="A"), row("a3", artist="A")]
        assert [r["id"] for r in interleave_artists(rows)] == ["a1", "a2", "a3"]


# ---------------------------------------------------------------------------
# Decisions and the report (§9)
# ---------------------------------------------------------------------------

class TestPlanningAndReport:
    def _pool(self, count: int, *, genres: str = "Rock", artist_prefix: str = "A") -> list[dict]:
        """*count* DISTINCT recordings, so the dedupe rule cannot collapse them."""
        return [
            row(
                f"t{i}",
                artist=f"{artist_prefix}{i % 20}",
                title=f"Song {i}",
                genres=genres,
                final_score=100 - i,
            )
            for i in range(count)
        ]

    def test_a_pool_below_the_minimum_is_not_created(self):
        plan = plan_genre_playlist(
            "Rock",
            self._pool(74),
            genre_cfg={
                "min_tracks": 75, "delete_below": 60, "max_tracks": 300,
                "allowed_stars": [5, 4], "max_per_artist": 5,
                "match_genres_considered": 3,
            },
            dedupe=DEDUPE,
        )
        assert plan.decision == DECISION_SKIP
        assert plan.selected == 74

    def test_a_pool_at_the_minimum_is_created(self):
        plan = plan_genre_playlist(
            "Rock",
            self._pool(75),
            genre_cfg={
                "min_tracks": 75, "delete_below": 60, "max_tracks": 300,
                "allowed_stars": [5, 4], "max_per_artist": 5,
                "match_genres_considered": 3,
            },
            dedupe=DEDUPE,
        )
        assert plan.decision == DECISION_CREATE

    def test_an_existing_playlist_below_the_delete_floor_is_deleted(self):
        plan = plan_genre_playlist(
            "Rock",
            self._pool(10),
            genre_cfg={"min_tracks": 75, "delete_below": 60, "max_tracks": 300,
                       "allowed_stars": [5, 4], "max_per_artist": 5},
            dedupe=DEDUPE,
            existing=["Rock - Top Tracks"],
        )
        assert plan.decision == DECISION_DELETE

    def test_an_existing_playlist_between_the_floors_is_left_alone(self):
        """§5: below ``min_tracks`` but at/above ``delete_below`` is not churn."""
        plan = PlaylistPlan(name="Rock - Top Tracks", kind="genre", tracks=[{}] * 70)
        plan.min_tracks, plan.delete_below = 75, 60
        assert decide(plan, exists=True).decision == DECISION_KEEP
        assert plan.selected == 70

    def test_the_report_counts_every_decision(self):
        plans = [
            PlaylistPlan(name="a", kind="genre", tracks=[{}] * 100, decision=DECISION_CREATE),
            PlaylistPlan(name="b", kind="genre", tracks=[{}] * 100, decision=DECISION_KEEP),
            PlaylistPlan(name="c", kind="genre", tracks=[], decision=DECISION_SKIP),
            PlaylistPlan(name="d", kind="genre", tracks=[], decision=DECISION_DELETE),
        ]
        report = plan_report(plans)
        assert report["totals"] == {
            "playlists": 4, "created": 1, "kept": 1, "skipped": 1, "deleted": 1,
        }
        first = report["playlists"][0]
        assert first["selected"] == 100
        assert "star_counts" in first and "distinct_artists" in first

    def test_the_plan_carries_pool_selected_stars_and_artists(self):
        plan = plan_genre_playlist(
            "Rock",
            self._pool(80),
            genre_cfg={"min_tracks": 75, "delete_below": 60, "max_tracks": 300,
                       "allowed_stars": [5, 4], "max_per_artist": 5},
            dedupe=DEDUPE,
        )
        assert plan.pool_size == 80
        assert plan.selected == 80
        assert plan.star_counts == {5: 80}
        assert plan.distinct_artists == 20

    def test_cover_plans_are_one_per_family_and_require_cover(self):
        rows = [row(f"c{i}", artist=f"A{i}", genres="Rock; Cover") for i in range(60)]
        rows.append(row("christmas", genres="Rock; Cover; Christmas"))
        rows.append(row("plain", genres="Rock"))
        plans = plan_cover_playlists(
            rows,
            cover_cfg={"min_tracks": 50, "max_tracks": 150, "max_per_artist": 5,
                       "allowed_stars": [5, 4], "name_template": "{genre} - Great Covers"},
            dedupe=DEDUPE,
        )
        assert [p.name for p in plans] == ["Rock - Great Covers"]
        assert plans[0].selected == 60
        assert plans[0].decision == DECISION_CREATE

    def test_christmas_plans_include_top_christmas(self):
        rows = [row(f"x{i}", artist=f"A{i}", genres="Pop; Christmas") for i in range(55)]
        plans = plan_christmas_playlists(
            rows,
            christmas_cfg={
                "enabled": True, "min_tracks": 50, "max_tracks": 150,
                "allowed_stars": [5, 4, 3], "max_per_artist": 10,
                "top_christmas": {"enabled": True, "name": "Top Christmas", "max_tracks": 150},
            },
            dedupe=DEDUPE,
        )
        assert [p.name for p in plans] == ["Pop Christmas", "Top Christmas"]
        assert all(p.decision == DECISION_CREATE for p in plans)

    def test_christmas_can_be_switched_off(self):
        plans = plan_christmas_playlists(
            [row("x", genres="Pop; Christmas")], christmas_cfg={"enabled": False}
        )
        assert plans == []

    def test_cover_playlists_can_be_switched_off(self):
        plans = plan_cover_playlists(
            [row("x", genres="Rock; Cover")], cover_cfg={"enabled": False}
        )
        assert plans == []

    def test_cover_family_selection_is_honoured(self):
        rows = [
            row("metal", genres="Heavy Metal; Cover", title="Metal Song", artist="Metal Artist"),
            row("rock", genres="Rock; Cover", title="Rock Song", artist="Rock Artist"),
            row("pop", genres="Pop; Cover", title="Pop Song", artist="Pop Artist"),
        ]
        plans = plan_cover_playlists(
            rows,
            cover_cfg={
                "enabled": True,
                "selection": ["metal", "rock"],
                "min_tracks": 1,
            },
        )
        assert [p.name for p in plans] == [
            "Metal - Great Covers",
            "Rock - Great Covers",
        ]

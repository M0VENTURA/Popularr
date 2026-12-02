"""The specification's §8 ACCEPTANCE TESTS — all fifteen.

``documentation/genre-playlist-selection-spec.md`` §8 lists fifteen cases the
implementation has to satisfy. Each test here is numbered to match, and states
the expected outcome in the spec's own words, so a failure names the requirement
rather than the mechanism.

They are written against the PUBLIC entry points — ``build_final_genres`` for
the write path and ``genre_playlist_policy`` for the playlist path — so they hold
whatever the internals do.
"""

from __future__ import annotations

import datetime as dt

from services.enrichment.final_genres import build_final_genres
from services.playlists.genre_playlist_policy import (
    DECISION_CREATE,
    DECISION_SKIP,
    genre_eligible,
    merge_duplicates,
    plan_christmas_playlists,
    plan_cover_playlists,
    plan_genre_playlist,
    select_tracks,
    weekly_shuffle,
)

DEDUPE = {
    "enabled": True,
    "key": ["artist_normalised", "title_normalised"],
    "strip_title_qualifiers": [
        "remaster", "remastered", "radio edit", "single version", "album version",
        "deluxe", "edition", "extended", "explicit", "clean",
    ],
    "keep_separate_tags": ["Live", "Acoustic", "Remix"],
    "canonical_preference": ["non_live", "studio", "highest_stars", "highest_final_score"],
}

GENRE_CFG = {
    "min_tracks": 75,
    "delete_below": 60,
    "max_tracks": 300,
    "allowed_stars": [5, 4],
    "max_per_artist": 5,
    "match_genres_considered": 3,
    "exclude_tags": ["Christmas", "Live"],
}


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


# ---------------------------------------------------------------------------
# Write path (§2)
# ---------------------------------------------------------------------------

def test_1_cover_and_two_metal_genres_keep_the_music_first_then_the_tag():
    """1. Cover; Heavy Metal; Progressive Metal → Heavy Metal; Progressive Metal; Cover"""
    result = build_final_genres(["Cover", "Heavy Metal", "Progressive Metal"])
    assert result.music == ["Heavy Metal", "Progressive Metal"]
    assert result.tags == ["Cover"]
    # The written value is music first, tag last — the ORDER is the contract.
    assert result.value == "Heavy Metal, Progressive Metal, Cover"


def test_2_holiday_and_christmas_collapse_to_one_tag_after_the_music():
    """2. Holiday; Christmas; Pop → Pop; Christmas"""
    result = build_final_genres(["Holiday", "Christmas", "Pop"])
    assert result.music == ["Pop"]
    assert result.tags == ["Christmas"]
    assert result.value == "Pop, Christmas"


def test_3_a_cover_only_track_takes_the_album_genre():
    """3. Only Cover, album mostly Punk → Punk; Cover"""
    result = build_final_genres(
        ["Cover"],
        album_track_genres=[["Punk"], ["Punk"], ["Punk"], ["Punk"], ["Pop"]],
    )
    assert result.music == ["Punk"]
    assert result.tags == ["Cover"]
    assert result.value == "Punk, Cover"


def test_4_forty_five_genres_are_reduced_to_three_plus_tags():
    """4. Elvis 45 genres → <=3 music + tags"""
    many = [
        "Rock", "Pop", "Punk", "Metal", "Jazz", "Blues", "Folk", "Country",
        "Techno", "House", "Soul", "Funk", "Gospel", "Reggae", "Ska", "Grunge",
        "Emo", "Disco", "Opera", "Ambient", "Trance", "Swing", "Celtic",
        "Bluegrass", "Americana", "Rockabilly", "Surf Rock", "Doo-Wop",
        "Glam Rock", "Gospel Choir", "Big Band", "Easy Listening", "Lounge",
        "Choral", "Orchestral", "Children's Music", "Holiday", "Soundtrack",
        "Spoken Word", "Novelty", "Christmas", "Cover", "Live", "Acoustic",
        "Remix",
    ]
    result = build_final_genres(many)
    assert len(result.music) <= 3
    assert result.music, "the music genres must not be lost to the tag split"
    for tag in result.tags:
        assert tag not in result.music


def test_5_lowercase_raw_values_are_written_in_title_case():
    """5. lowercase raw → Title Case"""
    result = build_final_genres(["melodic death metal", "progressive metal", "cover"])
    assert "Melodic Death Metal" in result.music
    assert "Progressive Metal" in result.music
    assert all(value[:1].isupper() for value in [*result.music, *result.tags])


# ---------------------------------------------------------------------------
# Eligibility (§4)
# ---------------------------------------------------------------------------

def test_6_nick_cave_is_not_punk_and_is_eligible_alternative_rock():
    """6. Nick Cave Red Right Hand not Punk, eligible Alternative Rock"""
    nick_cave = row(
        "nc", "Nick Cave & the Bad Seeds", "Red Right Hand",
        "Alternative Rock; Post-Punk; Cover",
    )
    assert genre_eligible(nick_cave, "Alternative Rock") is True
    assert genre_eligible(nick_cave, "Punk") is False


def test_7_eisbrecher_is_not_punk_and_is_eligible_industrial_metal():
    """7. Eisbrecher not Punk, eligible Industrial Metal"""
    eisbrecher = row("eb", "Eisbrecher", "Verrückt", "Industrial Metal")
    assert genre_eligible(eisbrecher, "Industrial Metal") is True
    assert genre_eligible(eisbrecher, "Punk") is False


def test_8_converge_is_not_punk_but_is_eligible_for_hardcore_punk_and_metalcore():
    """8. Converge Hardcore Punk; Metalcore not Punk, eligible both leaves"""
    converge = row("cv", "Converge", "Jane Doe", "Hardcore Punk; Metalcore")
    assert genre_eligible(converge, "Punk") is False
    assert genre_eligible(converge, "Hardcore Punk") is True
    assert genre_eligible(converge, "Metalcore") is True


def test_9_blink_182_pop_punk_only_gets_a_pop_punk_top_tracks_playlist():
    """9. blink-182 Pop Punk only → Pop Punk - Top Tracks

    The genre is NOT folded into Punk, and the playlist is named for the genre
    the track carries. The pool spans artists because §5's five-per-artist cap
    applies to this list as much as to any other.
    """
    rows = [
        row("blink-0", "blink-182", "All the Small Things", "Pop Punk", final_score=100.0),
    ]
    rows.extend(
        row(f"pp{i}", f"Pop Punk Band {i % 30}", f"Song {i}", "Pop Punk", final_score=90 - i)
        for i in range(100)
    )
    assert all(genre_eligible(item, "Pop Punk") for item in rows)

    plan = plan_genre_playlist("Pop Punk", rows, genre_cfg=GENRE_CFG, dedupe=DEDUPE)
    assert plan.name == "Pop Punk - Top Tracks"
    assert plan.decision == DECISION_CREATE
    assert "blink-0" in {track["id"] for track in plan.tracks}


def test_10_the_cure_is_never_gothic_metal_or_punk():
    """10. The Cure Gothic Rock; Post-Punk never Gothic Metal/Punk"""
    cure = row("tc", "The Cure", "A Forest", "Gothic Rock; Post-Punk")
    assert genre_eligible(cure, "Punk") is False
    assert genre_eligible(cure, "Gothic Metal") is False
    # …while its actual genres stay eligible.
    assert genre_eligible(cure, "Gothic Rock") is True
    assert genre_eligible(cure, "Post-Punk") is True


# ---------------------------------------------------------------------------
# Duplicate merge, selection, covers, Christmas, ordering (§5–§7)
# ---------------------------------------------------------------------------

def test_11_one_recording_appears_once_whichever_copy_is_rated_higher():
    """11. same title single 3★ vs compilation 5★ → one track"""
    merged = merge_duplicates(
        [
            row("single", "Band", "Song", stars=3, album="Song - Single"),
            row("comp", "Band", "Song", stars=5, album="Greatest Hits", is_compilation=1),
        ],
        dedupe=DEDUPE,
    )
    assert len(merged) == 1
    assert merged[0]["stars"] == 5


def test_12_a_genre_playlist_respects_every_cap_and_is_not_created_below_its_minimum():
    """12. no artist >5, no star<4, <=300, >=75 else not created"""
    rows = [
        row(
            f"g{i}",
            artist=f"Artist {i % 40}",
            title=f"Song {i}",
            genres="Rock",
            stars=5 if i % 2 else 4,
            final_score=100 - i,
        )
        for i in range(320)
    ]
    plan = plan_genre_playlist("Rock", rows, genre_cfg=GENRE_CFG, dedupe=DEDUPE)

    assert plan.decision == DECISION_CREATE
    assert plan.selected <= 300
    assert plan.selected >= 75
    selected = plan.tracks
    assert all(int(t["stars"]) >= 4 for t in selected)
    per_artist: dict[str, int] = {}
    for track in selected:
        per_artist[track["artist"]] = per_artist.get(track["artist"], 0) + 1
    assert max(per_artist.values()) <= 5

    # 74 eligible tracks is below the creation minimum, so nothing is created.
    small = plan_genre_playlist("Rock", rows[:74], genre_cfg=GENRE_CFG, dedupe=DEDUPE)
    assert small.decision == DECISION_SKIP


def test_13_a_cover_playlist_is_all_covers_no_christmas_and_fifty_to_a_hundred_and_fifty():
    """13. cover all Cover, none Christmas, 50-150"""
    rows = [
        row(f"c{i}", artist=f"Artist {i % 20}", title=f"Song {i}", genres="Rock; Cover")
        for i in range(200)
    ]
    rows.append(row("xmas", genres="Rock; Cover; Christmas"))

    plans = plan_cover_playlists(rows, cover_cfg={
        "min_tracks": 50, "max_tracks": 150, "max_per_artist": 5,
        "allowed_stars": [5, 4], "require_tags": ["Cover"],
        "exclude_tags": ["Christmas"], "name_template": "{genre} - Great Covers",
    }, dedupe=DEDUPE)

    assert len(plans) == 1
    plan = plans[0]
    assert plan.decision == DECISION_CREATE
    assert 50 <= plan.selected <= 150
    assert all("Cover" in t["genres"] for t in plan.tracks)
    assert not any("Christmas" in t["genres"] for t in plan.tracks)
    assert all("xmas" != t["id"] for t in plan.tracks)


def test_14_christmas_lists_are_seasonal_capped_and_ordered_by_stars():
    """14. Christmas all Christmas, <=10/artist, 3★ only after 4-5★, 50-150"""
    rows = [
        row(
            f"x{i}",
            artist=f"Artist {i % 5}",
            title=f"Holly {i}",
            genres="Pop; Christmas",
            stars=[5, 5, 4, 3, 3][i % 5],
            final_score=100 - i,
        )
        for i in range(200)
    ]
    plans = plan_christmas_playlists(rows, christmas_cfg={
        "enabled": True, "min_tracks": 50, "max_tracks": 150,
        "allowed_stars": [5, 4, 3], "max_per_artist": 10,
        "require_tags": ["Christmas"],
        "top_christmas": {"enabled": True, "name": "Top Christmas", "max_tracks": 150},
    }, dedupe=DEDUPE)

    by_name = {plan.name: plan for plan in plans}
    assert set(by_name) == {"Pop Christmas", "Top Christmas"}
    for plan in plans:
        assert plan.decision == DECISION_CREATE
        assert 50 <= plan.selected <= 150
        assert all("Christmas" in t["genres"] for t in plan.tracks)
        per_artist: dict[str, int] = {}
        for track in plan.tracks:
            per_artist[track["artist"]] = per_artist.get(track["artist"], 0) + 1
        assert max(per_artist.values()) <= 10

    # ⚠️ "3★ only after 4-5★" is a SELECTION rule (§5), not a final-order one:
    # §7 then rotates the finished list, so the pushed order is deliberately not
    # star-sorted. The tier walk is therefore asserted on the selection itself.
    selected = select_tracks(rows, allowed_stars=(5, 4, 3), max_tracks=150, max_per_artist=10)
    tiers = [int(track["stars"]) for track in selected]
    assert tiers == sorted(tiers, reverse=True)
    assert 3 in tiers, "the 3★ tier must be reachable once 4-5★ run out"


def test_15_the_order_is_stable_within_an_iso_week_and_differs_the_next():
    """15. same ISO week same order; next week different"""
    rows = [row(f"o{i}", artist=f"Artist {i % 3}", title=f"Song {i}") for i in range(12)]
    wednesday = dt.datetime(2026, 11, 4)
    thursday = dt.datetime(2026, 11, 5)
    next_wednesday = dt.datetime(2026, 11, 11)

    first = [r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=wednesday)]
    same_week = [r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=thursday)]
    following = [r["id"] for r in weekly_shuffle(rows, "Rock - Top Tracks", when=next_wednesday)]

    assert first == same_week
    assert first != following
    assert sorted(first) == sorted(following), "the rotation must not change membership"

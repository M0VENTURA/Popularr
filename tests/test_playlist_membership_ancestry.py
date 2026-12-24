"""Parent playlists must include their composed child genres."""

from __future__ import annotations

from services.enrichment.genre_aggregation_service import (
    playlist_membership_genres,
    playlist_pool_genres,
)


def test_a_composed_child_pools_into_its_parent_playlists():
    membership = playlist_membership_genres("Symphonic Power Metal", limit=4)

    assert "Symphonic Power Metal" in membership
    assert "Power Metal" in membership
    assert "Symphonic Metal" in membership


def test_the_exact_pool_still_has_no_ancestors():
    """Reports and diagnostics must see the track's actual genres only."""
    exact = playlist_pool_genres("Symphonic Power Metal", limit=4)

    assert exact == ["Symphonic Power Metal"]


def test_a_marker_is_not_a_playlist_membership_genre():
    assert playlist_membership_genres("Acoustic") == []


def test_nu_metal_does_not_roll_into_the_alternative_rock_playlist():
    """Alternative Metal lists Alternative Rock as a second parent, but a
    Nu Metal / Alternative Metal track is a METAL reading — rolling it into
    Alternative Rock put every Slipknot song in the Alternative Rock playlist."""
    membership = playlist_membership_genres("Nu Metal", limit=4)

    assert "Nu Metal" in membership
    assert "Alternative Metal" in membership
    assert "Alternative Rock" not in membership


def test_alternative_metal_does_not_roll_into_the_alternative_rock_playlist():
    membership = playlist_membership_genres("Alternative Metal", limit=4)

    assert "Alternative Metal" in membership
    assert "Alternative Rock" not in membership


def test_post_hardcore_and_screamo_do_not_roll_into_hardcore_punk():
    assert playlist_membership_genres("Post-Hardcore", limit=4) == ["Post-Hardcore"]
    screamo = playlist_membership_genres("Screamo", limit=4)
    assert "Screamo" in screamo
    assert "Hardcore Punk" not in screamo


def test_hardcore_metal_is_not_hardcore_punk():
    membership = playlist_membership_genres("Hardcore", limit=4)
    assert "Hardcore" in membership
    assert "Hardcore Punk" not in membership


def test_intermediate_parents_are_used_before_the_root():
    membership = playlist_membership_genres("Technical Thrash Metal", limit=4)

    assert "Technical Thrash Metal" in membership
    assert "Thrash Metal" in membership
    assert "Heavy Metal" in membership
    assert "Metal" not in membership


def test_include_roots_supports_rule_matching_without_cross_family_leaks():
    membership = playlist_membership_genres(
        "Technical Thrash Metal", include_roots=True
    )

    assert "Thrash Metal" in membership
    assert "Heavy Metal" in membership
    assert "Metal" in membership
    assert "Rock" not in membership

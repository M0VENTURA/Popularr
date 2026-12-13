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

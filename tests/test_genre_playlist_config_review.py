"""Genre/playlist config review fixes (no threshold changes)."""

from __future__ import annotations

from services.enrichment.genre_approval import classify_genre_change
from services.enrichment.genre_selection import _settings_from_config


# ── P0-1: Navidrome and Last.fm are non-configurable zero ────────────────
def test_navidrome_and_lastfm_cannot_be_re_enabled_by_config(monkeypatch):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_genre_selection_config",
        lambda: {"source_weights": {"navidrome": 0.3, "lastfm": 0.7, "discogs": 0.9}},
    )
    settings = _settings_from_config(None)
    assert settings.source_weights["navidrome"] == 0.0
    assert settings.source_weights["lastfm"] == 0.0
    # A permitted source still honours its configured value.
    assert settings.source_weights["discogs"] == 0.9


def test_the_defaults_are_already_zero():
    settings = _settings_from_config(None)
    assert settings.source_weights["navidrome"] == 0.0
    assert settings.source_weights["lastfm"] == 0.0


# ── P0-3: multi-family blend is rejected ─────────────────────────────────
def test_the_reported_polluted_blend_is_auto_rejected():
    """A Killer's Confession - Unbroken (Acoustic)."""
    verdict = classify_genre_change(
        "Acoustic",
        "Black Metal, Chiptune, Conscious Hip-Hop, Acoustic",
    )
    assert verdict["class"] == "auto_reject"
    assert "multi_family_blend" in verdict["reasons"]


def test_a_two_family_hybrid_is_still_allowed():
    """Folk Metal is metal + folk; two families is not a blend."""
    verdict = classify_genre_change("Metal", "Folk Metal, Acoustic")
    assert verdict["class"] != "auto_reject"


def test_a_single_family_refinement_is_not_rejected():
    verdict = classify_genre_change("Metal", "Black Metal, Death Metal")
    assert verdict["class"] != "auto_reject"


# ── P1-7: rollup exclusions ──────────────────────────────────────────────
def test_punk_excludes_post_punk_hardcore_punk_and_ska():
    from helpers.config_helpers import get_playlists_config

    exclusions = get_playlists_config()["genre_playlists_rollup_exclusions"]
    punk = {v.casefold() for v in exclusions.get("punk", ())}
    assert "post-punk" in punk
    assert "hardcore punk" in punk
    assert "post-hardcore" in punk
    assert "screamo" in punk
    assert "ska" in punk


def test_rollup_exclusions_can_be_narrowed_but_not_emptied_by_accident():
    from helpers.config_helpers import _coerce_rollup_exclusions

    narrowed = _coerce_rollup_exclusions({"punk": ["Ska"]})
    assert narrowed["punk"] == ("Ska",)
    # An unrelated/empty value must not silently drop the shipped rule.
    assert _coerce_rollup_exclusions({"punk": []})["punk"]
    assert _coerce_rollup_exclusions(None)["punk"]

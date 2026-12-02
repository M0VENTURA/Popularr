"""The specification's §1 config keys, and how they map onto the existing ones.

The rules under test:

* the SPEC defaults are what an absent key means;
* a NEW key wins, then the EXISTING equivalent, then the spec default — so an
  install that tuned ``genre_playlists_create_threshold`` keeps its tuning;
* the Config page renders the new controls and its collector saves them, so a
  page save cannot silently drop the block.

``documentation/genre-playlist-selection-spec.md`` §1.
"""

from __future__ import annotations

import pathlib

import pytest

import helpers.config_helpers as ch
from helpers.config_schema import fields_for_group


# ---------------------------------------------------------------------------
# Spec defaults
# ---------------------------------------------------------------------------

class TestSpecDefaults:
    def test_the_final_genres_defaults_match_the_spec(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {})
        cfg = ch.get_final_genres_config()
        assert cfg["max_genres"] == 3
        assert cfg["remove_generic_parents"] is True
        assert cfg["enforce_on_write"] is True
        assert cfg["tag_order"] == [
            "Cover", "Live", "Acoustic", "Remix", "Christmas", "Soundtrack", "Comedy",
        ]
        assert cfg["tag_aliases"]["holiday"] == "Christmas"
        assert cfg["tag_aliases"]["comedy rock"] is None
        assert cfg["fallback"] == {
            "order": ["album", "artist"], "album_min_share": 0.5, "artist_top_n": 3,
        }
        assert cfg["parent_overrides"]["Post-Punk"] == "Alternative Rock"

    def test_the_playlist_defaults_match_the_spec(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {})
        cfg = ch.get_genre_playlist_policy_config()

        genre = cfg["genre"]
        assert genre["min_tracks"] == 75
        assert genre["delete_below"] == 60
        assert genre["max_tracks"] == 300
        assert genre["allowed_stars"] == [5, 4]
        assert genre["max_per_artist"] == 5
        assert genre["match_genres_considered"] == 3
        assert genre["exclude_tags"] == ["Christmas", "Live"]
        assert genre["order_mode"] == "random"

        cover = cfg["cover"]
        assert (cover["min_tracks"], cover["max_tracks"]) == (50, 150)
        assert cover["require_tags"] == ["Cover"]
        assert cover["exclude_tags"] == ["Christmas"]
        assert cover["max_per_artist"] == 5

        christmas = cfg["christmas"]
        assert christmas["enabled"] is True
        assert (christmas["min_tracks"], christmas["max_tracks"]) == (50, 150)
        assert christmas["allowed_stars"] == [5, 4, 3]
        assert christmas["max_per_artist"] == 10
        assert christmas["top_christmas"] == {
            "enabled": True, "name": "Top Christmas", "max_tracks": 150,
        }

        assert cfg["dedupe"]["enabled"] is True
        assert cfg["dedupe"]["key"] == ["artist_normalised", "title_normalised"]
        assert "remaster" in cfg["dedupe"]["strip_title_qualifiers"]
        assert cfg["dedupe"]["keep_separate_tags"] == ["Live", "Acoustic", "Remix"]
        assert cfg["shuffle"]["interleave_artists"] is True
        assert cfg["shuffle"]["reshuffle"] == "weekly"

    def test_the_family_defaults_are_the_specs_parent_overrides(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {})
        overrides = ch.get_genre_family_config()["parent_overrides"]
        assert overrides["Gothic Rock"] == "Alternative Rock"
        assert overrides["Punk Blues"] == "Blues Rock"


# ---------------------------------------------------------------------------
# Mapping onto the existing equivalents
# ---------------------------------------------------------------------------

class TestMappingOntoExistingKeys:
    def test_the_new_genre_keys_win(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "genre_playlists_create_threshold": 100,
            "genre": {"min_tracks": 80},
        }})
        assert ch.get_genre_playlist_policy_config()["genre"]["min_tracks"] == 80

    def test_the_existing_thresholds_are_honoured(self, monkeypatch):
        """An install that tuned the flat keys must not lose that tuning."""
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "genre_playlists_create_threshold": 120,
            "genre_playlists_delete_threshold": 90,
            "genre_playlists_max_tracks": 250,
            "genre_playlists_max_per_artist": 3,
            "genre_playlists_max_genres": 2,
        }})
        genre = ch.get_genre_playlist_policy_config()["genre"]
        assert genre["min_tracks"] == 120
        assert genre["delete_below"] == 90
        assert genre["max_tracks"] == 250
        assert genre["max_per_artist"] == 3
        assert genre["match_genres_considered"] == 2

    def test_the_existing_star_floor_expands_to_the_allowed_tiers(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "genre_playlists_min_stars": 3,
        }})
        assert ch.get_genre_playlist_policy_config()["genre"]["allowed_stars"] == [5, 4, 3]

    def test_the_existing_covers_keys_map_onto_the_cover_block(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "covers_genre_playlists_enabled": True,
            "covers_genre_playlists_min_tracks": 30,
            "covers_genre_playlists_max_tracks": 90,
            "covers_genre_playlists_name_template": "{genre} - Covers",
        }})
        cover = ch.get_genre_playlist_policy_config()["cover"]
        assert cover["enabled"] is True
        assert (cover["min_tracks"], cover["max_tracks"]) == (30, 90)
        assert cover["name_template"] == "{genre} - Covers"

    def test_the_interleave_and_shuffle_switches_are_read(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "playlist_interleave_artists": False,
            "shuffle": {"interleave_artists": False, "reshuffle": "weekly"},
        }})
        shuffle = ch.get_genre_playlist_policy_config()["shuffle"]
        assert shuffle["interleave_artists"] is False

    def test_the_excluded_artists_list_is_read(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "excluded_artists": ["Disturbed"],
        }})
        assert ch.get_genre_playlist_policy_config()["excluded_artists"] == ["Disturbed"]

    def test_zero_max_tracks_survives_as_unlimited(self, monkeypatch):
        monkeypatch.setattr(ch, "get_config", lambda: {"playlists": {
            "genre_playlists_max_tracks": 0,
        }})
        assert ch.get_genre_playlist_policy_config()["genre"]["max_tracks"] == 0


# ---------------------------------------------------------------------------
# Config page + export
# ---------------------------------------------------------------------------

class TestTheConfigPageWorks:
    def test_the_new_controls_render(self):
        group = {f["id"]: f for f in fields_for_group("christmas", {})}
        for field_id in (
            "playlists_christmas_enabled",
            "playlists_christmas_min_tracks",
            "playlists_christmas_max_tracks",
            "playlists_christmas_max_per_artist",
            "playlists_top_christmas_enabled",
            "playlists_top_christmas_name",
            "playlists_top_christmas_max_tracks",
        ):
            assert field_id in group, field_id

    def test_a_configured_value_is_rendered(self):
        config = {"playlists": {"christmas": {"min_tracks": 42}}}
        group = {f["id"]: f for f in fields_for_group("christmas", config)}
        assert group["playlists_christmas_min_tracks"]["value"] == 42

    def test_the_collector_saves_the_nested_block(self):
        """A page save must not drop the keys it renders."""
        source = pathlib.Path("test_site/static/js/pages/config.js").read_text(
            encoding="utf-8"
        )
        for field_id in (
            "playlists_christmas_enabled",
            "playlists_christmas_min_tracks",
            "playlists_christmas_max_tracks",
            "playlists_christmas_max_per_artist",
            "playlists_top_christmas_enabled",
            "playlists_top_christmas_name",
            "playlists_top_christmas_max_tracks",
            "playlists_cover_min_tracks",
            "playlists_cover_max_tracks",
            "genre_selection_enforce_on_write",
        ):
            assert field_id in source, field_id

    def test_the_export_reports_drift_for_the_new_keys(self):
        from helpers.config_export import build_config_export
        from helpers.config_schema import schema_defaults

        config = {"playlists": {"christmas": {"min_tracks": 42}}}
        changed = build_config_export(config, defaults=schema_defaults())[
            "changed_from_default"
        ]
        assert changed.get("playlists.christmas.min_tracks") == 42

    def test_an_absent_key_is_not_drift(self):
        from helpers.config_export import build_config_export
        from helpers.config_schema import schema_defaults

        changed = build_config_export({}, defaults=schema_defaults())["changed_from_default"]
        assert not any(key.startswith("playlists.christmas") for key in changed)


# ---------------------------------------------------------------------------
# The family planner reads the policy
# ---------------------------------------------------------------------------

class TestTheFamilyPlannerUsesThePolicy:
    def _rows(self, count: int = 60) -> list[dict]:
        return [
            {
                "id": f"t{i}",
                "artist": f"Artist {i % 20}",
                "album_artist": f"Artist {i % 20}",
                "album": "Album",
                "title": f"Song {i}",
                "genres": "Rock; Cover; Christmas",
                "stars": 5,
                "final_score": 100 - i,
                "lastfm_listeners": 1000,
                "is_live": 0,
                "is_compilation": 0,
            }
            for i in range(count)
        ]

    def test_the_christmas_plans_are_produced_from_the_default_policy(self):
        from services.playlists.genre_family_playlists import plan_family_playlists

        plans = plan_family_playlists(self._rows(), existing=[])
        names = {plan.name for plan in plans}
        assert "Rock Christmas" in names
        assert "Top Christmas" in names

    def test_the_covers_block_is_off_unless_enabled(self, monkeypatch):
        """The existing ``covers_genre_playlists_enabled`` default is OFF (§1 has
        no covers enable key), so a fresh install gets no family covers lists."""
        from services.playlists import genre_family_playlists as gfp

        plans = gfp.plan_family_playlists(self._rows(), existing=[])
        assert not any(plan.kind == "cover" for plan in plans)

    def test_enabling_the_cover_block_produces_a_family_covers_plan(self, monkeypatch):
        monkeypatch.setattr(
            ch,
            "get_config",
            lambda: {"playlists": {"covers_genre_playlists_enabled": True}},
        )
        from services.playlists import genre_family_playlists as gfp

        plans = gfp.plan_family_playlists(
            [dict(row, genres="Rock; Cover") for row in self._rows()], existing=[]
        )
        assert [plan.name for plan in plans if plan.kind == "cover"] == [
            "Rock - Great Covers"
        ]

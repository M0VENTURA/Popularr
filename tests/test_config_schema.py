"""The Config page's schema is the single source for the migrated cards.

The Playlists → Global Rules / Genre Top Tracks cards are the pilot. These tests
pin the three things the hand-written page used to duplicate (and drift on):

* the rendered field's current value/default,
* the shipped default used by the config export's ``changed_from_default``,
* server-side validation of the same bounds the form renders.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers.config_export import build_config_export
from helpers.config_schema import (
    SCHEMA,
    _PLAYLIST_FIELDS,
    fields_for_group,
    groups,
    schema_defaults,
    validate_schema_config,
)
from helpers.test_site_mode import CaseInsensitiveFileSystemLoader

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = REPO_ROOT / "test_site" / "templates"


def _macro():
    from jinja2 import Environment

    env = Environment(
        loader=CaseInsensitiveFileSystemLoader(str(TEMPLATES)), autoescape=True
    )
    return env.get_template("Pages/_config_schema.html").module.render_config_field


def _field(**overrides):
    field = {
        "id": "demo_id",
        "label": "Demo",
        "kind": "number",
        "value": 3,
        "default": 4,
        "help": "Help text",
        "layout": "grid",
        "min": 1,
        "max": 5,
        "step": 1,
        "options": (),
    }
    field.update(overrides)
    return field


class TestFieldDeclaration:
    def test_the_pilot_cards_declare_every_dom_id_the_collector_reads(self):
        ids = {field.id for field in _PLAYLIST_FIELDS}
        expected = {
            "playlists_genre_min_stars",
            "playlists_order_mode",
            "playlists_max_per_artist",
            "playlists_interleave_artists",
            "playlists_genre_playlists_enabled",
            "playlists_genre_create_threshold",
            "playlists_genre_delete_threshold",
            "playlists_genre_max_tracks",
            "playlists_genre_max_genres",
            "playlists_genre_parent_rollups",
            "playlists_genre_delete_enabled",
            "playlists_genre_name_template",
        }
        assert expected <= ids, sorted(expected - ids)

    def test_a_field_is_declared_once(self):
        keys = [field.key for field in _PLAYLIST_FIELDS]
        assert len(keys) == len(set(keys))

    def test_values_resolve_from_the_live_config(self):
        config = {"playlists": {"genre_playlists_min_stars": 3}}
        fields = {f["id"]: f for f in fields_for_group("global", config)}
        assert fields["playlists_genre_min_stars"]["value"] == 3
        # An absent key falls back to the schema default, not a second constant.
        assert fields["playlists_max_per_artist"]["value"] == 4


class TestDefaults:
    def test_the_shipped_default_exists_for_every_field(self):
        defaults = schema_defaults()["playlists"]
        for field in _PLAYLIST_FIELDS:
            assert field.key in defaults

    def test_the_export_can_now_report_drift_for_the_pilot(self):
        """The route used to call build_config_export with NO defaults, so this
        was always {} — the exact misleading signal in a shared export."""
        config = {"playlists": {"genre_playlists_max_per_artist": 5}}
        changed = build_config_export(
            config, defaults=schema_defaults()
        )["changed_from_default"]
        assert changed == {"playlists.genre_playlists_max_per_artist": 5}

    def test_a_matching_value_is_not_drift(self):
        config = {"playlists": {"genre_playlists_min_stars": 4}}
        changed = build_config_export(
            config, defaults=schema_defaults()
        )["changed_from_default"]
        assert changed == {}


class TestValidation:
    def test_a_valid_section_passes(self):
        assert validate_schema_config({"playlists": {
            "genre_playlists_min_stars": 4,
            "genre_playlists_max_per_artist": 0,
            "playlist_order_mode": "final_score",
            "playlist_interleave_artists": True,
        }}) is None

    def test_an_out_of_range_number_is_refused(self):
        error = validate_schema_config({"playlists": {"genre_playlists_min_stars": 9}})
        assert error and "Minimum Stars" in error and "maximum" in error

    def test_a_non_number_is_refused(self):
        error = validate_schema_config({"playlists": {"genre_playlists_create_threshold": "lots"}})
        assert error and "not a number" in error

    def test_an_unknown_select_value_is_refused(self):
        error = validate_schema_config({"playlists": {"playlist_order_mode": "alphabetical"}})
        assert error and "alphabetical" in error

    def test_the_legacy_prominence_spelling_is_still_accepted(self):
        assert validate_schema_config({"playlists": {"playlist_order_mode": "prominence"}}) is None

    def test_a_non_bool_switch_is_refused(self):
        error = validate_schema_config({"playlists": {"genre_playlists_enabled": "yes"}})
        assert error and "true or false" in error

    def test_a_missing_key_uses_the_default_and_is_valid(self):
        assert validate_schema_config({"playlists": {}}) is None


class TestTheRealPageRendersTheSchema:
    def test_every_migrated_field_reaches_the_rendered_page(self):
        """End-to-end: the page (not just the macro) renders every schema ID.

        This is the guard the surface tests used to provide by finding literal
        markup; once the fields come from the schema, only rendering proves they
        are actually present (and therefore collectable/saveable).
        """
        from tests._test_site_render import build_env

        env = build_env("/config")
        html = env.get_template("Pages/config.html").render(
            needs_setup=False,
            test_site={},
            config={},
            config_raw="",
            cover_main_genres=[],
            cover_main_genre_selected=set(),
            schema_playlists_global=fields_for_group("global", {}),
            schema_playlists_genre_enabled=fields_for_group("genre_enabled", {})[0],
            schema_playlists_genre=fields_for_group("genre", {}),
            schema_playlists={
                group: fields_for_group(group, {}) for group in groups()
            },
            schema_single_detection={
                group: fields_for_group(group, {}, section="single_detection")
                for group in groups("single_detection")
            },
            schema_rating_v2={
                group: fields_for_group(group, {}, section="rating_v2")
                for group in groups("rating_v2")
            },
            schema_features={
                group: fields_for_group(group, {}, section="features")
                for group in groups("features")
            },
            schema_logging={
                group: fields_for_group(group, {}, section="logging")
                for group in groups("logging")
            },
            schema_album_save={
                group: fields_for_group(group, {}, section="album_save")
                for group in groups("album_save")
            },
            schema_maintenance={
                group: fields_for_group(group, {}, section="maintenance")
                for group in groups("maintenance")
            },
            schema_popularity={
                group: fields_for_group(group, {}, section="popularity")
                for group in groups("popularity")
            },
            schema_matching={
                group: fields_for_group(group, {}, section="matching")
                for group in groups("matching")
            },
            schema_queue={
                group: fields_for_group(group, {}, section="queue")
                for group in groups("queue")
            },
            schema_lastfm={
                group: fields_for_group(group, {}, section="lastfm")
                for group in groups("lastfm")
            },
            schema_api_integrations={
                group: fields_for_group(group, {}, section="api_integrations")
                for group in groups("api_integrations")
            },
            schema_navidrome={
                group: fields_for_group(group, {}, section="navidrome")
                for group in groups("navidrome")
            },
            schema_wikidata={
                group: fields_for_group(group, {}, section="wikidata")
                for group in groups("wikidata")
            },
            schema_downloads={
                group: fields_for_group(group, {}, section="downloads")
                for group in groups("downloads")
            },
            schema_tagging={
                group: fields_for_group(group, {}, section="tagging")
                for group in groups("tagging")
            },
            schema_filesystem={
                group: fields_for_group(group, {}, section="filesystem")
                for group in groups("filesystem")
            },
            schema_essentia={
                group: fields_for_group(group, {}, section="essentia")
                for group in groups("essentia")
            },
            schema_metadata_update={
                group: fields_for_group(group, {}, section="metadata_update")
                for group in groups("metadata_update")
            },
            schema_slskd={
                group: fields_for_group(group, {}, section="slskd")
                for group in groups("slskd")
            },
            schema_search={
                group: fields_for_group(group, {}, section="search")
                for group in groups("search")
            },
            schema_watcher={
                group: fields_for_group(group, {}, section="watcher")
                for group in groups("watcher")
            },
            schema_scheduler={
                group: fields_for_group(group, {}, section="scheduler")
                for group in groups("scheduler")
            },
        )
        all_fields = [field for fields in SCHEMA.values() for field in fields]
        missing = [
            field.id for field in all_fields if f'id="{field.id}"' not in html
        ]
        assert not missing, f"rendered page is missing {missing}"


class TestSingleDetectionDefaults:
    """Star Ratings defaults are the GETTERS' defaults, not placeholders."""

    def test_the_schema_matches_the_standout_getter(self):
        from helpers.config_helpers import get_standout_config

        effective = get_standout_config()
        for field in SCHEMA["single_detection"]:
            if field.key in effective:
                assert field.default == effective[field.key], (
                    f"{field.key}: schema {field.default!r} vs getter "
                    f"{effective[field.key]!r}"
                )

    def test_the_confidence_boundaries_are_the_documented_values(self):
        by_key = {f.key: f for f in SCHEMA["single_detection"]}
        assert by_key["zscore_high_threshold"].default == 1.0
        assert by_key["zscore_medium_threshold"].default == 0.6

    def test_the_export_reports_single_detection_drift(self):
        changed = build_config_export(
            {"single_detection": {"zscore_high_threshold": 0.8}},
            defaults=schema_defaults(),
        )["changed_from_default"]
        assert changed == {"single_detection.zscore_high_threshold": 0.8}

    def test_validation_uses_the_same_bounds(self):
        error = validate_schema_config(
            {"single_detection": {"zscore_high_threshold": 9}}
        )
        assert error and "High↔Medium" in error and "maximum" in error

    def test_v1_source_confidence_controls_are_not_offered(self):
        """Rating V2 scores single evidence numerically, not by dropdown."""
        assert fields_for_group("source_confidence", {}, section="features") == []

    def test_v1_star_resync_switches_are_not_offered(self):
        """The page keeps only Preview/Apply V2, Phase 5 and the CSV."""
        assert fields_for_group("star_resync", {}, section="single_detection") == []

    def test_nested_defaults_are_nested(self):
        defaults = schema_defaults()["single_detection"]
        for retired in (
            "album_star_curve", "compilation_ladder",
            "compilation_online_catalogue", "star_resync",
        ):
            assert retired not in defaults, (
                "V1-only settings must not be advertised by the Config schema"
            )
        # A live V2-era key is still declared.
        assert "zscore_high_threshold" in defaults

    def test_nested_value_overrides_the_default(self):
        fields = {
            f["id"]: f
            for f in fields_for_group(
                "sd_confidence",
                {"single_detection": {"zscore_high_threshold": 0.8}},
                section="single_detection",
            )
        }
        assert fields["zscore_high_threshold"]["value"] == 0.8

    def test_nested_validation_uses_the_same_bounds(self):
        error = validate_schema_config(
            {"rating_v2": {"apply": {"write_file_tags": "maybe"}}}
        )
        assert error and "must be true or false" in error

    def test_nested_export_drift_is_dotted(self):
        changed = build_config_export(
            {"rating_v2": {"apply": {"write_file_tags": False}}},
            defaults=schema_defaults(),
        )["changed_from_default"]
        assert changed == {"rating_v2.apply.write_file_tags": False}


class TestTheMacroRenders:
    def test_a_number_keeps_its_value_and_bounds(self):
        html = _macro()(_field())
        assert 'type="number"' in html
        assert 'id="demo_id"' in html
        assert 'value="3"' in html, "the live value must win over the default"
        assert 'min="1"' in html and 'max="5"' in html
        assert "Help text" in html

    def test_a_select_marks_the_current_option(self):
        html = _macro()(_field(
            kind="select", value="stored", default="final_score",
            options=(("final_score", "Final"), ("stored", "Stored")),
        ))
        assert '<select' in html
        assert "selected" in html
        assert 'value="stored"' in html

    def test_a_setting_switch_reflects_its_value(self):
        html = _macro()(_field(kind="bool", layout="setting", value=True))
        assert 'type="checkbox"' in html
        assert "checked" in html


class TestTemplateUsesTheSchema:
    def test_the_playlists_pane_is_a_sibling_of_the_other_tabs(self):
        from bs4 import BeautifulSoup

        text = (
            REPO_ROOT / "test_site/templates/Pages/config.html"
        ).read_text(encoding="utf-8")
        soup = BeautifulSoup(text, "html.parser")
        pane = soup.find(id="tab-playlists")
        assert pane is not None
        assert pane.parent is not None
        assert pane.parent.get("id") == "configTabsContent", (
            "the Playlists pane is nested inside the hidden Stars pane, so its "
            "tab can never reveal it"
        )

    def test_the_page_imports_the_macro_and_loops_the_groups(self):
        text = (
            REPO_ROOT / "test_site/templates/Pages/config.html"
        ).read_text(encoding="utf-8")
        assert "render_config_field" in text
        assert "schema_playlists_global" in text
        assert "schema_playlists_genre" in text
        # The migrated inputs no longer exist as hard-coded markup.
        assert 'id="playlists_genre_min_stars"' not in text
        assert 'id="playlists_genre_create_threshold"' not in text

    def test_one_failing_section_does_not_blank_the_playlists_tab(self, monkeypatch):
        import helpers.config_schema as schema
        from routes.ui_routes import _config_schema_context

        real = schema.fields_for_group

        def _fail_one(group, config, section=None, **kwargs):
            if section == "rating_v2":
                raise RuntimeError("bad rating_v2 declaration")
            return real(group, config, section=section, **kwargs)

        monkeypatch.setattr(schema, "fields_for_group", _fail_one)

        ctx = _config_schema_context({})
        assert ctx["schema_playlists"], "Playlists must not be emptied by another section"
        assert all(
            not fields for fields in ctx["schema_rating_v2"].values()
        ), "the failing section itself may be empty, but it must not blank Playlists"

    def test_the_macro_renders_every_kind(self):
        text = (
            REPO_ROOT / "test_site/templates/Pages/_config_schema.html"
        ).read_text(encoding="utf-8")
        for marker in ("type=\"checkbox\"", "type=\"number\"", "select", "type=\"text\""):
            assert marker in text, f"the macro cannot render {marker}"

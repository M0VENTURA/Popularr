"""Declarative schema for Config-page sections.

⭐ WHY THIS EXISTS

The Config page used to carry the same fact in three places: a hard-coded input
with a ``placeholder``/``value`` default, hand-written help text, and a JS
collector with its own fallback. Those drift — and did (the per-artist cap read
4 in the template, the page collector, and the Python resolver at different
times). This module lets a section declare each setting ONCE and derive:

* the rendered field (label, type, bounds, default, help),
* the shipped default (the config export's ``changed_from_default``),
* server-side validation (bounds and select options).

It is being introduced incrementally: the **Playlists → Global Rules / Genre Top
Tracks** cards are the pilot. Other sections keep their hand-written markup
until they are migrated; ``schema_defaults()`` only covers what is declared here,
so the export's drift list grows as sections move over.

Adding a field: append ``ConfigField`` to ``_PLAYLIST_FIELDS`` with a ``group``
matching its card. Keep the DOM ``id`` stable — the page's JS collector reads it.
"""

from __future__ import annotations

from dataclasses import dataclass, field as dataclass_field
from typing import Any


@dataclass(frozen=True)
class ConfigField:
    key: str
    id: str
    label: str
    kind: str                     # number | bool | text | select
    default: Any
    help: str
    group: str
    section: str = "playlists"
    min: float | None = None
    max: float | None = None
    step: float | None = None
    layout: str = "grid"          # grid | row | setting | grid-switch
    options: tuple[tuple[str, str], ...] = dataclass_field(default_factory=tuple)


_PLAYLIST_FIELDS: tuple[ConfigField, ...] = (
    # ── Global rules (apply to every generated playlist) ──────────────────
    ConfigField(
        key="genre_playlists_min_stars",
        id="playlists_genre_min_stars",
        label="Minimum Stars",
        kind="number",
        default=4,
        min=1, max=5, step=1,
        group="global",
        help="Only tracks rated at least this many stars qualify. Default: <strong>4</strong>",
    ),
    ConfigField(
        key="playlist_order_mode",
        id="playlists_order_mode",
        label="Track Ordering",
        kind="select",
        default="final_score",
        group="global",
        options=(
            ("final_score", "Final score (recommended)"),
            ("popularity", "Global popularity"),
            # Legacy spelling the old page accepted as "global popularity".
            ("prominence", "Global popularity (legacy 'prominence')"),
            ("stored", "Stored score (album-relative)"),
        ),
        help=(
            "<strong>Final score</strong>: 5★ first, then 4★, ranked by the score shown "
            "on the track page. <strong>Global popularity</strong>: raw Last.fm/ListenBrainz "
            "counts. <strong>Stored score</strong>: relative to each track's own album. "
            "Default: <strong>Final score</strong>"
        ),
    ),
    ConfigField(
        key="genre_playlists_max_per_artist",
        id="playlists_max_per_artist",
        label="Max Tracks Per Artist",
        kind="number",
        # One key is shared by the genre charts and the curated lists; the page's
        # shipped default stays 4 so a fresh page-save does NOT silently uncap
        # every curated list. An absent key still lets the genre builder use its
        # own no-cap default.
        default=4,
        min=0, max=500, step=1,
        group="global",
        help=(
            "A <strong>hard quota</strong>: the strongest N tracks from each artist are kept "
            "and the rest dropped. Guest credits count against the lead artist. Set to "
            "<strong>0</strong> for no limit (recommended for long genre charts). "
            "Default: <strong>4</strong>"
        ),
    ),
    ConfigField(
        key="playlist_interleave_artists",
        id="playlists_interleave_artists",
        label="Spread Artists Through The List",
        kind="bool",
        default=True,
        group="global",
        layout="grid-switch",
        help=(
            "Avoids consecutive runs from the same artist. Changes the order only — never "
            "the membership. Default: <strong>on</strong>"
        ),
    ),
    # ── Genre top tracks: the master switch ───────────────────────────────
    ConfigField(
        key="genre_playlists_enabled",
        id="playlists_genre_playlists_enabled",
        label="Create Genre Top-Tracks Playlists",
        kind="bool",
        default=True,
        group="genre_enabled",
        layout="setting",
        help=(
            "Library-wide <code>{Genre} - Top Tracks.m3u</code>, generated once per scan and "
            "refreshed per album when its tracks change."
        ),
    ),
    # ── Genre top tracks: thresholds and rules ────────────────────────────
    ConfigField(
        key="genre_playlists_create_threshold",
        id="playlists_genre_create_threshold",
        label="Create Threshold",
        kind="number",
        default=100,
        min=1, max=5000, step=1,
        group="genre",
        help=(
            "Create/refresh a genre playlist only when it has <strong>at least</strong> this "
            "many qualifying tracks. Default: <strong>100</strong>"
        ),
    ),
    ConfigField(
        key="genre_playlists_delete_threshold",
        id="playlists_genre_delete_threshold",
        label="Delete Threshold",
        kind="number",
        default=80,
        min=1, max=5000, step=1,
        group="genre",
        help=(
            "Delete a genre playlist when it drops below this many qualifying tracks. "
            "Default: <strong>80</strong>"
        ),
    ),
    ConfigField(
        key="genre_playlists_max_tracks",
        id="playlists_genre_max_tracks",
        label="Max Tracks Per Playlist",
        kind="number",
        default=300,
        min=0, max=10000, step=1,
        group="genre",
        help="Cap after ordering. <strong>0</strong> = no cap. Default: <strong>300</strong>",
    ),
    ConfigField(
        key="genre_playlists_max_genres",
        id="playlists_genre_max_genres",
        label="Genres Per Track",
        kind="number",
        default=3,
        min=1, max=10, step=1,
        group="genre",
        help=(
            "How many top weighted genres each track may appear in. Default: <strong>3</strong>"
        ),
    ),
    ConfigField(
        key="genre_playlists_parent_rollups",
        id="playlists_genre_parent_rollups",
        label="Also Build Parent-Genre Playlists",
        kind="bool",
        default=True,
        group="genre",
        layout="setting",
        help=(
            "Each track is added to its <strong>base</strong> genre too, alongside the "
            "specific one: Metalcore is also in Metal, Grunge in Rock, Emo and Ska in Punk. "
            "Leaf playlists are kept; nothing is replaced."
        ),
    ),
    ConfigField(
        key="genre_playlists_delete_enabled",
        id="playlists_genre_delete_enabled",
        label="Delete Genre Playlists Below Threshold",
        kind="bool",
        default=True,
        group="genre",
        layout="setting",
        help=(
            "Removes a genre playlist once its qualifying count drops below the Delete "
            "Threshold (and cleans stale files from name-template changes)."
        ),
    ),
    ConfigField(
        key="genre_playlists_name_template",
        id="playlists_genre_name_template",
        label="Genre Playlist Name Template",
        kind="text",
        default="{genre} - Top Tracks",
        group="genre",
        # Rendered after the two switches below it, as in the hand-written card.
        layout="row",
        help=(
            "Supports the <code>{genre}</code> placeholder. Default: "
            "<strong>{genre} - Top Tracks</strong>"
        ),
    ),
)

#: Every field declared in this module, by section. The export/validation use
#: this; the template asks for one GROUP at a time.
SCHEMA: dict[str, tuple[ConfigField, ...]] = {"playlists": _PLAYLIST_FIELDS}


def _section_block(config: dict[str, Any] | None, section: str) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    block = config.get(section)
    return block if isinstance(block, dict) else {}


def field_value(field: ConfigField, config: dict[str, Any] | None) -> Any:
    return _section_block(config, field.section).get(field.key, field.default)


def _as_field_dict(field: ConfigField, config: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "key": field.key,
        "id": field.id,
        "label": field.label,
        "kind": field.kind,
        "default": field.default,
        "value": field_value(field, config),
        "help": field.help,
        "group": field.group,
        "min": field.min,
        "max": field.max,
        "step": field.step,
        "layout": field.layout,
        "options": field.options,
    }


def fields_for_group(group: str, config: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Rendered field dictionaries (current value resolved) for one card group."""
    return [
        _as_field_dict(field, config)
        for field in _PLAYLIST_FIELDS
        if field.group == group
    ]


def schema_defaults() -> dict[str, Any]:
    """Nested shipped defaults for every declared section.

    Passed to ``build_config_export`` so ``changed_from_default`` can finally
    report drift for the migrated sections instead of always being empty.
    """
    out: dict[str, Any] = {}
    for section, fields in SCHEMA.items():
        block: dict[str, Any] = {}
        for field in fields:
            block[field.key] = field.default
        out[section] = block
    return out


def validate_schema_config(config: dict[str, Any] | None) -> str | None:
    """First schema violation in *config*, or ``None``.

    Only keys PRESENT in the config are checked: an absent key means "use the
    default", which is always valid. Bounds match what the form renders, so a
    hand-edited YAML cannot smuggle in a value the page would refuse.
    """
    for section, fields in SCHEMA.items():
        block = _section_block(config, section)
        for field in fields:
            if field.key not in block:
                continue
            value = block.get(field.key)
            if field.kind == "bool":
                if not isinstance(value, bool):
                    return f"{section}.{field.key} must be true or false"
                continue
            if field.kind == "number":
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    return f"{field.label}: {value!r} is not a number"
                if field.min is not None and number < field.min:
                    return f"{field.label}: {number:g} is below the minimum {field.min:g}"
                if field.max is not None and number > field.max:
                    return f"{field.label}: {number:g} exceeds the maximum {field.max:g}"
                continue
            if field.kind == "select":
                allowed = [option[0] for option in field.options]
                if str(value) not in allowed:
                    return (
                        f"{field.label}: {value!r} is not one of "
                        f"{', '.join(allowed)}"
                    )
                continue
            if field.kind == "text" and value is None:
                return f"{field.label} must not be null"
    return None

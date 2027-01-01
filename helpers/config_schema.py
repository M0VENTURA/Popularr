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
    layout: str = "grid"          # grid | row | row-wide | setting | grid-switch | row-switch | bare | bare-switch
    options: tuple[tuple[str, str], ...] = dataclass_field(default_factory=tuple)
    #: Extra CSS classes and a form ``name`` for controls the page JS binds by
    #: selector rather than id (the Features card's ``.feature-field`` inputs).
    css_class: str = ""
    name: str = ""
    #: Top-level key consulted when the dotted key is absent. ``log_level`` used
    #: to live at the root; saves write ``logging.level`` now, but existing
    #: config files still carry the old spelling.
    fallback: str = ""
    #: Inline handler for controls that drive another panel (Essentia's genre
    #: settings). Kept as an attribute so the behaviour is not lost in migration.
    onchange: str = ""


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
        default="stars_v2",
        group="global",
        options=(
            ("stars_v2", "Stars, then V2 adjusted score (recommended)"),
            ("final_score", "Final score (V1 score)"),
            ("popularity", "Global popularity"),
            # Legacy spelling the old page accepted as "global popularity".
            ("prominence", "Global popularity (legacy 'prominence')"),
            ("stored", "Stored score (album-relative)"),
        ),
        help=(
            "<strong>Stars, then V2 adjusted score</strong>: 5★ first, then within each "
            "star tier by the age-adjusted catalogue score Rating V2 computed. "
            "<strong>Final score</strong> is the retired V1 score (star tier, then the "
            "V1 blended value) and is kept only for configs that still name it. "
            "<strong>Global popularity</strong>: raw Last.fm/ListenBrainz counts. "
            "<strong>Stored score</strong>: relative to each track's own album. "
            "Default: <strong>Stars, then V2 adjusted score</strong>"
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

#: The rest of the Playlists tab. Groups map to one card (or a card + its
#: dependent subgroup); the route exposes them as ``schema_playlists[group]``.
_PLAYLIST_FIELDS = _PLAYLIST_FIELDS + (
    # ── Weekly shuffle ───────────────────────────────────────────────────
    ConfigField(
        key="weekly_shuffle_enabled", id="playlists_weekly_shuffle",
        label="Shuffle The Order Weekly", kind="bool", default=True,
        group="shuffle_master", layout="setting",
        help="Reorders each generated playlist <strong>once per ISO week</strong>, after "
             "ranking and the cap, so the SAME tracks are kept and only their order changes. "
             "This is the master switch.",
    ),
    ConfigField(
        key="weekly_shuffle_genre_top_tracks", id="playlists_shuffle_genre",
        label="Shuffle Top Tracks Playlists", kind="bool", default=True,
        group="shuffle", layout="setting",
        help="Genre charts rotate so a chart does not look stale when nothing about the "
             "music changed.",
    ),
    ConfigField(
        key="weekly_shuffle_new_music", id="playlists_shuffle_new_music",
        label="Shuffle New Music", kind="bool", default=True,
        group="shuffle", layout="setting",
        help="The New Music discovery feed rotates so recent arrivals do not always sit in "
             "the same sequence.",
    ),
    ConfigField(
        key="weekly_shuffle_essential", id="playlists_shuffle_essential",
        label="Shuffle Essential Artist Collections", kind="bool", default=False,
        group="shuffle", layout="setting",
        help="An Essential collection is a ranked best-of for one artist, so shuffling "
             "throws that ranking away. Off by default.",
    ),
    # ── Christmas ────────────────────────────────────────────────────────
    ConfigField(
        key="exclude_christmas_from_playlists", id="playlists_exclude_christmas",
        label="Exclude Christmas From Playlists", kind="bool", default=True,
        group="christmas_master", layout="setting",
        help="Keeps Christmas music out of every generated playlist <strong>except</strong> "
             "those whose name contains the marker below. A track counts as Christmas when "
             "its title, album or genres say so (<code>Holiday</code>, <code>Xmas</code>, "
             "<code>Noel</code>…).",
    ),
    ConfigField(
        key="christmas_playlist_marker", id="playlists_christmas_marker",
        label="Christmas Playlist Marker", kind="text", default="christmas",
        group="christmas", layout="grid",
        help="A playlist whose <em>name</em> contains this text may hold Christmas tracks. "
             "Default: <strong>christmas</strong>",
    ),
    # ── Essential artist collections ─────────────────────────────────────
    ConfigField(
        key="essential_playlists_enabled", id="playlists_essential_enabled",
        label="Create Essential Playlists During Scans", kind="bool", default=True,
        group="essential_master", layout="setting",
        help="Per-artist highlight playlists written into the Playlists folder during "
             "popularity scans.",
    ),
    ConfigField(
        key="essential_max_tracks", id="playlists_essential_max_tracks",
        label="Essential Playlist Max Tracks", kind="number", default=50,
        min=1, max=500, step=1, group="essential",
        help="Cap on tracks in each artist's Essential Collection, applied after ordering. "
             "Default: <strong>50</strong>",
    ),
    ConfigField(
        key="essential_name_template", id="playlists_essential_name_template",
        label="Essential Playlist Name Template", kind="text",
        default="{artist} - Essential Collection", group="essential",
        help="Supports the <code>{artist}</code> placeholder. Default: "
             "<strong>{artist} - Essential Collection</strong>",
    ),
    ConfigField(
        key="essential_include_featured", id="playlists_essential_include_featured",
        label="Include Featured Appearances", kind="bool", default=True,
        group="essential", layout="setting",
        help="A 4★/5★ track like \"Powerwolf feat. Unleash The Archers\" also lands on "
             "Unleash The Archers' Essential Collection.",
    ),
    # ── Essential vocalist collections ───────────────────────────────────
    ConfigField(
        key="essential_vocalists_enabled", id="playlists_essential_vocalists_enabled",
        label="Create Essential Vocalist Collections", kind="bool", default=True,
        group="vocalists_master", layout="setting",
        help="Cross-project best-ofs for a vocalist: their own releases plus guest "
             "appearances (e.g. \"Melissa Bonny - Essential Vocalist Collection\").",
    ),
    ConfigField(
        key="essential_vocalists_max_tracks", id="playlists_essential_vocalists_max_tracks",
        label="Vocalist Playlist Max Tracks", kind="number", default=50,
        min=1, max=500, step=1, group="vocalists",
        help="Cap on tracks in each vocalist's collection, applied after ordering and "
             "spreading. Default: <strong>50</strong>",
    ),
    ConfigField(
        key="essential_vocalists_name_template", id="playlists_essential_vocalists_name_template",
        label="Vocalist Collection Name Template", kind="text",
        default="{artist} - Essential Vocalist Collection", group="vocalists",
        help="Supports the <code>{artist}</code> placeholder. Default: "
             "<strong>{artist} - Essential Vocalist Collection</strong>",
    ),
    ConfigField(
        key="essential_vocalists_include_featured",
        id="playlists_essential_vocalists_include_featured",
        label="Vocalist: Include Guest Appearances", kind="bool", default=True,
        group="vocalists", layout="setting",
        help="Include 4★/5★ tracks where the vocalist is a featured guest on another "
             "artist's release.",
    ),
    ConfigField(
        key="essential_vocalists_min_tracks",
        id="playlists_essential_vocalists_min_tracks",
        label="Min Qualifying Tracks", kind="number", default=15,
        min=1, max=500, step=1, group="vocalists_advanced",
        help="Minimum qualifying tracks for a vocalist collection.",
    ),
    ConfigField(
        key="essential_vocalists_min_release_groups",
        id="playlists_essential_vocalists_min_release_groups",
        label="Min Release Groups", kind="number", default=4,
        min=1, max=100, step=1, group="vocalists_advanced",
        help="Minimum distinct release groups.",
    ),
    ConfigField(
        key="essential_vocalists_min_projects_with_five",
        id="playlists_essential_vocalists_min_projects_with_five",
        label="Projects With N Tracks", kind="number", default=2,
        min=1, max=20, step=1, group="vocalists_advanced",
        help="How many projects must carry at least the per-project track count.",
    ),
    ConfigField(
        key="essential_vocalists_min_project_tracks",
        id="playlists_essential_vocalists_min_project_tracks",
        label="Tracks Per Project", kind="number", default=5,
        min=1, max=100, step=1, group="vocalists_advanced",
        help="Tracks needed in a project to count toward the rule above.",
    ),
    ConfigField(
        key="essential_vocalists_min_projects",
        id="playlists_essential_vocalists_min_projects",
        label="Min Projects (alternative)", kind="number", default=3,
        min=1, max=20, step=1, group="vocalists_advanced",
        help="Alternative project-count threshold.",
    ),
    ConfigField(
        key="essential_vocalists_min_outside_dominant",
        id="playlists_essential_vocalists_min_outside_dominant",
        label="Min Tracks Outside Dominant Project", kind="number", default=5,
        min=1, max=500, step=1, group="vocalists_advanced",
        help="Tracks required outside the vocalist's biggest project.",
    ),
    ConfigField(
        key="essential_vocalists_min_outside_ratio",
        id="playlists_essential_vocalists_min_outside_ratio",
        label="Min Share Outside Dominant Project", kind="number", default=0.25,
        min=0, max=1, step=0.01, group="vocalists_advanced",
        help="Share of the collection that must come from other projects (0–1).",
    ),
    # ── Library playlists ────────────────────────────────────────────────
    ConfigField(
        key="new_music_playlist_enabled", id="playlists_new_music_enabled",
        label="New Music", kind="bool", default=True,
        group="new_music_master", layout="setting",
        help="The most recently added 4★/5★ tracks, newest first — a rolling discovery "
             "feed. Created once 25 tracks qualify; fixed cap of 100.",
    ),
    ConfigField(
        key="new_releases_playlist_enabled", id="playlists_new_releases_enabled",
        label="New Releases", kind="bool", default=False,
        group="new_releases_master", layout="setting",
        help="4★/5★ tracks released in the current or previous calendar year (distinct "
             "from New Music, which tracks recently imported files).",
    ),
    ConfigField(
        key="new_releases_playlist_name", id="playlists_new_releases_name",
        label="Playlist Name", kind="text", default="New Releases",
        group="new_releases", help="Name of the generated playlist.",
    ),
    ConfigField(
        key="new_releases_max_tracks", id="playlists_new_releases_max_tracks",
        label="Max Tracks", kind="number", default=100,
        min=10, max=5000, step=1, group="new_releases",
        help="Default: <strong>100</strong>",
    ),
    ConfigField(
        key="hit_singles_playlist_enabled", id="playlists_hit_singles_enabled",
        label="Hit Singles", kind="bool", default=True,
        group="hit_singles_master", layout="setting",
        help="Verified 4★/5★ singles across the collection, deduplicated to studio "
             "recordings and spread across artists.",
    ),
    ConfigField(
        key="hit_singles_playlist_name", id="playlists_hit_singles_name",
        label="Playlist Name", kind="text", default="Hit Singles",
        group="hit_singles", help="Name of the generated playlist.",
    ),
    ConfigField(
        key="hit_singles_max_tracks", id="playlists_hit_singles_max_tracks",
        label="Max Tracks", kind="number", default=250,
        min=10, max=5000, step=1, group="hit_singles",
        help="Default: <strong>250</strong>",
    ),
    ConfigField(
        key="hidden_gems_playlist_enabled", id="playlists_hidden_gems_enabled",
        label="Hidden Gems &amp; Deep Cuts", kind="bool", default=False,
        group="hidden_gems_master", layout="setting",
        help="4★/5★ studio album tracks that were never released as singles.",
    ),
    ConfigField(
        key="hidden_gems_playlist_name", id="playlists_hidden_gems_name",
        label="Playlist Name", kind="text", default="Hidden Gems",
        group="hidden_gems", help="Name of the generated playlist.",
    ),
    ConfigField(
        key="hidden_gems_max_tracks", id="playlists_hidden_gems_max_tracks",
        label="Max Tracks", kind="number", default=200,
        min=10, max=5000, step=1, group="hidden_gems",
        help="Default: <strong>200</strong>",
    ),
    ConfigField(
        key="decade_playlists_enabled", id="playlists_decade_enabled",
        label="Decades", kind="bool", default=True,
        group="decade_master", layout="setting",
        help="Top tracks grouped by original release year (e.g. "
             "<code>1980s - Top Tracks</code>), spread across artists.",
    ),
    ConfigField(
        key="decade_playlists_name_template", id="playlists_decade_name_template",
        label="Name Template", kind="text", default="{decade}s - Top Tracks",
        group="decade",
        help="Supports <code>{decade}</code>. Default: "
             "<strong>{decade}s - Top Tracks</strong>",
    ),
    ConfigField(
        key="decade_playlists_min_tracks", id="playlists_decade_min_tracks",
        label="Min Tracks", kind="number", default=50,
        min=5, max=1000, step=1, group="decade",
        help="Default: <strong>50</strong>",
    ),
    ConfigField(
        key="decade_playlists_max_tracks", id="playlists_decade_max_tracks",
        label="Max Tracks", kind="number", default=200,
        min=10, max=5000, step=1, group="decade",
        help="Default: <strong>200</strong>",
    ),
    ConfigField(
        key="acoustic_playlist_enabled", id="playlists_acoustic_enabled",
        label="Acoustic &amp; Unplugged", kind="bool", default=False,
        group="acoustic_master", layout="setting",
        help="4★/5★ acoustic, unplugged and stripped-back recordings.",
    ),
    ConfigField(
        key="acoustic_playlist_name", id="playlists_acoustic_name",
        label="Playlist Name", kind="text", default="Acoustic Essentials",
        group="acoustic", help="Name of the generated playlist.",
    ),
    ConfigField(
        key="acoustic_max_tracks", id="playlists_acoustic_max_tracks",
        label="Max Tracks", kind="number", default=150,
        min=10, max=5000, step=1, group="acoustic",
        help="Default: <strong>150</strong>",
    ),
    ConfigField(
        key="high_energy_playlist_enabled", id="playlists_high_energy_enabled",
        label="High Energy &amp; Upbeat", kind="bool", default=False,
        group="high_energy_master", layout="setting",
        help="4★/5★ tracks selected by high danceability &amp; BPM "
             "(<code>danceability &gt;= 0.65</code> and <code>bpm &gt;= 115</code>; fixed "
             "thresholds) or energetic/upbeat mood and genre tags.",
    ),
    ConfigField(
        key="high_energy_playlist_name", id="playlists_high_energy_name",
        label="Playlist Name", kind="text", default="High Energy & Upbeat",
        group="high_energy", help="Name of the generated playlist.",
    ),
    ConfigField(
        key="high_energy_max_tracks", id="playlists_high_energy_max_tracks",
        label="Max Tracks", kind="number", default=200,
        min=10, max=5000, step=1, group="high_energy",
        help="Default: <strong>200</strong>",
    ),
    ConfigField(
        key="mood_playlists_enabled", id="playlists_mood_enabled",
        label="Mood Mixes", kind="bool", default=False,
        group="mood_master", layout="setting",
        help="<code>{Mood} - Mix</code> playlists grouped by Essentia / mood tags, built "
             "whenever a mood reaches the minimum track count.",
    ),
    ConfigField(
        key="mood_playlists_name_template", id="playlists_mood_name_template",
        label="Name Template", kind="text", default="{mood} - Mix",
        group="mood",
        help="Supports <code>{mood}</code>. Default: <strong>{mood} - Mix</strong>",
    ),
    ConfigField(
        key="mood_playlists_min_tracks", id="playlists_mood_min_tracks",
        label="Min Tracks", kind="number", default=40,
        min=5, max=1000, step=1, group="mood",
        help="Default: <strong>40</strong>",
    ),
    ConfigField(
        key="mood_playlists_max_tracks", id="playlists_mood_max_tracks",
        label="Max Tracks", kind="number", default=150,
        min=10, max=5000, step=1, group="mood",
        help="Default: <strong>150</strong>",
    ),
    # ── Covers ───────────────────────────────────────────────────────────
    ConfigField(
        key="covers_playlist_enabled", id="playlists_covers_enabled",
        label="Create Great Covers Playlist", kind="bool", default=False,
        group="covers_master", layout="setting",
        help="4★–5★ tracks identified by cover detection, ranked by global popularity.",
    ),
    ConfigField(
        key="covers_playlist_name", id="playlists_covers_name",
        label="Playlist Name", kind="text", default="Great Covers",
        group="covers", help="Name of the library-wide covers playlist.",
    ),
    ConfigField(
        key="covers_max_tracks", id="playlists_covers_max_tracks",
        label="Max Tracks", kind="number", default=150,
        min=10, max=5000, step=1, group="covers",
        help="Default: <strong>150</strong>",
    ),
    ConfigField(
        key="covers_min_stars", id="playlists_covers_min_stars",
        label="Minimum Stars", kind="number", default=4,
        min=0, max=5, step=1, group="covers",
        help="A cover must reach this rating to be considered. <strong>0</strong> disables "
             "the floor. Default: <strong>4</strong>",
    ),
    ConfigField(
        key="covers_genre_playlists_enabled", id="playlists_covers_genre_enabled",
        label="Split Great Covers by Main Genre", kind="bool", default=False,
        group="covers_genre_master", layout="setting",
        help="One playlist per <strong>main genre</strong> (Rock, Pop, Punk, Metal…). "
             "Subgenres fold into their family, so <code>Nu Metal</code> lands in Metal.",
    ),
    ConfigField(
        key="covers_genre_playlists_name_template",
        id="playlists_covers_genre_name_template",
        label="Name Template", kind="text", default="{genre} - Great Covers",
        group="covers_genre",
        help="Supports <code>{genre}</code>. Default: "
             "<strong>{genre} - Great Covers</strong>",
    ),
    ConfigField(
        key="covers_genre_playlists_min_tracks",
        id="playlists_covers_genre_min_tracks",
        label="Min Tracks", kind="number", default=12,
        min=1, max=5000, step=1, group="covers_genre",
        help="Below this the genre playlist is removed. Default: <strong>12</strong>",
    ),
    ConfigField(
        key="covers_genre_playlists_max_tracks",
        id="playlists_covers_genre_max_tracks",
        label="Max Tracks", kind="number", default=100,
        min=10, max=5000, step=1, group="covers_genre",
        help="Default: <strong>100</strong>",
    ),
    # ── Per-user favourites ──────────────────────────────────────────────
    ConfigField(
        key="favourite_playlists_enabled", id="playlists_favourite_enabled",
        label="Favourite Playlists", kind="bool", default=True,
        group="favourites_master", layout="setting",
        help="Build a <strong>Favourite Artists</strong> and a <strong>Favourite Albums</strong> "
             "playlist for each Navidrome user, from that user's own stars.",
    ),
    ConfigField(
        key="favourite_min_stars", id="playlists_favourite_min_stars",
        label="Minimum Stars", kind="number", default=4,
        min=1, max=5, step=1, group="favourites",
        help="Default: <strong>4</strong>",
    ),
    ConfigField(
        key="favourite_artists_name", id="playlists_favourite_artists_name",
        label="Artists Playlist Name", kind="text", default="Favourite Artists",
        group="favourites", help="Name of the per-user artists playlist.",
    ),
    ConfigField(
        key="favourite_albums_name", id="playlists_favourite_albums_name",
        label="Albums Playlist Name", kind="text", default="Favourite Albums",
        group="favourites", help="Name of the per-user albums playlist.",
    ),
    ConfigField(
        key="sync_favourites_from_navidrome", id="playlists_favourite_sync",
        label="Sync Favourites At Scan End", kind="bool", default=False,
        group="favourites", layout="grid-switch",
        help="Pull each user's stars from Navidrome before building. Off = use locally "
             "stored stars only. Default: <strong>off</strong>",
    ),
    # ── AI artwork ───────────────────────────────────────────────────────
    ConfigField(
        key="genre_playlist_ai_cover_enabled", id="playlists_genre_ai_cover_enabled",
        label="AI Genre Covers", kind="bool", default=True,
        group="ai_master", layout="setting",
        help="Generate AI cover artwork for each <strong>Top Genre</strong> playlist (needs "
             "the Gemini key on the Integrations tab). Artist / Essential playlists are "
             "unaffected.",
    ),
    ConfigField(
        key="genre_playlist_ai_cover_regenerate",
        id="playlists_genre_ai_cover_regenerate",
        label="Regenerate AI Covers", kind="bool", default=False,
        group="ai", layout="setting",
        help="Replace covers already generated with the same prompt. Leave off to generate "
             "each cover once.",
    ),
    ConfigField(
        key="genre_playlist_ai_cover_prompt", id="playlists_genre_ai_cover_prompt",
        label="AI Cover Prompt", kind="textarea", default="",
        group="ai", layout="row",
        help="Prompt sent to the image model. <strong>{genre}</strong> is replaced with the "
             "genre name. Blank uses the built-in prompt.",
    ),
)


#: Star Ratings → Single Detection. The template placeholders had drifted from
#: the code (the large-catalogue threshold and percentile variants in
#: particular), so the defaults below are the GETTERS' defaults.
_SINGLE_DETECTION_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="zscore_high_threshold", id="zscore_high_threshold",
        label="High↔Medium Confidence Boundary", kind="number", default=1.0,
        min=0.1, max=3.0, step=0.1, group="sd_confidence", section="single_detection",
        layout="row",
        help="Album z-score at/above which a track is a <strong>high</strong>-confidence "
             "single. Default: <strong>1.0</strong>",
    ),
    ConfigField(
        key="zscore_medium_threshold", id="zscore_medium_threshold",
        label="Medium↔Low Confidence Boundary", kind="number", default=0.6,
        min=0.1, max=3.0, step=0.1, group="sd_confidence", section="single_detection",
        layout="row",
        help="Album z-score at/above which a track is a <strong>medium</strong>-confidence "
             "single. Default: <strong>0.6</strong>",
    ),
    ConfigField(
        key="star_epsilon_score_points", id="star_epsilon_score_points",
        label="Star Tier Epsilon Buffer (score pts)", kind="number", default=0.5,
        min=0, max=2, step=0.05, group="sd_confidence", section="single_detection",
        layout="row",
        help="Tracks within this many final score points of the next star tier's boundary "
             "share the higher tier, preventing single-scrobble boundary splits. "
             "Default: <strong>0.5</strong>",
    ),
    ConfigField(
        key="artist_top_percentile", id="sd_artist_pct",
        label="Artist Top %", kind="number", default=0.10,
        min=0.01, max=1, step=0.01, group="sd_standout", section="single_detection",
        layout="row",
        help="Fraction of the artist's catalogue considered \"top\" for popularity "
             "marking. Tracks here earn 5★ without a single-detection source. "
             "Default: <strong>0.10</strong>",
    ),
    ConfigField(
        key="artist_top_percentile_large", id="sd_artist_pct_large",
        label="Large-Catalogue Top %", kind="number", default=0.25,
        min=0.01, max=1, step=0.01, group="sd_standout", section="single_detection",
        layout="row",
        help="Top band for artists with MORE than the Large-Catalogue Threshold of scored "
             "tracks. Default: <strong>0.25</strong>",
    ),
    ConfigField(
        key="artist_catalog_large_threshold", id="sd_artist_pct_large_threshold",
        label="Large-Catalogue Threshold", kind="number", default=30,
        min=2, max=1000, step=1, group="sd_standout", section="single_detection",
        layout="row",
        help="Artists with MORE than this many scored tracks use the Large-Catalogue Top %; "
             "artists at or below it use the Artist Top %. Default: <strong>30</strong>",
    ),
    ConfigField(
        key="artist_medium_bump_percentile", id="sd_artist_medium_pct",
        label="Medium-Bump Top %", kind="number", default=0.20,
        min=0.01, max=1, step=0.01, group="sd_standout", section="single_detection",
        layout="row",
        help="Widened marking band (default <strong>0.20</strong>): a track here with a "
             "MEDIUM-confidence single source is bumped to HIGH → 5★. Popularity alone "
             "below the top band never marks.",
    ),
    ConfigField(
        key="artist_top_percentile_force_5_star", id="sd_force_5star_pct",
        label="Force 5★ Top % (raw listens)", kind="number", default=0.03,
        min=0, max=1, step=0.01, group="sd_standout", section="single_detection",
        layout="row",
        help="Failsafe vs within-album normalization: a track in the artist's absolute "
             "top-% by raw Last.fm listeners is forced to 5★, bypassing album_z gating. "
             "Default: <strong>0.03</strong> (top 3%). <code>0</code> disables.",
    ),
    ConfigField(
        key="artist_top_percentile_force_4_star", id="sd_force_4star_pct",
        label="Force 4★ Top % (raw listens)", kind="number", default=0.10,
        min=0, max=1, step=0.01, group="sd_standout", section="single_detection",
        layout="row",
        help="A track in the artist's absolute top-% by raw listeners is forced to at "
             "least 4★. Default: <strong>0.10</strong> (top 10%). <code>0</code> disables.",
    ),
)


#: Star Ratings → the remaining scoring cards. Dotted keys resolve one level
#: deep (``star_resync.write_file_tags``), so an existing config file needs no
#: restructuring.
_SINGLE_DETECTION_FIELDS = _SINGLE_DETECTION_FIELDS + (
    # ── 3 · Score adjustments ────────────────────────────────────────────
    ConfigField(
        key="single_boost", id="single_boost", label="Single Boost Multiplier",
        kind="number", default=1.15, min=1.0, max=2.0, step=0.01,
        group="score_adjustments", section="single_detection", layout="row",
        help="Score multiplier applied to confirmed singles. Default: <strong>1.15</strong>",
    ),
    ConfigField(
        key="metadata_score_floor", id="metadata_score_floor",
        label="Metadata Score Floor", kind="number", default=5.0,
        min=0, max=20, step=0.5, group="score_adjustments",
        section="single_detection", layout="row",
        help="Minimum score for tracks with a confirmed MusicBrainz ID. "
             "Default: <strong>5.0</strong>",
    ),
    ConfigField(
        key="live_weight_penalty", id="live_weight_penalty",
        label="Live Weight Penalty", kind="number", default=0.5,
        min=0, max=1, step=0.05, group="score_adjustments",
        section="single_detection", layout="row",
        help="Fraction applied to the Last.fm weight for live tracks. Default: "
             "<strong>0.5</strong> (50% reduction)",
    ),
    ConfigField(
        key="instrumental_weight_penalty", id="instrumental_weight_penalty",
        label="Instrumental Weight Penalty", kind="number", default=0.8,
        min=0, max=1, step=0.05, group="score_adjustments",
        section="single_detection", layout="row",
        help="Fraction applied to the Last.fm weight for instrumental versions — "
             "suppresses their z-score so a massive instrumental doesn't bury the vocal "
             "tracks. Default: <strong>0.8</strong> (20% reduction)",
    ),
    ConfigField(
        key="live_4star_requires_single", id="live_4star_requires_single",
        label="Live 4★ Requires Single", kind="bool", default=True,
        group="score_adjustments", section="single_detection", layout="row-switch",
        help="Live / acoustic / unplugged / demo tracks may only reach <strong>4★</strong> "
             "when they are marked as a single (high/medium confidence). A non-single live "
             "track is capped at <strong>3★</strong>. Turn OFF to let live tracks reach 4★ "
             "on album popularity alone. Default: <strong>ON</strong>",
    ),
    ConfigField(
        key="single_organic_floor_score", id="single_organic_floor_score",
        label="Organic Floor Score", kind="number", default=45.0,
        min=0, max=100, step=0.5, group="score_adjustments",
        section="single_detection", layout="row",
        help="Minimum popularity score a confirmed single needs before it can earn 5★ / "
             "the 4★ Single Floor (a metadata-tagged single with almost no audience must "
             "not leapfrog popular album tracks). Default: <strong>45.0</strong>",
    ),
    ConfigField(
        key="single_organic_floor_listeners", id="single_organic_floor_listeners",
        label="Organic Floor Listeners", kind="number", default=1000,
        min=0, step=50, group="score_adjustments",
        section="single_detection", layout="row",
        help="Last.fm listener alternative to the organic floor score — a confirmed "
             "single at or above this many listeners also qualifies. "
             "Default: <strong>1000</strong>",
    ),
    # ⚠️ STAR RESYNC SWITCHES REMOVED FROM THE PAGE — Rating V2 is the only
    # rating path, and its write behaviour is configured under
    # ``rating_v2.apply`` (§13). ``single_detection.star_resync.*`` keys are
    # still READ by ``resync_star_ratings`` as a fallback default, so they remain
    # valid config; declaring them here only to render dead switches invited
    # people to toggle something no rating path consults first.
    # ── Compilation absolute ladder ──────────────────────────────────────
    ConfigField(
        key="compilation_ladder.enabled", id="compilation_ladder_enabled",
        label="Enable Absolute Ladder", kind="bool", default=False,
        group="compilation_ladder", section="single_detection", layout="row-switch",
        help="Default: <strong>Disabled</strong>",
    ),
    ConfigField(
        key="compilation_ladder.catalogue_is_cap_only",
        id="compilation_ladder_catalogue_is_cap_only",
        label="Catalogue Can Only Cap", kind="bool", default=True,
        group="compilation_ladder", section="single_detection", layout="row-switch",
        help="Default: <strong>On</strong>",
    ),
    ConfigField(
        key="compilation_ladder.five_star_listeners",
        id="compilation_ladder_five_star_listeners",
        label="5★ Min Listeners", kind="number", default=900000,
        min=0, step=1000, group="compilation_ladder",
        section="single_detection", layout="row",
        help="Default: <strong>900000</strong>",
    ),
    ConfigField(
        key="compilation_ladder.four_star_listeners",
        id="compilation_ladder_four_star_listeners",
        label="4★ Min Listeners", kind="number", default=120000,
        min=0, step=1000, group="compilation_ladder",
        section="single_detection", layout="row",
        help="Default: <strong>120000</strong>",
    ),
    ConfigField(
        key="compilation_ladder.three_star_listeners",
        id="compilation_ladder_three_star_listeners",
        label="3★ Min Listeners", kind="number", default=15000,
        min=0, step=1000, group="compilation_ladder",
        section="single_detection", layout="row",
        help="Default: <strong>15000</strong>",
    ),
    ConfigField(
        key="compilation_ladder.two_star_listeners",
        id="compilation_ladder_two_star_listeners",
        label="2★ Min Listeners", kind="number", default=2000,
        min=0, step=100, group="compilation_ladder",
        section="single_detection", layout="row",
        help="Default: <strong>2000</strong>",
    ),
    # ── Album star curve ─────────────────────────────────────────────────
    ConfigField(
        key="album_star_curve.enabled", id="album_star_curve_enabled",
        label="Enable Album Curve", kind="bool", default=False,
        group="album_star_curve", section="single_detection", layout="row-switch",
        help="Default: <strong>Disabled</strong>",
    ),
    ConfigField(
        key="album_star_curve.curve_5star_percentile",
        id="album_star_curve_curve_5star_percentile",
        label="5★ Album Percentile", kind="number", default=0.85,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Top <strong>15%</strong> of the album. Default: <strong>0.85</strong>",
    ),
    ConfigField(
        key="album_star_curve.curve_4star_percentile",
        id="album_star_curve_curve_4star_percentile",
        label="4★ Album Percentile", kind="number", default=0.65,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Default: <strong>0.65</strong>",
    ),
    ConfigField(
        key="album_star_curve.curve_3star_percentile",
        id="album_star_curve_curve_3star_percentile",
        label="3★ Album Percentile", kind="number", default=0.35,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Default: <strong>0.35</strong>",
    ),
    ConfigField(
        key="album_star_curve.curve_2star_percentile",
        id="album_star_curve_curve_2star_percentile",
        label="2★ Album Percentile", kind="number", default=0.12,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Below this is 1★, so every album has a bottom tier. "
             "Default: <strong>0.12</strong>",
    ),
    ConfigField(
        key="album_star_curve.catalogue_cap_5star",
        id="album_star_curve_catalogue_cap_5star",
        label="5★ Artist Catalogue Percentile", kind="number", default=0.85,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="A 5★ must also sit in the artist's top <strong>15%</strong> overall. "
             "<strong>0</strong> disables. Default: <strong>0.85</strong>",
    ),
    ConfigField(
        key="album_star_curve.catalogue_cap_4star",
        id="album_star_curve_catalogue_cap_4star",
        label="4★ Artist Catalogue Percentile", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Default: <strong>0.60</strong>",
    ),
    ConfigField(
        key="album_star_curve.catalogue_cap_3star",
        id="album_star_curve_catalogue_cap_3star",
        label="3★ Artist Catalogue Percentile", kind="number", default=0.30,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Default: <strong>0.30</strong>",
    ),
    ConfigField(
        key="album_star_curve.catalogue_cap_2star",
        id="album_star_curve_catalogue_cap_2star",
        label="2★ Artist Catalogue Percentile", kind="number", default=0.10,
        min=0, max=1, step=0.01, group="album_star_curve",
        section="single_detection", layout="row",
        help="Default: <strong>0.10</strong>",
    ),
    ConfigField(
        key="album_star_curve.five_star_min_listeners",
        id="album_star_curve_five_star_min_listeners",
        label="5★ Min Last.fm Listeners", kind="number", default=0,
        min=0, step=1000, group="album_star_curve",
        section="single_detection", layout="row",
        help="Absolute reach a 5★ must also clear. <strong>0</strong> disables. "
             "Default: <strong>0</strong>",
    ),
    ConfigField(
        key="album_star_curve.min_album_tracks",
        id="album_star_curve_min_album_tracks",
        label="Min Album Tracks", kind="number", default=3,
        min=1, step=1, group="album_star_curve",
        section="single_detection", layout="row",
        help="Albums smaller than this keep the z-score bands. "
             "Default: <strong>3</strong>",
    ),
)


_SINGLE_DETECTION_FIELDS = _SINGLE_DETECTION_FIELDS + (
    # ── 2b · Compilation online catalogue ────────────────────────────────
    ConfigField(
        key="compilation_online_catalogue.enabled",
        id="compilation_online_catalogue_enabled",
        label="Enabled", kind="bool", default=True,
        group="compilation_online", section="single_detection",
        layout="row-switch",
        help="Default: <strong>On</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.min_local_catalogue",
        id="compilation_online_min_local_catalogue",
        label="Min Local Catalogue", kind="number", default=5,
        min=0, max=100, step=1, group="compilation_online",
        section="single_detection", layout="row",
        help="Owned songs needed before the local catalogue is trusted instead. "
             "Default: <strong>5</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.min_catalogue_size",
        id="compilation_online_min_catalogue_size",
        label="Min Online Catalogue Size", kind="number", default=5,
        min=1, max=200, step=1, group="compilation_online",
        section="single_detection", layout="row",
        help="Artist songs needed online to rank meaningfully. Default: <strong>5</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.rank_percentile_5star",
        id="compilation_online_rank_percentile_5star",
        label="5★ Rank Percentile", kind="number", default=0.02,
        min=0, max=1, step=0.01, group="compilation_online",
        section="single_detection", layout="row",
        help="Top 2% of the artist's catalogue. Default: <strong>0.02</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.rank_percentile_4star",
        id="compilation_online_rank_percentile_4star",
        label="4★ Rank Percentile", kind="number", default=0.10,
        min=0, max=1, step=0.01, group="compilation_online",
        section="single_detection", layout="row",
        help="Top 10%. Default: <strong>0.10</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.rank_percentile_3star",
        id="compilation_online_rank_percentile_3star",
        label="3★ Rank Percentile", kind="number", default=0.35,
        min=0, max=1, step=0.01, group="compilation_online",
        section="single_detection", layout="row",
        help="Top 35%. Default: <strong>0.35</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.rank_percentile_2star",
        id="compilation_online_rank_percentile_2star",
        label="2★ Rank Percentile", kind="number", default=0.65,
        min=0, max=1, step=0.01, group="compilation_online",
        section="single_detection", layout="row",
        help="Top 65%. Below this is 1★. Default: <strong>0.65</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.top_tier_min_score",
        id="compilation_online_top_tier_min_score",
        label="5★ Min Score", kind="number", default=55,
        min=0, max=100, step=0.1, group="compilation_online",
        section="single_detection", layout="row",
        help="A compilation's 5★ must also clear this score (or the listener bar). "
             "Stops a tiny catalogue's #1 being promoted. <strong>0</strong> disables. "
             "Default: <strong>55</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.top_tier_min_listeners",
        id="compilation_online_top_tier_min_listeners",
        label="5★ Min Last.fm Listeners", kind="number", default=250000,
        min=0, step=1000, group="compilation_online",
        section="single_detection", layout="row",
        help="A compilation's 5★ must also clear this reach. <strong>Both</strong> 5★ bars "
             "are required; set one to <strong>0</strong> to ignore it. "
             "Default: <strong>250000</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.high_tier_min_score",
        id="compilation_online_high_tier_min_score",
        label="4★ Min Score", kind="number", default=45,
        min=0, max=100, step=0.1, group="compilation_online",
        section="single_detection", layout="row",
        help="A compilation's 4★ must also clear this score, or it falls to the absolute "
             "star ladder. <strong>0</strong> disables. Default: <strong>45</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.high_tier_min_listeners",
        id="compilation_online_high_tier_min_listeners",
        label="4★ Min Last.fm Listeners", kind="number", default=1000,
        min=0, step=100, group="compilation_online",
        section="single_detection", layout="row",
        help="A compilation's 4★ must also clear this reach. <strong>Both</strong> 4★ bars "
             "are required; set one to <strong>0</strong> to ignore it. "
             "Default: <strong>1000</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.standout_floor_percentile",
        id="compilation_online_standout_floor_percentile",
        label="Standout Floor Percentile", kind="number", default=0.10,
        min=0, max=1, step=0.01, group="compilation_online",
        section="single_detection", layout="row",
        help="A track in the compilation's own top band (by raw score) floors at the stars "
             "below, so a deep artist catalogue cannot bury a real hit. <strong>0</strong> "
             "disables. Default: <strong>0.10</strong>",
    ),
    ConfigField(
        key="compilation_online_catalogue.standout_floor_stars",
        id="compilation_online_standout_floor_stars",
        label="Standout Floor Stars", kind="number", default=4,
        min=1, max=5, step=1, group="compilation_online",
        section="single_detection", layout="row",
        help="The floor itself. 5 is not recommended — the artist catalogue owns the top "
             "tier. Default: <strong>4</strong>",
    ),
    # ── 3b · Log-MAD audit ───────────────────────────────────────────────
    ConfigField(
        key="log_ratio_enabled", id="log_ratio_enabled",
        label="Enable Log-MAD audit", kind="bool", default=True,
        group="log_mad", section="single_detection", layout="row-switch",
        help="Master switch for the cross-platform playcount audit. "
             "Default: <strong>on</strong>",
    ),
    ConfigField(
        key="log_ratio_divergence_threshold", id="log_ratio_divergence_threshold",
        label="Divergence Threshold (log10)", kind="number", default=0.85,
        min=0.1, max=2.0, step=0.05, group="log_mad",
        section="single_detection", layout="row",
        help="~7x relative divergence. <strong>0.85</strong> default; "
             "<strong>1.00</strong> = 10x (conservative); <strong>0.70</strong> ≈ 5x "
             "(aggressive)",
    ),
    ConfigField(
        key="log_ratio_reject_lf_min_lb", id="log_ratio_reject_lf_min_lb",
        label="Min LB listens to distrust LF", kind="number", default=50,
        min=1, step=10, group="log_mad", section="single_detection", layout="row",
        help="ListenBrainz must be this healthy before a low-LF track is scored on LB "
             "only. Default: <strong>50</strong>",
    ),
    ConfigField(
        key="log_ratio_reject_lb_min_lf", id="log_ratio_reject_lb_min_lf",
        label="Min LF listeners to distrust LB", kind="number", default=100,
        min=1, step=10, group="log_mad", section="single_detection", layout="row",
        help="Last.fm must be this healthy before a low-LB track is scored on LF only. "
             "Default: <strong>100</strong>",
    ),
    # ── 3c · Short-interlude ListenBrainz outlier filter ─────────────────
    ConfigField(
        key="interlude_lb_outlier_enabled", id="interlude_lb_outlier_enabled",
        label="Enable interlude LB outlier filter", kind="bool", default=True,
        group="interlude_filter", section="single_detection", layout="row-switch",
        help="Master switch for the short-interlude LB/LF ratio audit. "
             "Default: <strong>on</strong>",
    ),
    ConfigField(
        key="interlude_lb_max_duration_s", id="interlude_lb_max_duration_s",
        label="Max Interlude Duration (s)", kind="number", default=180,
        min=10, max=600, step=5, group="interlude_filter",
        section="single_detection", layout="row",
        help="Tracks shorter than this are treated as interlude candidates. "
             "Default: <strong>180</strong>",
    ),
    ConfigField(
        key="interlude_lb_ratio_factor", id="interlude_lb_ratio_factor",
        label="LB/LF Ratio Factor", kind="number", default=3.0,
        min=1.0, max=20, step=0.5, group="interlude_filter",
        section="single_detection", layout="row",
        help="Track's LB/LF ratio must exceed the album's median ratio by this factor "
             "before the LB is rejected. Default: <strong>3.0</strong>",
    ),
    ConfigField(
        key="interlude_lb_min_count", id="interlude_lb_min_count",
        label="Min LB listens", kind="number", default=500,
        min=10, step=50, group="interlude_filter",
        section="single_detection", layout="row",
        help="ListenBrainz must be this healthy before the filter applies — tiny/noisy "
             "counts are never flagged. Default: <strong>500</strong>",
    ),
)


_SINGLE_DETECTION_FIELDS = _SINGLE_DETECTION_FIELDS + (
    # ── Star bands (the plain z-score ladder) ────────────────────────────
    ConfigField(
        key="star_5.album_z", id="star5_album_z", label="Album Z",
        kind="number", default=1.0, min=0, max=5, step=0.1,
        group="star5", section="single_detection", layout="bare", help="",
    ),
    ConfigField(
        key="star_5.artist_z", id="star5_artist_z", label="Artist Z",
        kind="number", default=1.2, min=0, max=5, step=0.1,
        group="star5", section="single_detection", layout="bare", help="",
    ),
    ConfigField(
        key="star_4.album_z", id="star4_album_z", label="Album Z",
        kind="number", default=0.5, min=0, max=5, step=0.1,
        group="star4", section="single_detection", layout="bare", help="",
    ),
    ConfigField(
        key="star_4.artist_z", id="star4_artist_z", label="Artist Z",
        kind="number", default=1.0, min=0, max=5, step=0.1,
        group="star4", section="single_detection", layout="bare", help="",
    ),
    ConfigField(
        key="star_3.album_z", id="star3_album_z", label="Album Z",
        kind="number", default=-0.5, min=-2, max=5, step=0.1,
        group="star3", section="single_detection", layout="bare", help="",
    ),
    ConfigField(
        key="star_2.album_z", id="star2_album_z", label="Album Z",
        kind="number", default=-1.2, min=-5, max=5, step=0.1,
        group="star2", section="single_detection", layout="bare", help="",
    ),
    # ── Special 5★ paths ─────────────────────────────────────────────────
    ConfigField(
        key="listener_5star_z_threshold", id="listener_5star_z_threshold",
        label="Listener Standout 5★ Z", kind="number", default=1.0,
        min=0.1, max=5, step=0.1, group="sd_paths", section="single_detection",
        layout="row",
        help="Log-scaled listener z-score within the album for the listener-standout "
             "5★ path (still gated by the 5★ floor). Default: <strong>1.0</strong>",
    ),
    ConfigField(
        key="always_check_discogs_video", id="always_check_discogs_video",
        label="Always Check Discogs Video", kind="bool", default=False,
        group="sd_paths", section="single_detection", layout="row-switch",
        help="Run the Discogs official-video single check even after MusicBrainz/Discogs "
             "already confirmed — a track can be BOTH an MB single AND have a Discogs "
             "video (shows full corroboration in the source table). Costs one Discogs API "
             "call per confirmed track. Default: <strong>OFF</strong>",
    ),
    # ── Album standout ratios (5★ shape test) ────────────────────────────
    ConfigField(
        key="album_ratio_standout.enabled", id="album_ratio_standout_enabled",
        label="Enabled", kind="bool", default=True,
        group="album_ratios", section="single_detection", layout="bare-switch",
        help="",
    ),
    ConfigField(
        key="album_ratio_standout.runner_up_min", id="album_ratio_runner_up_min",
        label="Runner-Up Minimum", kind="number", default=1.5,
        min=1, max=10, step=0.1, group="album_ratios",
        section="single_detection", layout="row",
        help="<code>top ÷ #2</code>. A true standout sits clear of its nearest rival. "
             "Default: <strong>1.5</strong>",
    ),
    ConfigField(
        key="album_ratio_standout.median_min", id="album_ratio_median_min",
        label="Median Minimum", kind="number", default=3.0,
        min=1, max=20, step=0.1, group="album_ratios",
        section="single_detection", layout="row",
        help="<code>top ÷ median</code>. How far above the album's standard fare. "
             "Default: <strong>3.0</strong>",
    ),
    ConfigField(
        key="album_ratio_standout.floor_min", id="album_ratio_floor_min",
        label="Floor Minimum", kind="number", default=10.0,
        min=1, max=100, step=0.1, group="album_ratios",
        section="single_detection", layout="row",
        help="<code>top ÷ bottom</code>. Total dynamic range. "
             "Default: <strong>10.0</strong>",
    ),
    ConfigField(
        key="album_ratio_standout.min_passed", id="album_ratio_min_passed",
        label="Tests That Must Pass", kind="number", default=3,
        min=1, max=3, step=1, group="album_ratios",
        section="single_detection", layout="row",
        help="How many of the three must hold (1-3). Default: <strong>3</strong> (all)",
    ),
    ConfigField(
        key="album_ratio_standout.live_runner_up_min",
        id="album_ratio_live_runner_up_min",
        label="Live · Runner-Up Minimum", kind="number", default=1.5,
        min=1, max=10, step=0.1, group="album_ratios",
        section="single_detection", layout="row", help="",
    ),
    ConfigField(
        key="album_ratio_standout.live_median_min", id="album_ratio_live_median_min",
        label="Live · Median Minimum", kind="number", default=2.0,
        min=1, max=20, step=0.1, group="album_ratios",
        section="single_detection", layout="row", help="",
    ),
    ConfigField(
        key="album_ratio_standout.live_floor_min", id="album_ratio_live_floor_min",
        label="Live · Floor Minimum", kind="number", default=5.0,
        min=1, max=100, step=0.1, group="album_ratios",
        section="single_detection", layout="row", help="",
    ),
    ConfigField(
        key="album_ratio_standout.live_min_passed", id="album_ratio_live_min_passed",
        label="Live · Tests That Must Pass", kind="number", default=2,
        min=1, max=3, step=1, group="album_ratios",
        section="single_detection", layout="row", help="",
    ),
)


_SINGLE_DETECTION_FIELDS = _SINGLE_DETECTION_FIELDS + (
    # ── 3e · Various Artists compilation guard ───────────────────────────
    ConfigField(
        key="compilation_tracklist_guard", id="compilation_tracklist_guard",
        label="Require a matching tracklist", kind="bool", default=True,
        group="va_guard", section="single_detection", layout="row-switch",
        help="Master switch. Turn off to restore title-only matching for VA "
             "compilations. Default: <strong>on</strong>",
    ),
    ConfigField(
        key="compilation_tracklist_floor", id="compilation_tracklist_floor",
        label="Tracklist Match Floor", kind="number", default=0.6,
        min=0.05, max=1.0, step=0.05, group="va_guard",
        section="single_detection", layout="row",
        help="Share of your tracks that must also be on the candidate release. "
             "Lower = more tolerant of bonus/renamed tracks. Default: <strong>0.6</strong>",
    ),
)

#: Features → single-detection source confidence. These are ``features.*`` keys,
#: not ``single_detection.*``, and the page JS binds them by ``.feature-field``
#: + ``name``, so the schema carries those two attributes explicitly.
#
# ⚠️ V1 SOURCE-CONFIDENCE DROPDOWNS REMOVED. Rating V2 scores single evidence
# NUMERICALLY (see ``rating_v2.single_evidence``), so a high/medium/low dropdown
# can no longer express anything the engine reads. The ``features.source_*``
# keys remain valid config for the legacy detector; they are simply no longer
# offered on the Star Ratings page.
_FEATURE_FIELDS: tuple[ConfigField, ...] = ()


def groups(section: str = "playlists") -> list[str]:
    """Every declared group in *section*, in field order."""
    seen: list[str] = []
    for field in SCHEMA.get(section, ()):
        if field.group not in seen:
            seen.append(field.group)
    return seen


#: System → Logging. Every setting is a ``logging.*`` key; the level keeps a
#: root-level fallback for configs written before the move.
_LOGGING_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="level", id="log_level", label="Log Level", kind="select",
        default="info", group="logging_main", section="logging",
        layout="row", fallback="log_level",
        options=(
            ("debug", "Debug — most verbose (writes debug.log)"),
            ("info", "Info (default)"),
            ("warning", "Warning"),
            ("error", "Error only"),
        ),
        help="Debug is off by default. Enable it only when troubleshooting — it produces "
             "large, detailed logs and applies immediately on save.",
    ),
    ConfigField(
        key="progress.heartbeat_seconds", id="log_heartbeat_seconds",
        label="Progress Heartbeat (seconds)", kind="number", default=15,
        min=1, max=3600, step=1, group="logging_main", section="logging",
        layout="row",
        help="How often the scan prints a \"still working\" heartbeat line while it "
             "waits on slow work. Lower is noisier. Default: <strong>15</strong>",
    ),
    ConfigField(
        key="progress.show_track_starts", id="log_show_track_starts",
        label="Show per-track starts", kind="bool", default=False,
        group="logging_scan", section="logging", layout="row-switch",
        help="One INFO line per track. Off keeps the scan log to album/section "
             "outcomes; detail is always available at DEBUG. Default: <strong>Off</strong>.",
    ),
    ConfigField(
        key="progress.show_track_completions", id="log_show_track_completions",
        label="Show per-track completions", kind="bool", default=False,
        group="logging_scan", section="logging", layout="row-switch",
        help="One INFO line per completed track. Default: <strong>Off</strong>.",
    ),
    ConfigField(
        key="results.show_final_ratings", id="log_show_final_ratings",
        label="Show final star ratings", kind="bool", default=True,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="results.show_final_genres", id="log_show_final_genres",
        label="Show final genres", kind="bool", default=True,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="results.show_provisional_scores", id="log_show_provisional_scores",
        label="Show provisional scores", kind="bool", default=False,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="playlists.show_created", id="log_show_created",
        label="Playlists created", kind="bool", default=True,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="playlists.show_updated", id="log_show_updated",
        label="Playlists updated", kind="bool", default=True,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="playlists.show_failed", id="log_show_failed",
        label="Playlist failures", kind="bool", default=True,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="playlists.show_unchanged_individually", id="log_show_unchanged",
        label="Unchanged playlists (individually)", kind="bool", default=False,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="diagnostics.provider_payloads", id="log_provider_payloads",
        label="Provider payload tracing (DEBUG)", kind="bool", default=False,
        group="logging_scan", section="logging", layout="row-switch", help="",
    ),
    ConfigField(
        key="results.genre_display", id="log_genre_display",
        label="Genre display", kind="select", default="defaults_with_exceptions",
        group="logging_scan", section="logging", layout="row",
        options=(
            ("defaults_with_exceptions", "Defaults + exceptions (default)"),
            ("per_track", "Per track"),
            ("none", "None"),
        ),
        help="",
    ),
)

_ALBUM_SAVE_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="background.enabled", id="album_save_background_enabled",
        label="Background Large Album Saves", kind="bool", default=True,
        group="album_save", section="album_save", layout="row-switch",
        help="When off, every save tags its files inline — the pre-change behaviour, "
             "and the right fallback if the background service ever misbehaves.",
    ),
    ConfigField(
        key="background.track_threshold", id="album_save_background_threshold",
        label="Track Count Threshold", kind="number", default=40,
        min=0, step=10, group="album_save", section="album_save", layout="row",
        help="Albums with at least this many tracks are tagged in the background. "
             "Smaller albums stay fully synchronous, so the response confirms the file "
             "tags. Use 0 to background every save.",
    ),
    ConfigField(
        key="reconcile_pending_file_writes",
        id="album_save_reconcile_pending",
        label="Repair Pending File Writes at Startup", kind="bool", default=True,
        group="album_save", section="album_save", layout="row-switch",
        help="After a crash, an album save's background file-tagging can be lost, "
             "leaving rows dirty with the pending badge showing. When on, the "
             "leader rewrites those files once at boot and clears the flag.",
    ),
)

_MAINTENANCE_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="safe_shutdown.enabled", id="safe_shutdown_enabled",
        label="Enable Safe Shutdown", kind="bool", default=True,
        group="safe_shutdown", section="maintenance", layout="row-switch",
        help="When off, the buttons below are unavailable.",
    ),
    ConfigField(
        key="safe_shutdown.drain_timeout_seconds",
        id="safe_shutdown_drain_timeout",
        label="Drain Timeout (seconds)", kind="number", default=60,
        min=0, step=10, group="safe_shutdown", section="maintenance",
        layout="row",
        help="How long to wait for in-flight scans and queue items. A timeout is "
             "reported, not forced — a download mid-move is not abandoned.",
    ),
    ConfigField(
        key="safe_shutdown.auto_cancel_after_minutes",
        id="safe_shutdown_auto_cancel",
        label="Auto-Resume After (minutes)", kind="number", default=120,
        min=0, step=30, group="safe_shutdown", section="maintenance",
        layout="row",
        help="The quiesced state expires after this long, so a forgotten shutdown "
             "cannot leave the app dormant. 0 disables the expiry.",
    ),
    ConfigField(
        key="safe_shutdown.release_connections",
        id="safe_shutdown_release_connections",
        label="Close the Connection Pool", kind="bool", default=True,
        group="safe_shutdown", section="maintenance", layout="row-switch",
        help="Without this the database still gets killed rather than stopped cleanly. "
             "The engine is kept, so the app reconnects on its own.",
    ),
)

_FEATURE_FIELDS = _FEATURE_FIELDS + (
    ConfigField(
        key="full_scan_max_abandoned_workers",
        id="pop_max_abandoned_workers",
        label="Max Abandoned Artists To Overlap", kind="number", default=1,
        min=0, max=16, step=1, group="pop_abandoned", section="features",
        layout="row",
        help="How many abandoned artists may still be winding down before the scan waits "
             "for them. An abandoned artist is asked to stop, but a truly stuck one may "
             "not notice — waiting forever would freeze the scan, so the scan waits only "
             "briefly and then continues. Keep this at <strong>1</strong> unless you see "
             "\"Abandoned workers still running after grace period\" in the log: a pile-up "
             "of abandoned artists competes for the database and API rate limits, which "
             "makes later artists time out. Set to <strong>0</strong> to never wait. "
             "Default: <strong>1</strong>",
    ),
    ConfigField(
        key="max_concurrent_scans",
        id="max_concurrent_scans",
        label="Max Concurrent Scans", kind="number", default=1,
        min=1, max=8, step=1, group="pop_abandoned", section="features",
        layout="row",
        help="Hard cap on scan workers running at once across the whole app "
             "(targeted artist/album scans, the scheduled scan, and any abandoned "
             "artist still winding down). Every scan holds database-pool "
             "connections and an API-budget slot; too many at once is what drove "
             "PostgreSQL out of memory on a large library. A scan that cannot get "
             "a slot within ten minutes fails with a clear message instead of "
             "piling on. Default: <strong>1</strong>",
    ),
)

#: Analytics & Scoring → Popularity Weights, Age-Adjusted Popularity and the
#: scan parallelism knobs. The abandoned-worker limit lives under ``features.*``
#: (declared above).
_POPULARITY_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="weights.lastfm", id="pop_weight_lastfm", label="Last.fm Weight",
        kind="number", default=0.55, min=0, max=1, step=0.05,
        group="pop_weights", section="popularity", layout="row-wide",
        help="Used by the popularity scan pipeline. Default: <strong>0.55</strong>",
    ),
    ConfigField(
        key="weights.listenbrainz", id="pop_weight_listenbrainz",
        label="ListenBrainz Weight", kind="number", default=0.35,
        min=0, max=1, step=0.05, group="pop_weights", section="popularity",
        layout="row-wide",
        help="Used by the popularity scan pipeline. Default: <strong>0.35</strong>",
    ),
    ConfigField(
        key="weights.age", id="pop_weight_age", label="Age Weight",
        kind="number", default=0.10, min=0, max=1, step=0.05,
        group="pop_weights", section="popularity", layout="row-wide",
        help="Used by the popularity scan pipeline. Default: <strong>0.10</strong>",
    ),
    ConfigField(
        key="track_timeout_seconds", id="pop_track_timeout_seconds",
        label="Per-Track Scan Timeout (seconds)", kind="number", default=30,
        min=10, max=600, step=5, group="pop_parallelism", section="popularity",
        layout="row-wide",
        help="The <strong>one</strong> scan-timeout knob — every other budget derives "
             "from it. An album's budget is <strong>this × its track count</strong> (a big "
             "compilation that must look up every track online is never cut off "
             "mid-progress, while a hung album is still bounded), and the per-artist "
             "budget is fixed overhead + <strong>this × the artist's total track "
             "count</strong>, so a large artist such as <em>Various Artists</em> is not "
             "abandoned merely for being large. Set to <strong>0</strong> to disable the "
             "safety net entirely. Default: <strong>30</strong>",
    ),
    ConfigField(
        key="scan_threads", id="pop_scan_threads", label="Scan Threads",
        kind="number", default=4, min=1, max=8, step=1,
        group="pop_parallelism", section="popularity", layout="row-wide",
        help="Concurrent per-track workers during a popularity scan (each spans the "
             "rate-limited provider streams). The per-track pool chunks to at most 5 "
             "simultaneous workers so a large album never slams the APIs. "
             "Default: <strong>4</strong>",
    ),
    ConfigField(
        key="prefetch_budget_seconds", id="pop_prefetch_budget_seconds",
        label="Per-Artist Prefetch Budget (seconds)", kind="number", default=180,
        min=120, max=1800, step=30, group="pop_parallelism", section="popularity",
        layout="row-wide",
        help="Wall-clock budget for the per-artist prefetch / post-singles enrichment "
             "(the bulk Last.fm/ListenBrainz/MusicBrainz/Discogs work). Kept low so a "
             "stalled bulk call is abandoned quickly and the scan keeps moving. "
             "Default: <strong>180</strong>",
    ),
)

#: Matching tab → Track Matching thresholds.
_MATCHING_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="fuzzy_threshold", id="matching_fuzzy_threshold",
        label="Fuzzy Threshold", kind="number", default=0.80,
        min=0, max=1, step=0.05, group="matching_core", section="matching",
        layout="row-wide",
        help="Minimum fuzzy string-similarity for a candidate to be considered a "
             "match. Default: <strong>0.80</strong>",
    ),
    ConfigField(
        key="score_threshold", id="matching_score_threshold",
        label="Score Threshold", kind="number", default=0.60,
        min=0, max=1, step=0.05, group="matching_core", section="matching",
        layout="row-wide",
        help="Minimum combined match score before a provider result is accepted. "
             "Default: <strong>0.60</strong>",
    ),
)

#: Matching tab → Queue Matching.
_QUEUE_MATCHING_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="matching.threshold", id="queue_match_threshold",
        label="Match Threshold", kind="number", default=0.65,
        min=0, max=1, step=0.05, group="queue_matching", section="queue",
        layout="row",
        help="Minimum score to accept a match. Default: <strong>0.65</strong>",
    ),
    ConfigField(
        key="matching.partial_match", id="queue_match_partial",
        label="Partial Match Score", kind="number", default=0.7,
        min=0, max=1, step=0.05, group="queue_matching", section="queue",
        layout="row",
        help="Score for partial (artist-only) matches. Default: <strong>0.7</strong>",
    ),
    ConfigField(
        key="matching.strict_duration_sec", id="queue_strict_duration",
        label="Strict Duration Tolerance (sec)", kind="number", default=2,
        min=0, max=30, step=1, group="queue_matching", section="queue",
        layout="row",
        help="Exact-match duration tolerance. Default: <strong>2s</strong>",
    ),
    ConfigField(
        key="matching.tolerance_duration_sec", id="queue_tolerance_duration",
        label="Tolerance Duration (sec)", kind="number", default=5,
        min=0, max=60, step=1, group="queue_matching", section="queue",
        layout="row",
        help="How close two lengths must be to count as the SAME recording. Governs "
             "the queue's download check, whether a library file stands in for a "
             "download, and the album page's \"Length differs\" notice — one number, so "
             "they cannot disagree. Default: <strong>5s</strong>",
    ),
    ConfigField(
        key="matching.detect_compilations", id="queue_detect_compilations",
        label="Detect Compilations", kind="bool", default=True,
        group="queue_matching", section="queue", layout="row-switch",
        help="Identifies compilation tracks so \"Various Artists\" releases match "
             "correctly instead of being treated as a single artist.",
    ),
)

#: Matching tab → Last.fm Advanced.
_LASTFM_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="daily_call_limit", id="lastfm_daily_call_limit",
        label="Daily call limit", kind="number", default=50000,
        min=0, step=1000, group="lastfm_daily", section="lastfm",
        layout="bare",
        help="Hard ceiling on Last.fm calls per day, shared by every worker. Once "
             "reached, no further calls are made until midnight and stored counts are "
             "kept. <strong>0 = unlimited</strong> (not recommended on a metered plan).",
    ),
    ConfigField(
        key="min_artist_plays", id="lastfm_min_artist_plays",
        label="Min Artist Plays", kind="number", default=20,
        min=1, max=1000, step=1, group="lastfm_advanced", section="lastfm",
        layout="row",
        help="Minimum playcount for an artist to be included in similar-artist "
             "recommendations. Higher = fewer, more established recommendations.",
    ),
    ConfigField(
        key="min_similarity_score", id="lastfm_min_similarity",
        label="Min Similarity Score", kind="number", default=0.46,
        min=0, max=1, step=0.01, group="lastfm_advanced", section="lastfm",
        layout="row",
        help="Only recommend similar artists with a Last.fm similarity score at or "
             "above this value (0-1). Lower = more (but looser) recommendations.",
    ),
    ConfigField(
        key="max_similar_per_artist", id="lastfm_max_similar",
        label="Max Similar / Artist", kind="number", default=5,
        min=1, max=50, step=1, group="lastfm_advanced", section="lastfm",
        layout="row",
        help="How many similar artists are fetched per source artist for "
             "recommendations.",
    ),
    ConfigField(
        key="max_albums_per_artist", id="lastfm_max_albums",
        label="Max Albums / Artist", kind="number", default=5,
        min=1, max=50, step=1, group="lastfm_advanced", section="lastfm",
        layout="row",
        help="Top albums fetched per artist when building artist/album pages.",
    ),
    ConfigField(
        key="recent_months", id="lastfm_recent_months", label="Recent Months",
        kind="number", default=3, min=1, max=24, step=1,
        group="lastfm_advanced", section="lastfm", layout="row",
        help="Look-back window (months) used for recent-listens-based features such "
             "as recent-album recommendations.",
    ),
    ConfigField(
        key="cache_ttl_hours", id="lastfm_cache_ttl", label="Cache TTL (hours)",
        kind="number", default=24, min=1, max=720, step=1,
        group="lastfm_advanced", section="lastfm", layout="row",
        help="How long Last.fm API responses are cached. Lower TTL = fresher data "
             "but more API calls.",
    ),
    ConfigField(
        key="max_retries", id="lastfm_max_retries", label="Max Retries",
        kind="number", default=3, min=0, max=10, step=1,
        group="lastfm_advanced", section="lastfm", layout="row",
        help="Times a failed Last.fm request is retried before giving up.",
    ),
    ConfigField(
        key="rate_limit_delay", id="lastfm_rate_limit",
        label="Rate Limit Delay (s)", kind="number", default=0.5,
        min=0, max=10, step=0.1, group="lastfm_advanced", section="lastfm",
        layout="row",
        help="Delay between Last.fm API calls to respect rate limits. Increase if "
             "you hit 429 errors during scans.",
    ),
)

#: Integrations tab → provider cards. ``bare``/``bare-switch`` let these keep
#: the bordered-card layout while the values still come from the schema.
_API_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="lastfm.enabled", id="api_lastfm_enabled", label="Enabled",
        kind="bool", default=False, group="lastfm_card",
        section="api_integrations", layout="bare-switch", help="",
    ),
    ConfigField(
        key="lastfm.api_key", id="api_lastfm_api_key", label="API Key",
        kind="text", default="", group="lastfm_card",
        section="api_integrations", layout="bare", help="",
    ),
    ConfigField(
        key="listenbrainz.enabled", id="api_listenbrainz_enabled",
        label="Enabled", kind="bool", default=False,
        group="listenbrainz_card", section="api_integrations",
        layout="bare-switch", help="",
    ),
    ConfigField(
        key="listenbrainz.token", id="api_listenbrainz_token",
        label="API Token (optional)", kind="password", default="",
        group="listenbrainz_card", section="api_integrations",
        layout="bare", help="",
    ),
    ConfigField(
        key="discogs.enabled", id="api_discogs_enabled", label="Enabled",
        kind="bool", default=False, group="discogs_card",
        section="api_integrations", layout="bare-switch", help="",
    ),
    ConfigField(
        key="discogs.token", id="api_discogs_token",
        label="Personal Access Token", kind="password", default="",
        group="discogs_card", section="api_integrations", layout="bare", help="",
    ),
    ConfigField(
        key="gemini.enabled", id="api_gemini_enabled", label="Enabled",
        kind="bool", default=False, group="gemini_card",
        section="api_integrations", layout="bare-switch", help="",
    ),
    ConfigField(
        key="gemini.api_key", id="api_gemini_api_key", label="API Key",
        kind="password", default="", group="gemini_card",
        section="api_integrations", layout="bare", help="",
    ),
    ConfigField(
        key="gemini.model", id="api_gemini_model", label="Image Model",
        kind="text", default="gemini-2.5-flash-image", group="gemini_card",
        section="api_integrations", layout="bare", help="",
    ),
    ConfigField(
        key="musicbrainz.enabled", id="api_musicbrainz_enabled",
        label="Enabled", kind="bool", default=True,
        group="musicbrainz_card", section="api_integrations",
        layout="bare-switch", help="",
    ),
    ConfigField(
        key="audiodb.enabled", id="api_audiodb_enabled", label="Enabled",
        kind="bool", default=False, group="audiodb_card",
        section="api_integrations", layout="bare-switch", help="",
    ),
    ConfigField(
        key="audiodb.api_key", id="api_audiodb_api_key", label="API Key",
        kind="text", default="", group="audiodb_card",
        section="api_integrations", layout="bare", help="",
    ),
)

_NAVIDROME_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="auto_public_playlists", id="api_navidrome_auto_public_playlists",
        label="Auto-make playlists public", kind="bool", default=False,
        group="navidrome_card", section="navidrome", layout="bare-switch",
        help="",
    ),
    ConfigField(
        key="playlist_cover_art", id="api_navidrome_playlist_cover_art",
        label="Playlist cover art", kind="bool", default=False,
        group="navidrome_card", section="navidrome", layout="bare-switch",
        help="",
    ),
)

_WIKIDATA_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="musician_terms", id="wikidata_musician_terms",
        label="Musician Terms", kind="csv", default=[],
        group="bio_terms", section="wikidata", layout="bare",
        help="Comma-separated occupation/description terms used to identify musical "
             "artists in Wikidata lookups.",
    ),
)

#: File Management → File Conversion.
_DOWNLOADS_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="conversion.enabled", id="downloads_conversion_enabled",
        label="Enable Conversion on Import", kind="bool", default=False,
        group="conversion", section="downloads", layout="row-switch",
        help="Transcode FLAC files to MP3 when organizing downloaded files into the "
             "music library and when renaming album files. Metadata and cover art are "
             "carried over during conversion.",
    ),
    ConfigField(
        key="conversion.mode", id="downloads_conversion_mode",
        label="Conversion Mode", kind="select", default="flac_to_mp3",
        group="conversion", section="downloads", layout="row",
        options=(
            ("flac_to_mp3", "FLAC to MP3"),
            ("flac_to_m4a", "FLAC to M4A (AAC)"),
            ("none", "Disabled (Move as-is)"),
        ),
        help="Which conversion to run when enabled.",
    ),
    ConfigField(
        key="conversion.mp3_bitrate_kbps", id="downloads_conversion_mp3_bitrate",
        label="MP3 Bitrate (kbps)", kind="number", default=320,
        min=96, max=320, step=1, group="conversion", section="downloads",
        layout="row",
        help="Output bitrate for FLAC → MP3 conversion.",
    ),
    ConfigField(
        key="conversion.original_handling",
        id="downloads_conversion_original_handling",
        label="Original File Handling", kind="select",
        default="move_to_original", group="conversion", section="downloads",
        layout="row",
        options=(
            ("move_to_original", "Move to Downloads/Original"),
            ("delete", "Delete original after convert"),
        ),
        help="What happens to the original (unconverted) file after a successful "
             "conversion during download import.",
    ),
    ConfigField(
        key="conversion.original_subfolder",
        id="downloads_conversion_original_subfolder",
        label="Original Archive Subfolder", kind="text", default="Original",
        group="conversion", section="downloads", layout="row",
        help="This folder is ignored by queue scanners.",
    ),
)

#: File Management → File Metadata (tag writing).
_TAGGING_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="write_tags_to_file", id="tagging_write_enabled",
        label="Write Tags to Audio Files", kind="bool", default=True,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Master toggle. When off, all scans (popularity, metadata, Essentia, "
             "covers) save to the database only — no file is modified. "
             "Default: <strong>on</strong>.",
    ),
    ConfigField(
        key="write_options.ratings_only", id="tagging_ratings_only",
        label="Ratings Only", kind="bool", default=False,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Write POPM (MP3) / RATING (FLAC) star ratings only — never touch text "
             "metadata, genres or cover art.",
    ),
    ConfigField(
        key="write_options.fill_missing_only", id="tagging_fill_missing_only",
        label="Fill Missing Only", kind="bool", default=False,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Only write tags whose ID3 frame / Vorbis comment is currently empty — "
             "never overwrite existing values.",
    ),
    ConfigField(
        key="sync_album_tags_on_scan", id="tagging_sync_album_scan",
        label="Fill Missing Tags After Album Metadata Scan", kind="bool",
        default=True, group="tag_writing", section="tagging",
        layout="row-switch",
        help="At the end of each album's metadata scan, write any missing tags (title, "
             "artist, album, year, track/disc, genres, ISRC, composer, MusicBrainz IDs) "
             "into the audio files — never overwriting existing values — and record "
             "per-track corrections for file values that differ from what MusicBrainz "
             "resolved. MBIDs are only written when the album's tracklist perfectly "
             "matches the MusicBrainz release. Default: <strong>on</strong>.",
    ),
    ConfigField(
        key="skip_unchanged_ratings", id="tagging_skip_unchanged",
        label="Skip Unchanged Ratings", kind="bool", default=True,
        group="tag_writing", section="tagging", layout="row-switch",
        help="When a scan assigns the same star rating a track already has, don't "
             "rewrite the audio file or re-sync that rating to Navidrome. This is the "
             "biggest disk-write source during scans — each rating save rewrites the "
             "entire file. Turn off to always rewrite (e.g. to repair tags after an "
             "external tagger). Default: <strong>on</strong>.",
    ),
    ConfigField(
        key="defer_file_writes", id="tagging_defer_writes",
        label="Write File Tags in the Background", kind="bool", default=True,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Queue each album's file tag writes onto a small worker pool instead of "
             "blocking the scan on them. A tag write is a read-modify-write of the "
             "whole audio file (3-4 passes on a network mount), and doing it inline "
             "dominated the scan's wall clock. The database genres are written either "
             "way — the playlists read those — so the scan no longer waits for the "
             "disk. Turn off to write inline again. Default: <strong>on</strong>.",
    ),
    ConfigField(
        key="write_options.embed_lyrics", id="tagging_embed_lyrics",
        label="Embed Lyrics", kind="bool", default=False,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Save lyrics to USLT/SYLT frames inside the file when lyrics are set.",
    ),
    ConfigField(
        key="preserve_file_timestamps", id="tagging_preserve_timestamps",
        label="Preserve File Timestamps", kind="bool", default=True,
        group="tag_writing", section="tagging", layout="row-switch",
        help="Only restores mtime/atime when a write is a no-op. When tags actually "
             "change, the new timestamp is kept so Navidrome detects the file and "
             "refreshes its mapped tags on scan.",
    ),
)

_FILESYSTEM_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="audio_formats", id="filesystem_audio_formats",
        label="Supported Audio Formats", kind="csv",
        default=[".mp3", ".flac", ".m4a", ".ogg", ".wav", ".aac", ".wma"],
        group="filesystem_formats", section="filesystem", layout="row",
        help="Comma-separated list of extensions the scanner treats as audio files.",
    ),
)

#: File Management → Essentia mood/genre scan.
_ESSENTIA_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="script_path", id="essentia_script_path",
        label="Script Path (tag_music.py)", kind="text", default="",
        group="essentia_main", section="essentia", layout="row",
        help="Absolute path to <code>tag_music.py</code>. Leave blank to use the "
             "Docker default.",
    ),
    ConfigField(
        key="models_dir", id="essentia_models_dir", label="Models Directory",
        kind="text", default="", group="essentia_main", section="essentia",
        layout="row",
        help="Directory containing the Essentia <code>.pb</code> / <code>.json</code> "
             "model files. Leave blank for Docker default.",
    ),
    ConfigField(
        key="mood_threshold", id="essentia_mood_threshold",
        label="Mood Threshold (raw probability)", kind="number", default=0.005,
        min=0.001, max=0.5, step=0.001, group="essentia_main",
        section="essentia", layout="row",
        help="Minimum activation probability for a mood tag (0.001 – 0.5). "
             "0.005 = 0.5% — good starting point. Lower = more tags, potentially "
             "noisier.",
    ),
    ConfigField(
        key="per_file_timeout", id="essentia_per_file_timeout",
        label="Per-File Timeout (seconds)", kind="number", default=300,
        min=30, max=3600, step=1, group="essentia_main", section="essentia",
        layout="row",
        help="Maximum time to wait for Essentia to process one file before skipping "
             "it (30 – 3600 s). Increase for slow hardware or large FLAC files. "
             "Default: 300.",
    ),
    ConfigField(
        key="json_output_dir", id="essentia_json_output_dir",
        label="JSON Output Directory (optional)", kind="text", default="",
        group="essentia_main", section="essentia", layout="row",
        help="Optional path where Essentia writes JSON sidecars. Leave blank to "
             "auto-detect sidecars next to each audio file.",
    ),
    ConfigField(
        key="tag_moods", id="essentia_tag_moods", label="Tag Moods",
        kind="bool", default=True, group="essentia_main", section="essentia",
        layout="row-switch",
        help="Write mood tags using the MTG-Jamendo mood model. On by default. "
             "Disable for a genres-only run.",
    ),
    ConfigField(
        key="parse_json_features", id="essentia_parse_json_features",
        label="Import BPM & Danceability from JSON", kind="bool", default=True,
        group="essentia_main", section="essentia", layout="row-switch",
        help="Read BPM and danceability from Essentia sidecar JSON files when "
             "available.",
    ),
    ConfigField(
        key="delete_json_after_import", id="essentia_delete_json_after_import",
        label="Delete JSON after import", kind="bool", default=True,
        group="essentia_main", section="essentia", layout="row-switch",
        help="Remove sidecar JSON files after successful BPM/danceability import.",
    ),
    ConfigField(
        key="tag_genres", id="essentia_tag_genres", label="Tag Genres",
        kind="bool", default=False, group="essentia_main", section="essentia",
        layout="row-switch", onchange="toggleEssentiaGenreSettings()",
        help="Also write genre tags using the Discogs-400 genre model. Requires "
             "genre model files in the models directory. Off by default "
             "(mood-only).",
    ),
    ConfigField(
        key="num_genres", id="essentia_num_genres", label="Number of Genres",
        kind="number", default=3, min=1, max=10, step=1,
        group="essentia_genres", section="essentia", layout="row",
        help="How many genre tags to write per track (1–10). Default: 3.",
    ),
    ConfigField(
        key="genre_threshold", id="essentia_genre_threshold",
        label="Genre Threshold (%)", kind="number", default=15.0,
        min=1, max=50, step=0.5, group="essentia_genres", section="essentia",
        layout="row",
        help="Minimum genre confidence in percent (1–50%). 15% = balanced. "
             "Default: 15.",
    ),
    ConfigField(
        key="genre_format", id="essentia_genre_format", label="Genre Format",
        kind="select", default="parent_child", group="essentia_genres",
        section="essentia", layout="row",
        options=(
            ("parent_child", "Rock - Alternative Rock (parent_child)"),
            ("child_parent", "Alternative Rock - Rock (child_parent)"),
            ("child_only", "Alternative Rock (child_only)"),
            ("raw", "Rock---Alternative Rock (raw)"),
        ),
        help="How genre tags are formatted when written to files.",
    ),
)

#: File Management → Updating Metadata.
_METADATA_UPDATE_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="album_name_source", id="metadata_update_album_name_source",
        label="Album Name Source", kind="select", default="dedupe",
        group="metadata_update_main", section="metadata_update", layout="row-wide",
        options=(
            ("dedupe", "Repair only (keep edition)"),
            ("release_group", "Release Group (MusicBrainz)"),
            ("album", "Album name (cleaned, edition stripped)"),
        ),
        help="The album name will be cleaned up with the <strong>Name</strong> during "
             "the <strong>Popularity Scan</strong>: repeated edition markers are "
             "stripped. Choose <strong>Album name</strong> to keep the current name "
             "(cleaned) or <strong>Release Name</strong> to prefer the MusicBrainz "
             "release title when a confident match exists.",
    ),
    ConfigField(
        key="album_name_update_target", id="metadata_update_album_name_target",
        label="Album Name Update Target", kind="select", default="db",
        group="metadata_update_main", section="metadata_update", layout="row-wide",
        options=(
            ("db", "Database only"),
            ("files", "Files (database + file tags)"),
        ),
        help="<strong>Database only</strong> updates the tracks table. "
             "<strong>Files</strong> updates the tracks table AND rewrites the ALBUM "
             "tag on the audio files — Navidrome reads file tags, so it then "
             "re-serves the new name too.",
    ),
    ConfigField(
        key="apply_during_scan", id="metadata_update_apply_during_scan",
        label="Apply Metadata during Scan", kind="select", default=True,
        group="metadata_update_main", section="metadata_update", layout="row-wide",
        options=(
            ("true", "Apply automatically (current behaviour)"),
            ("false", "Recommend only — save or discard later"),
        ),
        help="<strong>Recommend only</strong> stops the scan writing MusicBrainz "
             "metadata. The changes it would have made are stored against the "
             "album's tracks instead and offered on the album and artist pages, "
             "where each one can be <strong>saved or discarded</strong>. Nothing is "
             "written until you say so.",
    ),
    ConfigField(
        key="update_on_files.album_name", id="metadata_update_field_album_name",
        label="Album Name", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="update_on_files.year", id="metadata_update_field_year",
        label="Year", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="update_on_files.album_artist", id="metadata_update_field_album_artist",
        label="Album Artist", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="update_on_files.genres", id="metadata_update_field_genres",
        label="Genres", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="update_on_files.cover_art", id="metadata_update_field_cover_art",
        label="Cover Art", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="update_on_files.lyrics", id="metadata_update_field_lyrics",
        label="Lyrics", kind="bool", default=False,
        group="metadata_update_fields", section="metadata_update",
        layout="check", help="",
    ),
    ConfigField(
        key="album_mbid_guard.enabled",
        id="metadata_update_mbid_guard_enabled",
        label="Guard", kind="select", default=True,
        group="mbid_guard", section="metadata_update", layout="row-wide",
        options=(("true", "Enabled (recommended)"), ("false", "Disabled")),
        help="Disabling restores the old behaviour: a stored MusicBrainz ID is "
             "trusted as-is, with nothing checked against the album's own tags.",
    ),
    ConfigField(
        key="album_mbid_guard.min_similarity",
        id="metadata_update_mbid_guard_min_similarity",
        label="Minimum Similarity", kind="number", default=0.65,
        min=0.05, max=1, step=0.05, group="mbid_guard",
        section="metadata_update", layout="row-wide",
        help="0.65 keeps legitimate variation matching — edition markers, "
             "&quot;&amp;&quot;/&quot;feat.&quot; credits, &quot;Vol. 1&quot; vs "
             "&quot;Volume 1&quot;, punctuation and case are all normalised away "
             "first. Lower it only if real albums are refused.",
    ),
    ConfigField(
        key="album_mbid_guard.allow_disc_folders",
        id="metadata_update_mbid_guard_allow_disc_folders",
        label="Multi-Folder Albums", kind="select", default=True,
        group="mbid_guard", section="metadata_update", layout="row-wide",
        options=(
            ("true", "Allow for disc folders only (CD1, Disc 2)"),
            ("false", "Never — one folder per album"),
        ),
        help="An album may span several folders only when every extra folder is a "
             "disc folder of the same parent (a genuine multi-disc release). Any "
             "other multi-folder album is two albums sharing a name, and unifying "
             "them is refused.",
    ),
)

#: Downloads → slskd connection and transfer timeouts.
_SLSKD_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="enabled", id="slskd_enabled", label="Enabled", kind="bool",
        default=False, group="slskd_conn", section="slskd",
        layout="row-switch",
        help="P2P peer-to-peer music sharing client",
    ),
    ConfigField(
        key="web_url", id="slskd_web_url", label="Web URL", kind="text",
        default="", group="slskd_conn", section="slskd", layout="row",
        help="slskd web UI / API address.",
    ),
    ConfigField(
        key="api_key", id="slskd_api_key", label="API Key", kind="password",
        default="", group="slskd_conn", section="slskd", layout="row",
        help="slskd API key (from your slskd config or web UI). Required for "
             "search/download features.",
    ),
    ConfigField(
        key="timeouts.min_retry_delay_minutes", id="slskd_min_retry_delay",
        label="Min Retry Delay (min)", kind="number", default=60,
        min=1, max=1440, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Shortest wait before retrying a failed transfer.",
    ),
    ConfigField(
        key="timeouts.long_retry_delay_minutes", id="slskd_long_retry_delay",
        label="Long Retry Delay (min)", kind="number", default=1440,
        min=1, max=10080, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Longest wait before retrying a transfer that keeps failing "
             "(e.g. after 24 hours).",
    ),
    ConfigField(
        key="timeouts.remotely_queued_timeout_minutes",
        id="slskd_remotely_queued_timeout",
        label="Remotely Queued Timeout (min)", kind="number", default=60,
        min=1, max=1440, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Time a transfer may sit in the remote peer's queue before it is "
             "treated as stalled.",
    ),
    ConfigField(
        key="timeouts.active_state_timeout_minutes", id="slskd_active_timeout",
        label="Active State Timeout (min)", kind="number", default=240,
        min=1, max=1440, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Time an in-progress transfer may stay active without completing "
             "before it is failed/retried.",
    ),
    ConfigField(
        key="timeouts.inter_item_delay_seconds", id="slskd_inter_item_delay",
        label="Inter-Item Delay (s)", kind="number", default=5,
        min=0, max=60, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Pause between starting consecutive queued transfers, to be kind to "
             "peers and slskd itself.",
    ),
    ConfigField(
        key="search_cleanup_interval", id="slskd_search_cleanup_interval",
        label="Search Cleanup Interval", kind="number", default=10,
        min=0, max=500, step=1, group="slskd_timeouts", section="slskd",
        layout="row",
        help="Run the stale-search cleanup once every N Soulseek searches instead of "
             "before every one (each cleanup costs an slskd round-trip). Set 0 to "
             "disable it.",
    ),
)

#: Downloads tab → folders, quality filter, metadata heal and search floors.
#: The quality-filter priority toggles stay hand-written: they are derived from
#: ``quality_filter.priorities`` by the page, not direct scalar keys.
_DOWNLOADS_SLICE_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="folder", id="downloads_folder", label="Downloads Folder",
        kind="text", default="", group="download_paths", section="downloads",
        layout="row",
        help="Path to watch for downloaded music files (used by slskd/Soulseek).",
    ),
    ConfigField(
        key="external_export_path", id="external_export_path",
        label="External Media Export Path", kind="text", default="",
        group="download_paths", section="downloads", layout="row",
        help="Base folder used when exporting a playlist to an external media "
             "player via the <em>Browse Playlists</em> page. Each playlist is saved "
             "as <code>&lt;this path&gt;/&lt;playlist name&gt;/</code> with FLAC "
             "files automatically converted to 320kbps MP3.",
    ),
    ConfigField(
        key="quality_filter.enabled", id="downloads_quality_enabled",
        label="Enable Quality Filter", kind="bool", default=False,
        group="quality_filter", section="downloads", layout="row-switch",
        help="",
    ),
    ConfigField(
        key="quality_filter.reject_others", id="downloads_quality_reject_others",
        label="Reject Non-matching Files", kind="bool", default=True,
        group="quality_filter", section="downloads", layout="row-switch",
        help="When enabled, files that do not match selected priorities are "
             "skipped.",
    ),
    ConfigField(
        key="quality_filter.bitrate_tolerance",
        id="downloads_quality_bitrate_tolerance",
        label="MP3 Bitrate Tolerance (kbps)", kind="number", default=5,
        min=0, max=32, step=1, group="quality_filter", section="downloads",
        layout="row",
        help="Allowed variance around 320kbps (for example, 315-325 with "
             "tolerance 5).",
    ),
    ConfigField(
        key="metadata_heal.enabled", id="downloads_heal_enabled",
        label="Enable Metadata Heal", kind="bool", default=False,
        group="metadata_heal", section="downloads", layout="row-switch",
        help="Corrects the database row and the file's tags together, so the two "
             "never disagree.",
    ),
    ConfigField(
        key="metadata_heal.run_on_startup", id="downloads_heal_on_startup",
        label="Run When the Queue Starts", kind="bool", default=True,
        group="metadata_heal", section="downloads", layout="row-switch",
        help="Runs a healing pass after the queue processor boots. The pass is "
             "idempotent, so repeat runs are wasted work rather than damage.",
    ),
    ConfigField(
        key="metadata_heal.limit", id="downloads_heal_limit",
        label="Queue Rows Per Run", kind="number", default=50,
        min=0, step=50, group="metadata_heal", section="downloads",
        layout="row",
        help="Cap on entries examined per pass — each release needs a rate-limited "
             "MusicBrainz lookup. Use 0 for no cap.",
    ),
    ConfigField(
        key="quality.min_bitrate", id="downloads_search_min_bitrate",
        label="Quality Floor (kbps)", kind="number", default=192,
        min=96, max=320, step=16, group="search_quality", section="downloads",
        layout="row",
        help="Hard minimum bitrate for the first search pass. Lossless files "
             "(FLAC/WAV) are always accepted regardless of bitrate.",
    ),
    ConfigField(
        key="quality.allow_low_quality_fallback",
        id="downloads_search_quality_fallback",
        label="Low-Quality Fallback", kind="bool", default=False,
        group="search_quality", section="downloads", layout="row-switch",
        help="If no result meets the floor after all query variants, re-search "
             "down to the fallback bitrate — \"better than nothing\" for rare "
             "releases.",
    ),
    ConfigField(
        key="quality.fallback_min_bitrate",
        id="downloads_search_fallback_bitrate",
        label="Fallback Minimum (kbps)", kind="number", default=128,
        min=96, max=320, step=16, group="search_quality", section="downloads",
        layout="row",
        help="Lowest acceptable bitrate for the fallback pass (e.g. 128 for old "
             "MP3s).",
    ),
)

_FEATURE_FIELDS = _FEATURE_FIELDS + (
    ConfigField(
        key="downloads_duplicate_cleanup.delete_duplicate_files",
        id="downloads_delete_duplicate_files",
        label="Handle Duplicate Files Automatically", kind="bool", default=True,
        group="downloads_cleanup", section="features", layout="row-switch",
        help="Duplicate/false-match files in the configured Downloads folder are "
             "deleted. Duplicate tracks found inside the music library are renamed "
             "to <code>*.duplicate</code> for review — never deleted.",
    ),
    ConfigField(
        key="downloads_duplicate_cleanup.prune_empty_folders",
        id="downloads_prune_empty_folders",
        label="Prune Empty Downloads Folders During Scan", kind="bool",
        default=True, group="downloads_cleanup", section="features",
        layout="row-switch",
        help="Removes empty folders left behind after duplicate cleanup in "
             "Downloads.",
    ),
)

_SEARCH_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="fuzzy.enabled", id="search_fuzzy_enabled",
        label="Typo-Tolerant Library Search", kind="bool", default=True,
        group="search_fuzzy", section="search", layout="row-switch",
        help="Rank library search results with PostgreSQL trigram similarity so "
             "typos (\"Sipce Girls\") still find \"Spice Girls\". Uses the pg_trgm "
             "extension + GIN indexes (migration 010). Disable to fall back to "
             "strict substring matching.",
    ),
)

_WATCHER_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="scan_interval", id="watcher_scan_interval",
        label="Scan Interval (seconds)", kind="number", default=30,
        min=10, max=3600, step=1, group="watcher_scan", section="watcher",
        layout="row",
        help="How often to check for new files (10-3600 seconds)",
    ),
    ConfigField(
        key="auto_import_enabled", id="watcher_auto_import",
        label="Auto Import", kind="bool", default=True,
        group="watcher_scan", section="watcher", layout="row-switch",
        help="Automatically import newly detected songs",
    ),
    ConfigField(
        key="auto_popularity_scan", id="watcher_auto_popularity",
        label="Auto Popularity Scan", kind="bool", default=True,
        group="watcher_scan", section="watcher", layout="row-switch",
        help="Automatically scan popularity on new imports",
    ),
    ConfigField(
        key="downloads_watcher_enabled", id="watcher_downloads_enabled",
        label="Downloads Watcher", kind="bool", default=True,
        group="watcher_scan", section="watcher", layout="row-switch",
        help="Monitor downloads folder for completed files",
    ),
)

_DOWNLOADS_FIELDS = _DOWNLOADS_FIELDS + _DOWNLOADS_SLICE_FIELDS

_WEEKDAYS = (
    ("0", "Monday"), ("1", "Tuesday"), ("2", "Wednesday"),
    ("3", "Thursday"), ("4", "Friday"), ("5", "Saturday"), ("6", "Sunday"),
)

_QUEUE_EXTRA_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="search_backoff_hours", id="queue_search_backoff_hours",
        label="Search Miss Backoff (hours)", kind="csv",
        default=[4, 12, 24], group="queue_retry", section="queue",
        layout="row",
        help="Escalating wait between searches when a track finds <strong>no "
             "results</strong>. The first miss waits the first value, the second miss "
             "the next, and so on; once the miss count passes the list length, the item "
             "moves to the <strong>Search Miss Retry Day</strong> slot below. "
             "Default: <strong>4, 12, 24</strong>",
    ),
    ConfigField(
        key="failure_retry_delay_minutes", id="queue_failure_retry_delay_minutes",
        label="Failure Retry Delay (minutes)", kind="number", default=30,
        min=1, max=10080, step=1, group="queue_retry", section="queue",
        layout="row",
        help="Wait before retrying a failed <strong>transfer or processing</strong> "
             "error (peer rejection, timeout, no file found). The item returns to "
             "<strong>Queued</strong> immediately but is only re-picked after this "
             "window. Default: <strong>30</strong>",
    ),
    ConfigField(
        key="pre_release_retry_weekday", id="queue_pre_release_retry_weekday",
        label="Pre-Release Rescan Day", kind="select", default=4,
        options=_WEEKDAYS, group="queue_retry", section="queue", layout="row",
        help="Albums with a <strong>future release date</strong> are searched once per "
             "week on this day (06:00 UTC) until the release drops. "
             "Default: <strong>Friday</strong>",
    ),
    ConfigField(
        key="miss_retry_weekday", id="queue_miss_retry_weekday",
        label="Search Miss Retry Day", kind="select", default=3,
        options=_WEEKDAYS, group="queue_retry", section="queue", layout="row",
        help="After the backoff tiers are exhausted, a persistently-unfindable track "
             "is re-searched <strong>once per week</strong> on this day — default "
             "<strong>Thursday</strong>, the evening before Friday's release day when "
             "fresh uploads appear. The item still returns to the queue automatically.",
    ),
    ConfigField(
        key="miss_retry_time", id="queue_miss_retry_time",
        label="Search Miss Retry Time (UTC)", kind="text", default="18:00",
        group="queue_retry", section="queue", layout="row",
        help="Clock (00:00–23:59, UTC) for the weekly miss retry. "
             "Default: <strong>18:00</strong>. If today is the retry day and the time "
             "has already passed, the retry moves to next week.",
    ),
    ConfigField(
        key="search_max_wait_seconds", id="queue_search_max_wait_seconds",
        label="Primary Search Wait (seconds)", kind="number", default=60,
        min=1, max=600, step=1, group="queue_search_tuning", section="queue",
        layout="row",
        help="Ceiling for the <strong>first</strong> query of a track (full artist – "
             "title). Polling stops as soon as slskd reports the search complete. "
             "Default: <strong>60</strong>",
    ),
    ConfigField(
        key="fallback_search_max_wait_seconds",
        id="queue_fallback_search_max_wait_seconds",
        label="Fallback Search Wait (seconds)", kind="number", default=20,
        min=1, max=300, step=1, group="queue_search_tuning", section="queue",
        layout="row",
        help="Ceiling for every <strong>alternative</strong> query (dropped words, "
             "bare title…). Kept short — up to 20 fallbacks per track, and each full "
             "wait adds up. Default: <strong>20</strong>",
    ),
    ConfigField(
        key="search_empty_abort_seconds", id="queue_search_empty_abort_seconds",
        label="Stop Empty Search After (seconds)", kind="number", default=30,
        min=0, max=600, step=1, group="queue_search_tuning", section="queue",
        layout="row",
        help="A search that has streamed <strong>zero results</strong> for this long is "
             "cancelled and the next query is tried, instead of waiting out the "
             "ceiling. <strong>0 disables</strong>. Default: <strong>30</strong>",
    ),
    ConfigField(
        key="search_empty_shrink_after", id="queue_search_empty_shrink_after",
        label="Shrink Waits After N Empty Queries", kind="number", default=4,
        min=0, max=20, step=1, group="queue_search_tuning", section="queue",
        layout="row",
        help="After this many <strong>consecutive empty</strong> queries, the remaining "
             "fallbacks wait only the Shrunken Wait. <strong>0 disables</strong>. "
             "Default: <strong>4</strong>",
    ),
    ConfigField(
        key="search_shrunken_wait_seconds",
        id="queue_search_shrunken_wait_seconds",
        label="Shrunken Wait (seconds)", kind="number", default=8,
        min=1, max=120, step=1, group="queue_search_tuning", section="queue",
        layout="row",
        help="The reduced wait used once the shrink threshold is hit. Combined with "
             "the empty-search abort this is what takes a hopeless track from ~9 "
             "minutes of searching down to ~2-3. Default: <strong>8</strong>",
    ),
    ConfigField(
        key="auto_restart.cooldown_seconds",
        id="queue_auto_restart_cooldown_seconds",
        label="Cooldown Between Auto-Restarts (seconds)", kind="number",
        default=300, min=30, max=86400, step=1, group="queue_auto_restart",
        section="queue", layout="row",
        help="Minimum gap between <strong>automatic</strong> restarts, so a problem "
             "that makes every cycle fail cannot turn into a restart loop. Minimum: "
             "<strong>30</strong>. Default: <strong>300</strong>",
    ),
    ConfigField(
        key="auto_restart.enabled", id="queue_auto_restart_enabled",
        label="Restart the Processor Automatically When It Stops", kind="bool",
        default=True, group="queue_auto_restart", section="queue",
        layout="row-switch",
        help="On by default. Turn this off if you would rather restart the processor "
             "yourself — the Restart button on the Downloads page keeps working either "
             "way.",
    ),
)

#: Downloads → Scheduled Scans card (``scheduler.jobs.*``).
_SCHEDULER_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="jobs.library_sync.interval_minutes",
        id="scheduler_library_sync_interval_minutes",
        label="Library Sync Interval (minutes)", kind="number", default=360,
        min=0, max=10080, step=1, group="scheduler_jobs", section="scheduler",
        layout="row-wide",
        help="Re-imports new and changed Navidrome rows so the library stays in step. "
             "<strong>0 = never</strong> (equivalent to unticking <strong>Auto "
             "Import</strong> on the Watcher Service card). Default: "
             "<strong>360</strong> (6 h)",
    ),
    ConfigField(
        key="jobs.popularity_scan.interval_minutes",
        id="scheduler_popularity_scan_interval_minutes",
        label="Popularity Scan Interval (minutes)", kind="number", default=1440,
        min=0, max=10080, step=1, group="scheduler_jobs", section="scheduler",
        layout="row-wide",
        help="Runs the <strong>Popularity</strong> mode only — never Finalise, "
             "Metadata, Singles or Essentia. <strong>0 = never</strong>. "
             "Default: <strong>1440</strong> (24 h)",
    ),
    ConfigField(
        key="jobs.navidrome_import.interval_minutes",
        id="scheduler_navidrome_import_interval_minutes",
        label="Navidrome Import Interval (minutes)", kind="number", default=240,
        min=0, max=10080, step=1, group="scheduler_jobs", section="scheduler",
        layout="row-wide",
        help="Runs the same <strong>Import</strong> as the dashboard button, so "
             "<code>tracks</code> follows your library on its own. <strong>0 = "
             "never.</strong> Default: <strong>240</strong> (4 h).",
    ),
)

#: Downloads tab → scheduler/automation flags and scan behaviour (features.*).
_FEATURE_FIELDS = _FEATURE_FIELDS + (
    ConfigField(
        key="retry_scheduler.interval_seconds", id="retry_scheduler_interval",
        label="Retry Interval (seconds)", kind="number", default=60,
        min=10, max=7200, step=1, group="scheduler_retry", section="features",
        layout="row",
        help="Retry checks run inside the queue processor tick (Watcher Scan "
             "Interval). This value is the requested cadence (10-7200s, default 60); "
             "the effective check rate follows the processor schedule.",
    ),
    ConfigField(
        key="retry_scheduler.auto_start", id="retry_scheduler_enabled",
        label="Auto-Start on Boot", kind="bool", default=True,
        group="scheduler_retry", section="features", layout="row-switch",
        help="Master toggle: when off, failed downloads are never retried "
             "automatically (manual Retry buttons still work).",
    ),
    ConfigField(
        key="download_queue_cleanup_scheduler.interval_minutes",
        id="queue_cleanup_scheduler_interval_minutes",
        label="Cleanup Interval (minutes)", kind="number", default=60,
        min=5, max=10080, step=1, group="cleanup_scheduler", section="features",
        layout="row",
        help="How often automatic cleanup runs (5 to 10080 minutes)",
    ),
    ConfigField(
        key="download_queue_cleanup_scheduler.enabled",
        id="queue_cleanup_scheduler_enabled",
        label="Enable Auto Queue Cleanup", kind="bool", default=True,
        group="cleanup_scheduler", section="features", layout="row-switch",
        help="Starts automatically with the app and follows the configured interval",
    ),
    ConfigField(
        key="upcoming_releases_scan_enabled", id="upcoming_releases_scan_enabled",
        label="Enable Automatic Upcoming Releases Scans", kind="bool",
        default=True, group="upcoming_automation", section="features",
        layout="row-switch", help="",
    ),
    ConfigField(
        key="upcoming_releases_purge_days", id="upcoming_releases_purge_days",
        label="Stale Purge (days)", kind="number", default=30,
        min=1, max=365, step=1, group="upcoming_automation",
        section="features", layout="row",
        help="Releases older than this are removed each daily cycle unless "
             "bookmarked, queued or imported.",
    ),
    ConfigField(
        key="upcoming_releases_lookback_days", id="upcoming_releases_lookback_days",
        label="Show Last (days)", kind="number", default=28,
        min=0, max=365, step=1, group="upcoming_automation",
        section="features", layout="row",
        help="How far back the Upcoming Releases table shows. <strong>28 days = the "
             "last 4 weeks.</strong>",
    ),
    ConfigField(
        key="upcoming_releases_lookahead_days", id="upcoming_releases_lookahead_days",
        label="Show Next (days)", kind="number", default=14,
        min=0, max=365, step=1, group="upcoming_automation",
        section="features", layout="row",
        help="How far ahead the Upcoming Releases table shows. <strong>14 days = the "
             "next 2 weeks.</strong>",
    ),
    ConfigField(
        key="daily_musicbrainz_release_scan_enabled",
        id="daily_musicbrainz_release_scan_enabled",
        label="Enable Daily MusicBrainz Artist Release Refresh", kind="bool",
        default=True, group="daily_mb", section="features", layout="row-switch",
        help="",
    ),
    ConfigField(
        key="daily_musicbrainz_release_lookback_days",
        id="daily_musicbrainz_release_lookback_days",
        label="Lookback (days)", kind="number", default=42,
        min=1, max=365, step=1, group="daily_mb", section="features",
        layout="row",
        help="How far back to look for recently released albums when building "
             "\"recent\" dashboard cards.",
    ),
    ConfigField(
        key="daily_musicbrainz_release_lookahead_days",
        id="daily_musicbrainz_release_lookahead_days",
        label="Lookahead (days)", kind="number", default=120,
        min=1, max=365, step=1, group="daily_mb", section="features",
        layout="row",
        help="How far ahead to look for announced/upcoming releases when building "
             "\"upcoming\" dashboard cards.",
    ),
    ConfigField(
        key="daily_musicbrainz_release_max_artists",
        id="daily_musicbrainz_release_max_artists",
        label="Max Artists / Run", kind="number", default=5000,
        min=1, max=5000, step=1, group="daily_mb", section="features",
        layout="row",
        help="Cap on how many artists are queried per daily cycle — raise for large "
             "libraries, lower to save API quota.",
    ),
    ConfigField(
        key="daily_musicbrainz_release_per_artist_limit",
        id="daily_musicbrainz_release_per_artist_limit",
        label="Releases / Artist", kind="number", default=100,
        min=10, max=250, step=1, group="daily_mb", section="features",
        layout="row",
        help="Max releases fetched per artist per run.",
    ),
    ConfigField(
        key="daily_musicbrainz_release_global_limit",
        id="daily_musicbrainz_release_global_limit",
        label="Global Discovery Limit", kind="number", default=200,
        min=0, max=300, step=1, group="daily_mb", section="features",
        layout="row",
        help="Upcoming releases found from ANY artist (not just your collection). "
             "Searched in date buckets and split across albums and EPs, nearest release "
             "first. Set 0 to disable.",
    ),
    ConfigField(
        key="daily_musicbrainz_release_include_singles",
        id="daily_musicbrainz_release_include_singles",
        label="Include Singles in Upcoming Discovery", kind="bool",
        default=False, group="daily_mb", section="features",
        layout="row-switch",
        help="Include Single release groups alongside Albums and EPs. Off by "
             "default because singles outnumber albums and dominate the table.",
    ),
)

#: Scan-behaviour fields: the page JS collects these by ``.feature-field`` +
#: ``name="feature_<key>"``, so both attributes are carried on the schema.
def _scan_feature(
    key: str, label: str, default, *, kind: str = "number",
    min: float | None = None, max: float | None = None,
    options: tuple[tuple[str, str], ...] = (),
    help: str = "",
) -> ConfigField:
    return ConfigField(
        key=key, id=f"feature_{key}", label=label, kind=kind, default=default,
        min=min, max=max, step=1 if kind == "number" else None,
        group="scan_behaviour", section="features", layout="row",
        options=options, css_class="feature-field", name=f"feature_{key}",
        help=help,
    )


_SCAN_BEHAVIOUR_FIELDS: tuple[ConfigField, ...] = (
    _scan_feature(
        "album_skip_days", "Full Scan Rescan Window (days)", 7, min=0, max=365,
        help="Albums scanned by a <strong>full scan</strong> within this many days "
             "are skipped. Set to <strong>0 to always rescan</strong>. "
             "Default: <strong>7</strong>",
    ),
    _scan_feature(
        "popularity_skip_days", "Popularity Scan Window (days)", 7, min=0, max=365,
        help="Albums re-scored by the <strong>Popularity</strong> scan option within "
             "this many days are skipped. Set to <strong>0 to always run</strong>. "
             "Default: <strong>7</strong>",
    ),
    _scan_feature(
        "singles_skip_days", "Singles Scan Window (days)", 7, min=0, max=365,
        help="Albums whose <strong>Singles</strong> scan ran within this many days "
             "are skipped. Set to <strong>0 to always run</strong>. "
             "Default: <strong>7</strong>",
    ),
    _scan_feature(
        "genre_skip_days", "Genre Scan Window (days)", 7, min=0, max=365,
        help="Albums whose <strong>Genres</strong> scan ran within this many days "
             "are skipped. Default: <strong>7</strong>",
    ),
    _scan_feature(
        "musicbrainz_genre_skip_days", "MusicBrainz Genre Window (days)", 30,
        min=0, max=365,
        help="Tracks whose <strong>MusicBrainz</strong> genre lookup ran within "
             "this many days are skipped. Set to <strong>0 to always query</strong>. "
             "Independent of the Metadata scan window. Default: <strong>30</strong>",
    ),
    _scan_feature(
        "discogs_genre_skip_days", "Discogs Genre Window (days)", 30,
        min=0, max=365,
        help="Tracks whose <strong>Discogs</strong> genre lookup ran within this "
             "many days are skipped. Set to <strong>0 to always query</strong>. "
             "Independent of the Metadata scan window. Default: <strong>30</strong>",
    ),
    _scan_feature(
        "cover_detection_recheck_days", "Cover Detection Window (days)", 90,
        min=0, max=365,
        help="Legacy cover recheck window. Non-forced scans now skip tracks with "
             "a successfully completed cover verdict regardless of its age; "
             "forced cover detection rechecks them. "
             "Independent of the Metadata scan window. Default: <strong>90</strong>",
    ),
    _scan_feature(
        "forced_finalise_skip_days", "Forced Finalise Minimum Interval (days)", 0,
        min=0, max=365,
        help="Even a <strong>forced</strong> finalise pass skips an album finalised "
             "within this many days. Set to <strong>0 to always force</strong>. "
             "Default: <strong>0</strong>",
    ),
    _scan_feature(
        "forced_singles_skip_days", "Forced Singles Minimum Interval (days)", 0,
        min=0, max=365,
        help="Even a <strong>forced</strong> singles pass skips an album checked "
             "within this many days. Set to <strong>0 to always force</strong>. "
             "Default: <strong>0</strong>",
    ),
    _scan_feature(
        "metadata_skip_days", "Metadata Scan Window (days)", 7, min=0, max=365,
        help="Albums whose <strong>Metadata</strong> scan ran within this many days "
             "are skipped. Set to <strong>0 to always run</strong>. "
             "Default: <strong>7</strong>",
    ),
    _scan_feature(
        "old_album_age_months", "Old Album Age Threshold (months)", 48,
        min=1, max=600,
        help="Albums released before this age (in months) are <strong>old "
             "albums</strong> and use the longer old-album windows below. "
             "Default: <strong>48</strong>",
    ),
    _scan_feature(
        "album_old_album_skip_days", "Full Scan Old-Album Window (days)", 30,
        min=0, max=365,
        help="Old albums skipped by a <strong>full scan</strong> for this many days. "
             "Default: <strong>30</strong>",
    ),
    _scan_feature(
        "popularity_old_album_skip_days",
        "Popularity Old-Album Window (days)", 30, min=0, max=365,
        help="Old albums re-scored by the <strong>Popularity</strong> scan for this "
             "many days. Default: <strong>30</strong>",
    ),
    _scan_feature(
        "singles_old_album_skip_days", "Singles Old-Album Window (days)", 30,
        min=0, max=365,
        help="Old albums whose <strong>Singles</strong> scan ran for this many days. "
             "Default: <strong>30</strong>",
    ),
    _scan_feature(
        "metadata_old_album_skip_days", "Metadata Old-Album Window (days)", 30,
        min=0, max=365,
        help="Old albums whose <strong>Metadata</strong> scan ran for this many days. "
             "Default: <strong>30</strong>",
    ),
    _scan_feature(
        "missing_release_tracklist_limit",
        "Missing-Release Tracklists per Artist", 10, min=0, max=200,
        help="Missing releases per artist whose <strong>tracklist</strong> is fetched "
             "and cached in the background by the missing-releases sweep. Set to "
             "<strong>0 to disable</strong>. Default: <strong>10</strong>",
    ),
    _scan_feature(
        "prefetch_cache_days", "Artist Prefetch Cache Window (days)", 7,
        min=0, max=365,
        help="How long an artist's <strong>prefetched</strong> data stays fresh before "
             "a non-forced scan re-fetches it. Set to <strong>0 to always "
             "re-fetch</strong>. Default: <strong>7</strong>",
    ),
    _scan_feature(
        "album_skip_min_tracks", "Minimum Tracks for Album Skip Check", 1,
        min=1, max=100,
        help="Albums below this track count are not treated as valid albums by the "
             "skip check. Default: <strong>1</strong>",
    ),
    _scan_feature(
        "skip_unchanged_albums", "Skip Unchanged Albums", True, kind="select",
        options=(("true", "True"), ("false", "False")),
        help="Skip albums whose tracks are all already scored and singles-assessed, "
             "even inside the window. Default: <strong>True</strong>",
    ),
    _scan_feature(
        "run_singles_on_skipped_albums",
        "Run Singles Detection on Skipped Albums", False, kind="select",
        options=(("true", "True"), ("false", "False")),
        help="An already-scanned album is still visited when any track has "
             "<strong>no</strong> singles verdict. Off by default: it costs "
             "Discogs/MusicBrainz calls.",
    ),
    _scan_feature(
        "genre_cleanup_during_scans", "Clean Up Stored Genres During Scans", True,
        kind="select", options=(("true", "True"), ("false", "False")),
        help="Re-canonicalise the stored Final Genres of every album the scan "
             "visits (casing, junk tokens, core/marker limits). This is a "
             "per-track rewrite, not a lookup — turn it off to let the scan "
             "skip it; the genre resync still cleans on demand. "
             "Default: <strong>True</strong>",
    ),
    _scan_feature(
        "cover_detection_enabled", "Flag Cover Songs During Scans", True,
        kind="select", options=(("true", "True"), ("false", "False")),
        help="MusicBrainz work-history lookup + \"(Artist Cover)\" renames. Turn off "
             "to skip the per-track cover pass entirely. Default: <strong>True</strong>",
    ),
    _scan_feature(
        "deep_genre_search", "Deep Genre Search (Discogs / MB fallback)", False,
        kind="select", options=(("true", "True"), ("false", "False")),
        help="During metadata scans, fetch genres from Discogs and fall back to "
             "MusicBrainz recording text search when the track has no MBIDs. Each "
             "genre-less track can cost up to 3 rate-limited API calls. Default: "
             "<strong>False</strong>",
    ),
    _scan_feature(
        "mature_track_min_age_years", "Mature Track Freeze Cutoff (years)", 2,
        min=1, max=50,
        help="Tracks at or above this age keep their existing Last.fm-backed "
             "popularity unless listener data is missing. Default: <strong>2</strong>",
    ),
)

_QUEUE_FIELDS = _QUEUE_MATCHING_FIELDS + _QUEUE_EXTRA_FIELDS
_FEATURE_FIELDS = _FEATURE_FIELDS + _SCAN_BEHAVIOUR_FIELDS

#: Star Rating Engine V2. The page card is intentionally split into groups so
#: the rules read in the same order as the engine: signal -> age -> album ->
#: 5★ -> 4★ -> caps -> versions -> compilations -> Essential.
_RATING_V2_FIELDS: tuple[ConfigField, ...] = (
    ConfigField(
        key="provider.name", id="rating_v2_provider",
        label="Popularity Provider", kind="select", default="listenbrainz",
        group="engine", section="rating_v2",
        options=(("listenbrainz", "ListenBrainz"),),
        help="V2 uses ListenBrainz listens and users. Last.fm is not required.",
    ),
    ConfigField(
        key="signal.listens_weight", id="rating_v2_listens_weight",
        label="Listens Weight", kind="number", default=0.70,
        min=0, max=1, step=0.01, group="signal", section="rating_v2", layout="row",
        help="Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="signal.users_weight", id="rating_v2_users_weight",
        label="Users Weight", kind="number", default=0.30,
        min=0, max=1, step=0.01, group="signal", section="rating_v2", layout="row",
        help="Prevents a handful of repeat listeners from defining popularity. "
             "Default: <strong>0.30</strong>.",
    ),
    # ── Single evidence weights (SPEC §12) ───────────────────────────────
    # Replaces the V1 per-source confidence DROPDOWNS. V2 scores evidence
    # numerically; a dropdown could only express an ordering.
    ConfigField(
        key="single_evidence.musicbrainz_exact_single_rg",
        id="rating_v2_se_mb", label="MusicBrainz Single Release Group",
        kind="number", default=0.50, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="Exact release-group primary type Single. Default: <strong>0.50</strong>.",
    ),
    ConfigField(
        key="single_evidence.same_recording_mbid",
        id="rating_v2_se_recording", label="Same Recording MBID",
        kind="number", default=0.15, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="The single releases the same recording as this track. "
             "Default: <strong>0.15</strong>.",
    ),
    ConfigField(
        key="single_evidence.same_canonical_song",
        id="rating_v2_se_canonical", label="Same Canonical Song",
        kind="number", default=0.08, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="Transitional artist+title identity match. "
             "Default: <strong>0.08</strong>.",
    ),
    ConfigField(
        key="single_evidence.discogs_exact_single",
        id="rating_v2_se_discogs", label="Discogs Exact Single",
        kind="number", default=0.20, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="A Discogs release typed Single. Default: <strong>0.20</strong>.",
    ),
    ConfigField(
        key="single_evidence.discogs_video_exact_title",
        id="rating_v2_se_video_exact", label="Discogs Video — Exact Title",
        kind="number", default=0.08, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="Default: <strong>0.08</strong>.",
    ),
    ConfigField(
        key="single_evidence.discogs_video_official",
        id="rating_v2_se_video_official", label="Discogs Video — Official",
        kind="number", default=0.12, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="Default: <strong>0.12</strong>.",
    ),
    ConfigField(
        key="single_evidence.discogs_video_fuzzy",
        id="rating_v2_se_video_fuzzy", label="Discogs Video — Fuzzy",
        kind="number", default=0.04, min=0, max=1, step=0.01,
        group="single_evidence", section="rating_v2", layout="row",
        help="Default: <strong>0.04</strong>.",
    ),
    ConfigField(
        key="coverage.artist_min", id="rating_v2_artist_coverage",
        label="Minimum Artist Coverage", kind="number", default=0.70,
        min=0, max=1, step=0.05, group="coverage", section="rating_v2", layout="row",
        help="Below this share of LB-backed tracks the artist is left unchanged. "
             "Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="coverage.album_min", id="rating_v2_album_coverage",
        label="Minimum Album Coverage", kind="number", default=0.70,
        min=0, max=1, step=0.05, group="coverage", section="rating_v2", layout="row",
        help="Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="coverage.album_tracks_min", id="rating_v2_album_tracks_min",
        label="Minimum Album Tracks", kind="number", default=3,
        min=1, step=1, group="coverage", section="rating_v2", layout="row",
        help="Albums smaller than this are not re-rated. Default: <strong>3</strong>.",
    ),
    ConfigField(
        key="coverage.preserve_existing_below_coverage",
        id="rating_v2_preserve_below_coverage",
        label="Preserve Below Coverage", kind="bool", default=True,
        group="coverage", section="rating_v2", layout="row-switch",
        help="Missing LB data is unknown, never zero. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="age_normalisation.enabled", id="rating_v2_age_enabled",
        label="Age Normalisation", kind="bool", default=True,
        group="age", section="rating_v2", layout="row-switch",
        help="Compare a track with same-age tracks before ranking it. "
             "Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="age_normalisation.method", id="rating_v2_age_method",
        label="Method", kind="select", default="rolling_cohort_median",
        group="age", section="rating_v2",
        options=(("rolling_cohort_median", "Rolling cohort median"),),
        help="Default: <strong>Rolling cohort median</strong>.",
    ),
    ConfigField(
        key="age_normalisation.minimum_tracks", id="rating_v2_age_minimum_tracks",
        label="Minimum Cohort Tracks", kind="number", default=100,
        min=1, step=10, group="age", section="rating_v2", layout="row",
        help="The age window widens until this many tracks are available. "
             "Default: <strong>100</strong>.",
    ),
    ConfigField(
        key="age_normalisation.windows_days", id="rating_v2_age_windows",
        label="Age Windows (days)", kind="csv", default=[60, 180, 365, 730],
        group="age", section="rating_v2",
        help="Comma-separated upper bounds. Default: <strong>60,180,365,730</strong>.",
    ),
    ConfigField(
        key="scoring.catalogue_weight", id="rating_v2_catalogue_weight",
        label="Catalogue Weight", kind="number", default=0.65,
        min=0, max=1, step=0.01, group="scoring", section="rating_v2", layout="row",
        help="Default: <strong>0.65</strong>.",
    ),
    ConfigField(
        key="scoring.album_weight", id="rating_v2_album_weight",
        label="Album Weight", kind="number", default=0.35,
        min=0, max=1, step=0.01, group="scoring", section="rating_v2", layout="row",
        help="Default: <strong>0.35</strong>.",
    ),
    ConfigField(
        key="five_star.catalogue_standout_min", id="rating_v2_five_catalogue",
        label="Catalogue Standout (5★)", kind="number", default=0.90,
        min=0, max=1, step=0.01, group="five_star", section="rating_v2", layout="row",
        help="Top 10% of the age-adjusted artist catalogue. Default: <strong>0.90</strong>.",
    ),
    ConfigField(
        key="five_star.high_single_catalogue_min", id="rating_v2_five_single",
        label="High-Confidence Single Catalogue", kind="number", default=0.70,
        min=0, max=1, step=0.01, group="five_star", section="rating_v2", layout="row",
        help="Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="five_star.album_standout_album_min", id="rating_v2_five_album",
        label="Album Standout Percentile", kind="number", default=0.80,
        min=0, max=1, step=0.01, group="five_star", section="rating_v2", layout="row",
        help="Default: <strong>0.80</strong>.",
    ),
    ConfigField(
        key="five_star.album_standout_catalogue_min",
        id="rating_v2_five_album_catalogue",
        label="Album Standout Catalogue", kind="number", default=0.70,
        min=0, max=1, step=0.01, group="five_star", section="rating_v2", layout="row",
        help="Required catalogue support for peak/solid/minor albums. "
             "Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="five_star.weak_album_catalogue_min",
        id="rating_v2_five_weak_album_catalogue",
        label="Weak Album Standout Catalogue", kind="number", default=0.90,
        min=0, max=1, step=0.01, group="five_star", section="rating_v2", layout="row",
        help="Weak albums need top-10% catalogue support. Default: <strong>0.90</strong>.",
    ),
    ConfigField(
        key="five_star.slots_normal", id="rating_v2_five_slots",
        label="Normal Album 5★ Slots", kind="number", default=3,
        min=0, step=1, group="five_star", section="rating_v2", layout="row",
        help="Ceiling, not a target. Default: <strong>3</strong>.",
    ),
    ConfigField(
        key="five_star.slots_peak", id="rating_v2_five_slots_peak",
        label="Peak Album 5★ Slots", kind="number", default=4,
        min=0, step=1, group="five_star", section="rating_v2", layout="row",
        help="Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="five_star.fill_slots", id="rating_v2_five_fill_slots",
        label="Fill Empty 5★ Slots", kind="bool", default=False,
        group="five_star", section="rating_v2", layout="row-switch",
        help="When on, unused 5★ slots are filled with the strongest remaining "
             "4★-quality tracks. Default: <strong>Off</strong> — slots are ceilings.",
    ),
    ConfigField(
        key="four_star.catalogue_min", id="rating_v2_four_catalogue",
        label="4★ Catalogue Minimum", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="four_star", section="rating_v2", layout="row",
        help="Upper 40% of the artist catalogue. Default: <strong>0.60</strong>.",
    ),
    ConfigField(
        key="four_star.album_min", id="rating_v2_four_album",
        label="4★ Album Minimum", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="four_star", section="rating_v2", layout="row",
        help="Upper 40% of the album. Default: <strong>0.60</strong>.",
    ),
    ConfigField(
        key="four_star.single_catalogue_min", id="rating_v2_four_single",
        label="Single 4★ Catalogue", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="four_star", section="rating_v2", layout="row",
        help="Default: <strong>0.60</strong>.",
    ),
    ConfigField(
        key="four_star.single_alternate_catalogue_min",
        id="rating_v2_four_single_alt_catalogue",
        label="Single Alternate Catalogue", kind="number", default=0.50,
        min=0, max=1, step=0.01, group="four_star", section="rating_v2", layout="row",
        help="Used with the alternate album minimum. Default: <strong>0.50</strong>.",
    ),
    ConfigField(
        key="four_star.single_alternate_album_min",
        id="rating_v2_four_single_alt_album",
        label="Single Alternate Album", kind="number", default=0.80,
        min=0, max=1, step=0.01, group="four_star", section="rating_v2", layout="row",
        help="Default: <strong>0.80</strong>.",
    ),
    ConfigField(
        key="base_curve.star_5_candidate", id="rating_v2_curve_five",
        label="5★ Candidate Score", kind="number", default=0.80,
        min=0, max=1, step=0.01, group="curve", section="rating_v2", layout="row",
        help="Default: <strong>0.80</strong>.",
    ),
    ConfigField(
        key="base_curve.star_4_candidate", id="rating_v2_curve_four",
        label="4★ Candidate Score", kind="number", default=0.65,
        min=0, max=1, step=0.01, group="curve", section="rating_v2", layout="row",
        help="Default: <strong>0.65</strong>.",
    ),
    ConfigField(
        key="base_curve.star_3", id="rating_v2_curve_three",
        label="3★ Score", kind="number", default=0.35,
        min=0, max=1, step=0.01, group="curve", section="rating_v2", layout="row",
        help="Default: <strong>0.35</strong>.",
    ),
    ConfigField(
        key="base_curve.star_2", id="rating_v2_curve_two",
        label="2★ Score", kind="number", default=0.12,
        min=0, max=1, step=0.01, group="curve", section="rating_v2", layout="row",
        help="Default: <strong>0.12</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.track_bands", id="rating_v2_track_bands",
        label="Upper-Tier Bands", kind="textarea",
        default="1-1:1,2-2:2,3-5:2,6-8:3,9-12:5,13-16:6,17-20:8",
        group="caps", section="rating_v2",
        help="Core-track range : max ordinary 4★+5★ tracks. One band per comma "
             "entry: <code>3-5:2</code>. A JSON list may also set "
             "max_5_normal, max_5_peak and single_exceptions per band. "
             "Default: <strong>1-1:1,2-2:2,3-5:2,6-8:3,9-12:5,13-16:6,17-20:8</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.band_5star",
        id="rating_v2_band_5star",
        label="Per-Band 5★ Ceilings and Single Exceptions", kind="textarea",
        default=("3-5:normal=1,peak=2,exceptions=0;" 
                 "6-8:normal=2,peak=3,exceptions=1;"
                 "9-12:normal=3,peak=4,exceptions=1;"
                 "13-16:normal=3,peak=4,exceptions=1;"
                 "17-20:normal=3,peak=4,exceptions=2"),
        group="bands_detail", section="rating_v2",
        help="One band per <code>;</code>: <code>9-12:normal=3,peak=4,exceptions=1</code>. "
             "<strong>normal</strong> and <strong>peak</strong> are the 5★ ceilings for a "
             "weak/normal album and a peak album; <strong>exceptions</strong> is how many "
             "single tracks may exceed the ordinary 4★+ budget. "
             "Default: 3-5:1/2/0, 6-8:2/3/1, 9-12:3/4/1, 13-16:3/4/1, 17-20:3/4/2.",
    ),    ConfigField(
        key="upper_tier_limits.large_album_min_tracks",
        id="rating_v2_large_min",
        label="Large Album Minimum", kind="number", default=21,
        min=1, step=1, group="caps", section="rating_v2", layout="row",
        help="Default: <strong>21</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.large_album_ratio", id="rating_v2_large_ratio",
        label="Large Album Ratio", kind="number", default=0.40,
        min=0, max=1, step=0.01, group="caps", section="rating_v2", layout="row",
        help="Default: <strong>0.40</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.large_album_maximum", id="rating_v2_large_max",
        label="Large Album Absolute Max", kind="number", default=10,
        min=0, step=1, group="caps", section="rating_v2", layout="row",
        help="Default: <strong>10</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.max_5_normal", id="rating_v2_large_max_5_normal",
        label="Large Album 5★ (Normal)", kind="number", default=3,
        min=0, step=1, group="caps", section="rating_v2", layout="row",
        help="5★ ceiling for a 21+ track album that is not peak. Default: <strong>3</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.max_5_peak", id="rating_v2_large_max_5_peak",
        label="Large Album 5★ (Peak)", kind="number", default=4,
        min=0, step=1, group="caps", section="rating_v2", layout="row",
        help="5★ ceiling for a peak 21+ track album. Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.single_exceptions",
        id="rating_v2_single_exceptions",
        label="Single Exceptions", kind="number", default=2,
        min=0, step=1, group="caps", section="rating_v2", layout="row",
        help="Legitimate singles that may exceed the ordinary cap. Default: <strong>2</strong>.",
    ),
    ConfigField(
        key="upper_tier_limits.single_exceptions_enabled",
        id="rating_v2_single_exceptions_enabled",
        label="Allow Single Exceptions", kind="bool", default=True,
        group="caps", section="rating_v2", layout="row-switch",
        help="Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="live.version_sensitive_matching", id="rating_v2_live_matching",
        label="Version-Sensitive Matching", kind="bool", default=True,
        group="live", section="rating_v2", layout="row-switch",
        help="Live/remix/acoustic/demo are never matched to studio popularity. "
             "Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="live.max_stars", id="rating_v2_live_max_stars",
        label="Live Maximum Stars", kind="number", default=4,
        min=1, max=5, step=1, group="live", section="rating_v2", layout="row",
        help="Hard ceiling for a genuine live recording, applied after every "
             "promotion/inheritance. Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="legacy_frozen.migrate", id="rating_v2_legacy_frozen_migrate",
        label="Migrate Legacy Frozen Ratings", kind="bool", default=True,
        group="engine", section="rating_v2", layout="row-switch",
        help="A file/Navidrome rating is not a user choice. When on, V2 "
             "recalculates legacy/automatic frozen rows. Genuine user ratings "
             "(rating_source = user) stay exempt. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="apply.persist_diagnostics", id="rating_v2_apply_diagnostics",
        label="Rewrite Diagnostics on Apply", kind="bool", default=True,
        group="apply", section="rating_v2", layout="row-switch",
        help="Off skips the whole-catalogue diagnostics update — the biggest "
             "single speed-up. Stored diagnostics then remain from the last "
             "preview. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="apply.write_file_tags", id="rating_v2_apply_file_tags",
        label="Write File Tags on Apply", kind="bool", default=True,
        group="apply", section="rating_v2", layout="row-switch",
        help="One read-modify-write per changed file. Off gives a database-only "
             "apply; the tags can be pushed by a later rescan/resync.",
    ),
    ConfigField(
        key="apply.sync_navidrome", id="rating_v2_apply_navidrome",
        label="Push Ratings to Navidrome on Apply", kind="bool", default=True,
        group="apply", section="rating_v2", layout="row-switch",
        help="One API call per changed track. Off keeps the apply DB-only.",
    ),
    ConfigField(
        key="apply.workers", id="rating_v2_apply_workers",
        label="File-Write Workers", kind="number", default=4,
        min=1, max=32, step=1, group="apply", section="rating_v2", layout="row",
        help="Parallel audio-file writers. Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="apply.write_batch_size", id="rating_v2_apply_batch",
        label="Write Batch Size", kind="number", default=500,
        min=100, max=5000, step=100, group="apply", section="rating_v2", layout="row",
        help="Rows per UPDATE. Larger is fewer round trips but holds locks longer. "
             "Default: <strong>500</strong> — the safe value for a large library on "
             "a memory-constrained PostgreSQL.",
    ),
    ConfigField(
        key="live.star_penalty", id="rating_v2_live_penalty",
        label="Live Star Penalty", kind="number", default=1,
        min=0, max=4, step=1, group="live", section="rating_v2", layout="row",
        help="Default: <strong>1</strong>.",
    ),
    ConfigField(
        key="compilations.actual_track_artist_catalogue",
        id="rating_v2_comp_actual_artist",
        label="Use Track Artist Catalogue", kind="bool", default=True,
        group="compilations", section="rating_v2", layout="row-switch",
        help="Never build a catalogue for Various Artists. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="compilations.inherit_canonical_rating",
        id="rating_v2_comp_inherit",
        label="Inherit Canonical Rating", kind="bool", default=True,
        group="compilations", section="rating_v2", layout="row-switch",
        help="Generic compilations copy the original studio rating. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="compilations.generic_may_promote",
        id="rating_v2_comp_generic_promote",
        label="Generic Compilations May Promote", kind="bool", default=False,
        group="compilations", section="rating_v2", layout="row-switch",
        help="Default: <strong>Off</strong>.",
    ),
    ConfigField(
        key="compilations.ranked_enabled", id="rating_v2_comp_ranked",
        label="Ranked Compilation Evidence", kind="bool", default=True,
        group="compilations", section="rating_v2", layout="row-switch",
        help="Ranked lists such as Triple J Hottest 100. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="compilations.ranked_max_promotion",
        id="rating_v2_comp_ranked_promotion",
        label="Ranked Maximum Promotion", kind="number", default=1,
        min=0, max=4, step=1, group="compilations", section="rating_v2", layout="row",
        help="Default: <strong>1</strong> star.",
    ),
    ConfigField(
        key="compilations.ranked_five_star_catalogue_min",
        id="rating_v2_comp_ranked_five",
        label="Ranked 5★ Catalogue Minimum", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="compilations", section="rating_v2", layout="row",
        help="Default: <strong>0.60</strong>.",
    ),
    ConfigField(
        key="essential.min_stars", id="rating_v2_essential_min_stars",
        label="Essential Minimum Stars", kind="number", default=4,
        min=1, max=5, step=1, group="essential", section="rating_v2", layout="row",
        help="Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="essential.max_tracks", id="rating_v2_essential_max_tracks",
        label="Essential Maximum Tracks", kind="number", default=50,
        min=1, step=1, group="essential", section="rating_v2", layout="row",
        help="Maximum, never a target. Default: <strong>50</strong>.",
    ),
    ConfigField(
        key="essential.sort", id="rating_v2_essential_sort",
        label="Essential Order", kind="csv",
        default=[
            "catalogue_percentile_desc", "stars_desc", "album_percentile_desc",
            "adjusted_score_desc", "listenbrainz_users_desc",
        ],
        group="essential", section="rating_v2",
        help="Comma-separated fields. Default: catalogue percentile, stars, "
             "album percentile, adjusted score, LB users.",
    ),
    ConfigField(
        key="coverage.minimum_catalogue_tracks",
        id="rating_v2_min_catalogue_tracks",
        label="Minimum Catalogue Tracks", kind="number", default=8,
        min=1, step=1, group="coverage", section="rating_v2", layout="row",
        help="A catalogue smaller than this cannot create 5★. Default: <strong>8</strong>.",
    ),
    ConfigField(
        key="live.canonical_live_allows_unlimited",
        id="rating_v2_live_canonical_unlimited",
        label="Live-Only Originals Skip Penalty", kind="bool", default=True,
        group="live", section="rating_v2", layout="row-switch",
        help="A live-only original (No Leaf Clover) skips the live star penalty, "
             "but is still held to the Live Maximum Stars. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="live.override_five_catalogue_min",
        id="rating_v2_live_override_five",
        label="Live Override 5★ Catalogue", kind="number", default=0.70,
        min=0, max=1, step=0.01, group="live", section="rating_v2", layout="row",
        help="Recording-specific live evidence may relax the live penalty at this "
             "catalogue percentile, but never above the Live Maximum Stars. "
             "Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="live.override_four_catalogue_min",
        id="rating_v2_live_override_four",
        label="Live Override 4★ Catalogue", kind="number", default=0.60,
        min=0, max=1, step=0.01, group="live", section="rating_v2", layout="row",
        help="Default: <strong>0.60</strong>.",
    ),
    ConfigField(
        key="live.override_four_album_min",
        id="rating_v2_live_override_four_album",
        label="Live Override 4★ Album", kind="number", default=0.50,
        min=0, max=1, step=0.01, group="live", section="rating_v2", layout="row",
        help="Default: <strong>0.50</strong>.",
    ),
    ConfigField(
        key="various_artists.enabled", id="rating_v2_va_enabled",
        label="V2 Various Artists Mode", kind="bool", default=True,
        group="various_artists", section="rating_v2", layout="row-switch",
        help="Rate each VA track on its own absolute age-adjusted LB score. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="various_artists.require_album_artist",
        id="rating_v2_va_album_artist",
        label="VA Album Artist", kind="text", default="Various Artists",
        group="various_artists", section="rating_v2", layout="row",
        help="Album-artist value that activates VA mode.",
    ),
    ConfigField(
        key="various_artists.star_thresholds.star_5",
        id="rating_v2_va_star5", label="VA 5★ Score", kind="number", default=90.0,
        min=0, max=100, step=0.1, group="various_artists", section="rating_v2", layout="row",
        help="Absolute 0–100 threshold. Default: <strong>90</strong>.",
    ),
    ConfigField(
        key="various_artists.star_thresholds.star_4",
        id="rating_v2_va_star4", label="VA 4★ Score", kind="number", default=70.0,
        min=0, max=100, step=0.1, group="various_artists", section="rating_v2", layout="row",
        help="Default: <strong>70</strong>.",
    ),
    ConfigField(
        key="various_artists.star_thresholds.star_3",
        id="rating_v2_va_star3", label="VA 3★ Score", kind="number", default=40.0,
        min=0, max=100, step=0.1, group="various_artists", section="rating_v2", layout="row",
        help="Default: <strong>40</strong>.",
    ),
    ConfigField(
        key="various_artists.star_thresholds.star_2",
        id="rating_v2_va_star2", label="VA 2★ Score", kind="number", default=15.0,
        min=0, max=100, step=0.1, group="various_artists", section="rating_v2", layout="row",
        help="Default: <strong>15</strong>.",
    ),
    ConfigField(
        key="various_artists.singles.high_stars",
        id="rating_v2_va_high_single", label="VA HIGH Single Stars", kind="number", default=5,
        min=1, max=5, step=1, group="various_artists", section="rating_v2", layout="row",
        help="Default: <strong>5</strong>.",
    ),
    ConfigField(
        key="various_artists.singles.medium_stars",
        id="rating_v2_va_medium_single", label="VA MEDIUM Single Stars", kind="number", default=4,
        min=1, max=5, step=1, group="various_artists", section="rating_v2", layout="row",
        help="Hard maximum from medium single evidence. Default: <strong>4</strong>.",
    ),
    ConfigField(
        key="various_artists.singles.minimum_high_single_absolute",
        id="rating_v2_va_min_high_single_absolute",
        label="VA HIGH Single Minimum Absolute",
        kind="number", default=15.0, min=0, max=100, step=0.1,
        group="various_artists", section="rating_v2", layout="row",
        help="A high single cannot promote a VA track to 5★ below this absolute "
             "0–100 score; it holds at 4★ (HIGH_SINGLE_UNVERIFIED) instead. "
             "Default: <strong>15</strong>.",
    ),
    ConfigField(
        key="various_artists.missing_data.use_canonical_copy",
        id="rating_v2_va_use_canonical", label="VA Reuse Canonical Copy", kind="bool", default=True,
        group="various_artists", section="rating_v2", layout="row-switch",
        help="Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="various_artists.missing_data.preserve_existing",
        id="rating_v2_va_preserve", label="VA Preserve Existing Rating", kind="bool", default=True,
        group="various_artists", section="rating_v2", layout="row-switch",
        help="Missing provider data is unknown, never zero. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.enabled",
        id="rating_v2_sac_enabled", label="Single-Artist Compilation Mode", kind="bool", default=True,
        group="single_artist_compilations", section="rating_v2", layout="row-switch",
        help="Garage Inc./Greatest Hits: catalogue leads, album is secondary. Default: <strong>On</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.five_star_catalogue_min",
        id="rating_v2_sac_five", label="Compilation 5★ Catalogue", kind="number", default=0.70,
        min=0, max=1, step=0.01, group="single_artist_compilations", section="rating_v2", layout="row",
        help="Default: <strong>0.70</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.five_star_album_min",
        id="rating_v2_sac_five_album", label="Compilation 5★ Album Support", kind="number", default=0.40,
        min=0, max=1, step=0.01, group="single_artist_compilations", section="rating_v2", layout="row",
        help="Supporting evidence only; it does not veto a catalogue-strong track. Default: <strong>0.40</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.four_star_catalogue_min",
        id="rating_v2_sac_four", label="Compilation 4★ Catalogue", kind="number", default=0.40,
        min=0, max=1, step=0.01, group="single_artist_compilations", section="rating_v2", layout="row",
        help="Default: <strong>0.40</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.four_star_alternate_catalogue_min",
        id="rating_v2_sac_four_alt", label="Compilation 4★ Alternate Catalogue", kind="number", default=0.30,
        min=0, max=1, step=0.01, group="single_artist_compilations", section="rating_v2", layout="row",
        help="Used with the alternate album minimum. Default: <strong>0.30</strong>.",
    ),
    ConfigField(
        key="single_artist_compilations.four_star_alternate_album_min",
        id="rating_v2_sac_four_alt_album", label="Compilation 4★ Alternate Album", kind="number", default=0.80,
        min=0, max=1, step=0.01, group="single_artist_compilations", section="rating_v2", layout="row",
        help="Default: <strong>0.80</strong>.",
    ),
)

#: V1-only single-detection groups. V2 no longer uses these, and the Config
#: page has removed their cards; keeping them in SCHEMA only made the export and
#: render check advertise controls that no longer exist.
_V1_SINGLE_DETECTION_GROUPS = frozenset({
    "sd_standout", "score_adjustments", "compilation_ladder",
    "album_star_curve", "compilation_online", "star5", "star4", "star3",
    "star2", "sd_paths", "album_ratios", "va_guard",
})

#: Every field declared in this module, by section. The export/validation use
#: this; the template asks for one GROUP at a time.
SCHEMA: dict[str, tuple[ConfigField, ...]] = {
    "playlists": _PLAYLIST_FIELDS,
    "single_detection": tuple(
        field for field in _SINGLE_DETECTION_FIELDS
        if field.group not in _V1_SINGLE_DETECTION_GROUPS
    ),
    "rating_v2": _RATING_V2_FIELDS,
    "features": _FEATURE_FIELDS,
    "logging": _LOGGING_FIELDS,
    "album_save": _ALBUM_SAVE_FIELDS,
    "maintenance": _MAINTENANCE_FIELDS,
    "popularity": _POPULARITY_FIELDS,
    "matching": _MATCHING_FIELDS,
    "queue": _QUEUE_FIELDS,
    "lastfm": _LASTFM_FIELDS,
    "api_integrations": _API_FIELDS,
    "navidrome": _NAVIDROME_FIELDS,
    "wikidata": _WIKIDATA_FIELDS,
    "downloads": _DOWNLOADS_FIELDS,
    "tagging": _TAGGING_FIELDS,
    "filesystem": _FILESYSTEM_FIELDS,
    "essentia": _ESSENTIA_FIELDS,
    "metadata_update": _METADATA_UPDATE_FIELDS,
    "slskd": _SLSKD_FIELDS,
    "search": _SEARCH_FIELDS,
    "watcher": _WATCHER_FIELDS,
    "scheduler": _SCHEDULER_FIELDS,
}


_MISSING = object()


def _section_block(config: dict[str, Any] | None, section: str) -> dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    block = config.get(section)
    return block if isinstance(block, dict) else {}


def _lookup(block: dict[str, Any], dotted: str) -> Any:
    """Resolve a dotted key (``star_resync.write_file_tags``) in *block*."""
    current: Any = block
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def field_value(field: ConfigField, config: dict[str, Any] | None) -> Any:
    value = _lookup(_section_block(config, field.section), field.key)
    if value is _MISSING and field.fallback and isinstance(config, dict):
        value = config.get(field.fallback, _MISSING)
    return field.default if value is _MISSING else value


def _as_field_dict(field: ConfigField, config: dict[str, Any] | None) -> dict[str, Any]:
    value = field_value(field, config)
    if field.kind == "csv" and isinstance(value, (list, tuple)):
        value = ", ".join(str(part) for part in value)
    if field.kind == "select" and isinstance(value, bool):
        value = "true" if value else "false"
    return {
        "key": field.key,
        "id": field.id,
        "label": field.label,
        "kind": field.kind,
        "default": field.default,
        "value": value,
        "help": field.help,
        "group": field.group,
        "min": field.min,
        "max": field.max,
        "step": field.step,
        "layout": field.layout,
        "options": field.options,
        "css_class": field.css_class,
        "name": field.name,
        "onchange": field.onchange,
    }


def fields_for_group(
    group: str,
    config: dict[str, Any] | None,
    section: str = "playlists",
) -> list[dict[str, Any]]:
    """Rendered field dictionaries (current value resolved) for one card group."""
    return [
        _as_field_dict(field, config)
        for field in SCHEMA.get(section, ())
        if field.group == group
    ]


def schema_defaults() -> dict[str, Any]:
    """Nested shipped defaults for every declared section.

    Passed to ``build_config_export`` so ``changed_from_default`` can finally
    report drift for the migrated sections instead of always being empty.
    """
    out: dict[str, Any] = {}
    for section, fields in SCHEMA.items():
        block: dict[str, Any] = out.setdefault(section, {})
        for field in fields:
            parts = field.key.split(".")
            cursor = block
            for part in parts[:-1]:
                child = cursor.get(part)
                if not isinstance(child, dict):
                    child = {}
                    cursor[part] = child
                cursor = child
            cursor[parts[-1]] = field.default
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
            value = _lookup(block, field.key)
            if value is _MISSING:
                continue
            if field.kind == "bool":
                # Older page collectors emitted 1/0 for switch fields. They are
                # unambiguous booleans and existing config files contain them,
                # so accepting them here prevents an unrelated save (e.g.
                # turning Last.fm off) from being refused by a legacy value.
                if not isinstance(value, bool) and not (
                    isinstance(value, int) and value in (0, 1)
                ):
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
                if isinstance(value, bool):
                    value = "true" if value else "false"
                if str(value) not in allowed:
                    return (
                        f"{field.label}: {value!r} is not one of "
                        f"{', '.join(allowed)}"
                    )
                continue
            if field.kind == "csv":
                if not isinstance(value, (str, list, tuple)):
                    return f"{field.label} must be text or a list"
                # A comma-separated field must not smuggle an empty entry or an
                # unparseable list repr through a hand-edited YAML.
                if isinstance(value, (list, tuple)):
                    if any(str(part).strip() == "" for part in value):
                        return f"{field.label}: empty entry in the list"
                    continue
                text_value = str(value)
                if text_value.strip().startswith("["):
                    return (
                        f"{field.label}: use comma-separated values, not a list "
                        f"literal ({text_value!r})"
                    )
                if ",," in text_value:
                    return f"{field.label}: empty entry in the list"
                continue
            if field.kind == "text" and value is None:
                return f"{field.label} must not be null"
    return None

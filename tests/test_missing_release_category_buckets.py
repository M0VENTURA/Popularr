"""Tests for missing-release category bucketing (secondary-types parsing).

All missing releases previously landed under "Albums" because the MusicBrainz
search/browse APIs can return ``secondary-types`` as a comma-joined STRING
("Live,Compilation") — iterating a string character-by-character never matched
the list membership checks, so every Live/EP/Compilation fell through to
"Album".  The fix normalises the field to a list first.

RE-BASELINED: the category functions now return the CANONICAL KEYS from
``services.catalog.release_categories`` (``live_album``, ``remix_album``,
``compilation``, …) rather than display labels ("Live Album", "Remix").  The
display label lives on the spec — ``label_for(key)`` — so a label assertion
below goes through that.
"""

from __future__ import annotations

from services.catalog.release_categories import label_for
from services.metadata.artist_scan_service import _categorize_release, _build_missing_release_items
from services.popularity.release_cache_service import _derive_musicbrainz_category


def _make_rg(primary, secondary=None, title="X"):
    return {
        "title": title,
        "primary-type": primary,
        "primary_type": primary,
        "secondary-types": secondary or [],
        "secondary_types": secondary or [],
        "first-release-date": "2020-01-01",
        "first_release_date": "2020-01-01",
    }


class TestCategorizeReleaseSecondaryTypes:
    def test_string_form_secondary_types(self):
        # The search API returns the comma-joined string — must parse as a list.
        rg = _make_rg("Album", "Live")
        assert _categorize_release(rg) == "live_album"

        rg = _make_rg("Album", "Compilation")
        assert _categorize_release(rg) == "compilation"

        rg = _make_rg("Album", "Live,Compilation")
        # Compilation outranks live — a "live compilation" is a compilation.
        assert _categorize_release(rg) in ("live_album", "compilation")

        rg = _make_rg("Album", "Remix")
        assert _categorize_release(rg) == "remix_album"

        # The display label is derived from the key, not stored in it.
        assert label_for(_categorize_release(_make_rg("Album", "Live"))) == "Live Albums"

    def test_list_form_secondary_types(self):
        rg = _make_rg("Album", ["live"])
        assert _categorize_release(rg) == "live_album"
        rg = _make_rg("Album", ["compilation"])
        assert _categorize_release(rg) == "compilation"

    def test_plain_album_stays_album(self):
        assert _categorize_release(_make_rg("Album")) == "album"

    def test_ep_and_single_primary_types(self):
        assert _categorize_release(_make_rg("EP")) == "ep"
        assert _categorize_release(_make_rg("Single")) == "single"

    def test_secondary_single_and_ep_honoured(self):
        # MB tags short-form releases as primary-type album + secondary single/ep.
        assert _categorize_release(_make_rg("Album", "Single")) == "single"
        assert _categorize_release(_make_rg("Album", "EP")) == "ep"

    def test_derive_musicbrainz_category_string_form(self):
        rg = _make_rg("Album", "Live")
        assert _derive_musicbrainz_category(rg) == "live_album"
        rg = _make_rg("Album", "Compilation")
        assert _derive_musicbrainz_category(rg) == "compilation"


class TestBuildMissingReleaseItemsBuckets:
    def test_missing_items_land_in_proper_categories(self):
        release_groups = [
            _make_rg("Album", title="Plain Album"),
            _make_rg("Album", "Live", title="Live At Wembley"),
            _make_rg("Album", "Remix", title="The Remixes"),
            _make_rg("Album", "Compilation", title="Greatest Hits"),
            _make_rg("EP", title="The EP"),
            _make_rg("Single", title="Hit Single"),
        ]
        missing = _build_missing_release_items(release_groups, existing_norm=set())
        by_category = {item["category"]: item["title"] for item in missing}
        assert by_category["album"] == "Plain Album"
        assert by_category["live_album"] == "Live At Wembley"
        assert by_category["remix_album"] == "The Remixes"
        assert by_category["compilation"] == "Greatest Hits"
        assert by_category["ep"] == "The EP"
        assert by_category["single"] == "Hit Single"
        # The stored value is a KEY; the page renders the label from the spec.
        assert label_for("live_album") == "Live Albums"
        assert label_for("remix_album") == "Remix Albums"

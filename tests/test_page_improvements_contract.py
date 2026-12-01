"""Regression guards for the artist/album/track page improvements.

These pin behaviours that previously failed silently rather than a specific
implementation detail: a save that could not honour the lock checkbox, album
dismissals that returned after reload, and rebuild-era row markup drifting.
"""

from __future__ import annotations

import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


class TestTrackPageSave:
    def test_single_lock_is_not_forced_on(self) -> None:
        source = _read("routes/ui_routes.py")
        block = source[source.index("for field_name in flag_fields:"):]
        block = block[:block.index("if update_values:")]
        assert '"single_manual_override", True' not in block
        assert "if field_name not in form" in block

    def test_page_save_stamps_authority_and_requests_a_rescan(self) -> None:
        source = _read("routes/ui_routes.py")
        block = source[source.index("_authority_fields = {"):]
        block = block[:block.index("file_path = track.get", 0) if "file_path = track.get" in block else len(block)]
        assert "mark_local_tags_written_for_track_ids" in source
        assert 'request_rescan("track metadata save")' in source

    def test_manual_genres_do_not_write_file_tags(self) -> None:
        source = _read("routes/ui_routes.py")
        block = source[source.index("tags_to_write = build_tags_to_write_local(update_values)"):]
        block = block[:block.index("if tags_to_write:")]
        # The genre-family key set is the FILE PHASE's (the route imports it
        # under its public name now that no local alias is kept).
        assert "for _genre_field in FILE_GENRE_TAG_FIELDS" in block

    def test_full_form_posts_false_for_unchecked_boxes(self) -> None:
        html = _read("test_site/templates/Pages/track_detail.html")
        assert html.count('name="single_manual_override"') == 2
        assert html.count('name="is_live"') == 2
        # is_cover is detection-owned; a page save must not clear it.
        assert 'name="is_cover"' not in html

    def test_hero_uses_the_real_key_column(self) -> None:
        html = _read("test_site/templates/Pages/track_detail.html")
        assert "track.musical_key" not in html
        assert "track.key" in html


class TestAlbumPageSafety:
    def test_hide_missing_persists_the_dismissal(self) -> None:
        source = _read("test_site/static/js/pages/album.js")
        block = source[source.index("row.querySelector('.mb-hide-missing')"):]
        block = block[:block.index("return row;")]
        assert "/api/album/ignore-missing-track" in block
        assert "missing_id" in block

    def test_merge_never_auto_confirms(self) -> None:
        source = _read("test_site/static/js/pages/album.js")
        assert "}) : global.confirm(confirmMessage)" in source

    def test_injected_rows_match_the_five_column_table(self) -> None:
        source = _read("test_site/static/js/pages/album.js")
        assert 'colspan="6"' not in source
        assert 'colspan="5"' in source


class TestArtistPage:
    def test_download_action_is_guarded_when_modal_is_absent(self) -> None:
        source = _read("test_site/static/js/pages/artist.js")
        block = source[source.index("function openDownloadSearch"):]
        block = block[:block.index("function performQbitSearch")]
        assert "if (!modalEl)" in block
        assert "bootstrap.Modal(modalEl)" in block

    def test_dead_client_loaders_are_not_called(self) -> None:
        source = _read("test_site/static/js/pages/artist.js")
        init = source[source.index("DOMContentLoaded"):source.index("// Bio")]
        assert "loadArtistBio(artistName)" not in init
        assert "loadSinglesCount(artistName)" not in init
        assert "loadSimilarArtists(artistName)" not in init

    def test_artist_list_has_a_filter(self) -> None:
        html = _read("test_site/templates/Pages/artist_list.html")
        js = _read("test_site/static/js/pages/artists.js")
        assert 'id="artistSearchInput"' in html
        assert "artistSearchQuery" in js

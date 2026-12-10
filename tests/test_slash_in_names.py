"""Names containing "/" must not break links or file paths.

"/" is both a legal character in a title and the directory separator, so two
distinct things go wrong:

  * FILE PATHS — a name used as a path segment turned into extra directories
    ("Artist/2020 - Live/Die/01 …"), so the file was written where the album
    page never looked.
  * LINKS — an album/artist URL built by splitting on "/" resolves to the wrong
    artist/album/year.

The fixes are central: the path-component sanitizers strip both separators, and
links double-encode each segment (path_segment / encodePathSegment).
"""

from __future__ import annotations

import os
from urllib.parse import unquote

from helpers.normalization_service import sanitize_path
from services.downloads.download_organize_helpers import (
    _build_target_path,
    _sanitize_path_component,
)
from services.infrastructure.filesystem_service import sanitize_collection_segment


def test_path_component_strips_both_separators():
    assert "/" not in _sanitize_path_component("AC/DC")
    assert "\\" not in _sanitize_path_component(r"AC\DC")
    assert _sanitize_path_component("Live/Die") == "Live_Die"


def test_build_target_path_keeps_a_slash_name_in_one_segment(monkeypatch):
    import services.downloads.download_organize_helpers as helpers

    monkeypatch.setattr(
        helpers, "_read_track_file_name_format",
        lambda: "{album_artist}/{year} - {album}/{track_number}. {artist} - {title}",
    )
    path = _build_target_path(
        "/music", "AC/DC", 2020, "Live/Die", "AC/DC", "Highway", 1,
        "/downloads/song.flac", multi_disc=False,
    )
    normalised = path.replace("\\", "/")
    assert "Live/Die" not in normalised, "the album name split into a subdirectory"
    assert "Live_Die" in normalised and "AC_DC" in normalised


def test_sanitize_path_strips_the_separator():
    assert "/" not in sanitize_path("Live/Die")
    assert sanitize_path("Live/Die") == "Live_Die"


def test_collection_segment_strips_the_separator():
    assert "/" not in sanitize_collection_segment("Live/Die")


def test_album_href_double_encodes_each_segment():
    from routes.ui_routes import _album_href

    href = _album_href("AC/DC", "Live/Die")
    # Each slash is encoded TWICE so the ASGI decode cannot split it.
    assert href == "/album/AC%252FDC/Live%252FDie"
    # And the route's own unquote (after the ASGI decode) restores the name:
    # two decodes total — one by the server, one by the route.
    assert unquote(unquote(href)) == "/album/AC/DC/Live/Die"


def test_album_href_appends_a_scope():
    from routes.ui_routes import _album_href

    href = _album_href("Artist", "Album", "/2020")
    assert href == "/album/Artist/Album/2020"


def test_recent_album_row_does_not_use_url_for_for_the_album_link():
    """url_for with a path converter leaves slashes literal — the reported bug."""
    source = open(
        os.path.join(
            os.path.dirname(__file__), "..", "test_site", "templates",
            "components", "_recent_album_row.html",
        ),
        encoding="utf-8",
    ).read()
    assert "url_for('ui.album_detail'" not in source, (
        "the recent-album row still builds its link with url_for, which cannot "
        "encode a slash inside the artist/album name"
    )
    assert "path_segment" in source

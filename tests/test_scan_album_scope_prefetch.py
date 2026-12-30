"""Single-album scans must not run artist-wide metadata prefetch."""

from __future__ import annotations

import inspect

from services.popularity import scan_stage_runner as runner


def _prefetch_window() -> str:
    source = inspect.getsource(runner.run_scan)
    start = source.index("def _prefetch_artist_work")
    return source[start:]


def test_artist_metadata_refresh_is_gated_out_of_album_scoped_scans():
    window = _prefetch_window()
    gate = window.index("if not _singles_pass and not _album_scoped_scan:")
    release_prefetch = window.index("Release cache prefetch is needed")
    assert gate < window.index("refresh_similar_artists(artist, options)") < release_prefetch
    assert gate < window.index("_fetch_artist_metadata(artist)") < release_prefetch, (
        "album-scoped scan must not spend its prefetch budget on artist metadata"
    )


def test_album_scoped_popularity_prefetch_is_limited_to_this_album():
    window = _prefetch_window()
    assert "elif _album_scoped_scan:" in window
    idx = window.index("elif _album_scoped_scan:")
    assert "_prefetch_tracks = track_dicts" in window[idx:idx + 180]

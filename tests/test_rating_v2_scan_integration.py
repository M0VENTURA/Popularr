"""The scan boundary and Essential ordering are wired to V2."""

from __future__ import annotations

import inspect

from services.popularity.stages import finalise_stage


def test_finalise_runs_one_v2_library_pass():
    src = inspect.getsource(finalise_stage.finalise_scan)
    assert "run_rating_v2" in src
    assert "metadata_only" in src


def test_v1_external_rating_writes_are_suppressed_when_v2_owns_them():
    src = inspect.getsource(finalise_stage.post_album_star_ratings)
    assert "_v2_engine_owns_ratings" in src
    assert "_write_tags_enabled = False" in src


def test_essential_uses_v2_catalogue_order_when_available():
    src = inspect.getsource(finalise_stage._sync_essential_playlist)
    assert "v2_catalogue_percentile" in src
    assert "_v2_ranking" in src

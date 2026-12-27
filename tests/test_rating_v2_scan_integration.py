"""The scan boundary and Essential ordering are wired to V2."""

from __future__ import annotations

import inspect

from services.popularity.stages import finalise_stage


def test_finalise_runs_one_v2_library_pass():
    src = inspect.getsource(finalise_stage.finalise_scan)
    assert "run_rating_v2" in src
    assert "metadata_only" in src


def test_v1_scan_rating_pass_is_skipped_when_v2_is_enabled():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    runner = (root / "services/popularity/scan_stage_runner.py").read_text(encoding="utf-8")
    assert "Rating Engine V2 owns the final stars" in runner
    assert "get_rating_v2_config().get(\"enabled\")" in runner


def test_finalise_skips_v1_rating_fallback_when_v2_ran():
    src = inspect.getsource(finalise_stage.finalise_scan)
    assert "if _v2_active:" in src
    assert "do not run V1's rating rules" in src
    assert "V1 fallback is disabled" in src, (
        "a V2 failure must not silently re-rate with V1"
    )
    failure_block = src[src.index("Rating V2 scan pass failed"):][:700]
    assert "_v2_active = False" not in failure_block, (
        "V2 failure must not hand the final stars back to V1"
    )


def test_album_relative_normalization_runs_before_the_v2_early_return():
    """The legacy ``popularity`` column stays album-relative under V2."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    source = (root / "services/popularity/scan_stage_runner.py").read_text(encoding="utf-8")
    post_at = source.index("def _post_album_stars(")
    v2_at = source.index("if _v2_enabled:", post_at)
    norm_at = source.index("_apply_album_relative_normalization(", post_at)
    assert norm_at < v2_at


def test_v1_external_rating_writes_are_suppressed_when_v2_owns_them():
    src = inspect.getsource(finalise_stage.post_album_star_ratings)
    assert "_v2_engine_owns_ratings" in src
    assert "_write_tags_enabled = False" in src


def test_essential_uses_v2_catalogue_order_when_available():
    src = inspect.getsource(finalise_stage._sync_essential_playlist)
    assert "v2_catalogue_percentile" in src
    assert "_v2_ranking" in src

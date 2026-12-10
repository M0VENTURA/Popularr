"""Rating V2 config surface and engine selection."""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config


def test_defaults_are_v2_on_and_parse_the_bands():
    cfg = get_rating_v2_config({"rating_v2": {}})
    assert cfg["enabled"] is True
    assert cfg["signal"]["listens_weight"] == 0.70
    bands = cfg["upper_tier_limits"]["track_bands"]
    assert next(b for b in bands if b["min_tracks"] == 3) == {
        "min_tracks": 3, "max_tracks": 5, "max_4plus": 2,
        "max_5_normal": 1, "max_5_peak": 2, "single_exceptions": 0,
    }


def test_rollback_switch_and_compact_band_override():
    cfg = get_rating_v2_config({
        "rating_v2": {
            "enabled": False,
            "upper_tier_limits": {"track_bands": "3-5:1,6-8:2"},
        }
    })
    # V2 cannot be rolled back: an old `enabled: false` is ignored.
    assert cfg["enabled"] is True
    bands = cfg["upper_tier_limits"]["track_bands"]
    assert [
        (b["min_tracks"], b["max_tracks"], b["max_4plus"]) for b in bands
    ] == [(3, 5, 1), (6, 8, 2)]
    # Per-band 5★/exception limits are filled from the shipped defaults so a
    # compact override cannot fall back to the GLOBAL slot counts.
    assert bands[0]["max_5_normal"] == 1 and bands[0]["single_exceptions"] == 0


def test_apply_performance_defaults_and_overrides():
    cfg = get_rating_v2_config({"rating_v2": {}})
    apply_cfg = cfg["apply"]
    assert apply_cfg["write_file_tags"] is True
    assert apply_cfg["sync_navidrome"] is True
    assert apply_cfg["persist_diagnostics"] is True
    assert apply_cfg["workers"] == 4
    # 500 (not 2000): each UPDATE transaction is kept short enough to commit
    # between other writers on a large, memory-constrained database.
    assert apply_cfg["write_batch_size"] == 500

    fast = get_rating_v2_config({
        "rating_v2": {
            "apply": {
                "write_file_tags": False,
                "sync_navidrome": False,
                "persist_diagnostics": False,
                "write_batch_size": 5000,
            }
        }
    })["apply"]
    assert fast["write_file_tags"] is False
    assert fast["persist_diagnostics"] is False
    assert fast["write_batch_size"] == 5000


def test_schema_registers_every_group():
    from helpers.config_schema import groups

    assert set(groups("rating_v2")) == {
        "engine", "signal", "coverage", "age", "scoring", "five_star",
        "four_star", "curve", "caps", "bands_detail", "apply", "live",
        "compilations", "single_artist_compilations", "various_artists",
        "essential", "single_evidence",
    }


def test_progress_allow_list_includes_v2_jobs():
    from services.scanning.pipelines.progress_service import SCAN_TYPES

    assert "rating_v2_preview" in SCAN_TYPES
    assert "rating_v2_apply" in SCAN_TYPES


def test_config_page_shows_the_v2_rules_as_the_only_engine():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    template = (root / "test_site/templates/Pages/config.html").read_text(encoding="utf-8")
    js = (root / "test_site/static/js/pages/config/rating-v2.js").read_text(encoding="utf-8")
    assert 'class="rating-v1-only"' not in template
    # The V2 card IS the Star Ratings page now; the old wrapper class is gone.
    assert 'id="rating-v2-card"' in template
    # No rollback toggle/note: V2 is unconditional.
    assert "ratingV2DisabledNote" not in template
    assert "rating_v2_enabled" not in template
    assert "rating_v2_enabled" not in js
    assert "syncRatingEngineSections" in js
    assert "classList.remove('d-none')" in js


def test_the_page_offers_only_the_v2_actions():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    template = (root / "test_site/templates/Pages/config.html").read_text(encoding="utf-8")
    for action in (
        "rating_v2_preview_btn", "rating_v2_apply_btn",
        "phase5_dry_run_btn", "/api/ratings/v2/report.csv",
    ):
        assert action in template
    # The retired V1 resync action is gone from the page.
    assert "star_resync_preview_btn" not in template
    assert "star_resync_apply_btn" not in template


def test_star_resync_dispatches_to_v2_when_enabled(monkeypatch):
    import helpers.config_helpers as ch
    import services.popularity.rating_v2.service as v2_service
    from services.popularity import star_resync_service as svc

    monkeypatch.setattr(ch, "get_rating_v2_config", lambda config=None: {"enabled": True})
    monkeypatch.setattr(ch, "get_star_resync_config", lambda config=None: {
        "enabled": 1, "write_file_tags": 0, "sync_navidrome": 0, "albums_per_batch": 25,
    })
    seen = {}

    def _fake(**kwargs):
        seen.update(kwargs)
        return {"ok": True, "engine": "v2"}

    monkeypatch.setattr(v2_service, "run_rating_v2", _fake)
    result = svc.resync_star_ratings(dry_run=False)
    assert result["engine"] == "v2"
    assert seen["apply"] is True


def test_start_resync_delegates_to_v2_job(monkeypatch):
    import helpers.config_helpers as ch
    import services.popularity.rating_v2.jobs as jobs
    from services.popularity import star_resync_service as svc

    monkeypatch.setattr(ch, "get_rating_v2_config", lambda config=None: {"enabled": True})
    monkeypatch.setattr(jobs, "start_rating_v2", lambda **kwargs: {"ok": True, "started": True, **kwargs})
    result = svc.start_star_resync(dry_run=True)
    assert result["started"] is True
    assert result["preview"] is True

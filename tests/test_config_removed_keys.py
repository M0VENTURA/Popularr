"""Removed Rating-V1 config is purged on save and V2 cannot be disabled."""

from __future__ import annotations

from helpers.config_removed_keys import (
    purge_removed_config_keys,
    removed_config_keys,
)
from services.popularity.rating_v2.config import get_rating_v2_config


def test_v2_cannot_be_disabled_by_an_old_config():
    assert get_rating_v2_config({"rating_v2": {"enabled": False}})["enabled"] is True
    assert get_rating_v2_config({"rating_v2": {"enabled": True}})["enabled"] is True


def test_purge_drops_v1_keys_and_keeps_live_ones():
    config = {
        "rating_v2": {"enabled": False, "signal": {"listens_weight": 0.7}},
        "popularity": {
            "weights": {"age": 0.1},
            "velocity": {"enabled": True, "weight": 0.2},
            "scan_threads": 4,
        },
        "single_detection": {
            "zscore_high_threshold": 1.0,
            "star_resync": {"enabled": True, "albums_per_batch": 25},
        },
        "unrelated": {"keep": 1},
    }
    out = purge_removed_config_keys(config)

    assert "enabled" not in out["rating_v2"]
    assert out["rating_v2"]["signal"]["listens_weight"] == 0.7
    assert "velocity" not in out["popularity"]
    assert out["popularity"]["weights"]["age"] == 0.1
    assert out["popularity"]["scan_threads"] == 4
    assert "albums_per_batch" not in out["single_detection"]["star_resync"]
    assert out["single_detection"]["star_resync"]["enabled"] is True
    assert out["single_detection"]["zscore_high_threshold"] == 1.0
    assert out["unrelated"] == {"keep": 1}


def test_the_removed_list_names_the_v1_rating_settings():
    removed = removed_config_keys()
    assert "enabled" in removed["rating_v2"]
    assert "velocity.enabled" in removed["popularity"]
    assert "star_resync.albums_per_batch" in removed["single_detection"]

"""No code path may clamp raw genre values by input order."""

from __future__ import annotations

import inspect

from services.enrichment import genre_aggregation_service as gas


def test_no_by_order_clamp_path_exists():
    source = inspect.getsource(gas.playlist_pool_genres)
    assert 'by="order"' not in source
    assert "by='order'" not in source


def test_oversized_unscored_pool_is_not_truncated_in_order():
    values = ["Action", "Dark", "Sport", "Corporate", "Energetic", "Uplifting",
              "Melodic Death Metal", "Progressive Metalcore", "Viking Metal",
              "Gothic Metal", "Rap Metal", "Skate Punk"]
    out = gas.playlist_pool_genres(values)
    assert len(out) == gas.MAX_POOL_GENRES
    assert out != values[: gas.MAX_POOL_GENRES]
    # Every multi-word (specific) genre survives; only single-word moods are cut.
    for specific in ("Melodic Death Metal", "Progressive Metalcore",
                     "Viking Metal", "Gothic Metal", "Rap Metal", "Skate Punk"):
        assert specific in out


def test_scored_pool_still_clamps_to_the_ceiling():
    values = ["Rock", "Pop", "Jazz", "Blues", "Soul", "Funk", "Metal", "Punk",
              "Folk", "Ska"]
    scores = {name: float(index) for index, name in enumerate(values)}
    out = gas.playlist_pool_genres(values, scores=scores)
    assert len(out) == gas.MAX_POOL_GENRES
    assert "Ska" in out and "Rock" not in out

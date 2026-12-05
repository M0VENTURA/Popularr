"""Ibaraki-style single timing: 2023 single, 2022 album => POST_ALBUM."""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library
from services.popularity.rating_v2.evidence import single_timing_class
from services.popularity.rating_v2.service import _enrich_single_dates


def test_year_precision_boundaries():
    album = "2022-05-06"
    assert single_timing_class("2022", album, single_precision="YEAR") == "ALBUM_CYCLE_SINGLE"
    assert single_timing_class("2023", album, single_precision="YEAR") == "POST_ALBUM_SINGLE"
    assert single_timing_class("2024", album, single_precision="YEAR") == "RETROSPECTIVE_SINGLE"


def test_year_only_discogs_single_date_is_post_album():
    rows = [{
        "id": "jigoku",
        "title": "Jigoku Dayū",
        "artist": "Ibaraki",
        "album_artist": "Ibaraki",
        "album": "Rashomon",
        "originaldate": "2022-05-06",
        "releasedate": "2022-05-06",
        "release_year": 2022,
        "listenbrainz_listens": 5000,
        "listenbrainz_users": 500,
        "stars": 5,
        "single_confidence": "high",
        "single_sources": [
            {"source": "discogs", "matched": True,
             "metadata": {"release_year": 2023}},
        ],
    }]
    _enrich_single_dates(rows)
    assert rows[0]["single_release_date"] == "2023"
    assert rows[0]["single_date_precision"] == "YEAR"
    result = rate_library(rows, get_rating_v2_config())["jigoku"]
    assert result.single_timing_class == "POST_ALBUM_SINGLE"
    assert result.single_confidence_class in {"HIGH", "CONFIRMED_ALBUM_CYCLE"}

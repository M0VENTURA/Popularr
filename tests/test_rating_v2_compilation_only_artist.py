"""An artist whose library holds ONLY compilations must still be rated.

Reported (Rating Confidence table — ABBA): every track on "Gold: Greatest Hits"
and "The ABBA Story" was proposed 5★ → 0★ with
``COMPILATION_TRACK_ARTIST + NO_CATALOGUE_DATA + UNRATED_NO_LB`` and held by the
confidence gate at 93-96% ("No material evidence").

Cause: the canonical catalogue excludes compilation albums (SPEC §7/§9), so an
artist present only through compilations has NO catalogue observations — every
track's catalogue percentile stayed None, the single-artist-compilation branch
took NO_CATALOGUE_DATA, and the fallback chain ended at 0★ even though the rows
carry real ListenBrainz counts.

Fix: when the canonical catalogue is empty for an artist, rank its own rows
against each other for the percentile (no observation is added).
"""

from __future__ import annotations

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library


def _cfg():
    return get_rating_v2_config({
        "rating_v2": {
            "coverage": {
                "artist_min": 0.0, "album_min": 0.0, "album_tracks_min": 1,
                "minimum_catalogue_tracks": 1,
            },
            "age_normalisation": {"enabled": False},
        }
    })


def _rows():
    rows = []
    for i in range(10):
        rows.append({
            "id": f"abba-{i}",
            "track_id": f"abba-{i}",
            "artist": "ABBA",
            "album_artist": "ABBA",
            "album": "Gold: Greatest Hits",
            "title": f"Song {i}",
            "year": 1992,
            "is_compilation": 1,
            "listenbrainz_listens": 100 + i * 500,
            "listenbrainz_users": 20 + i * 20,
            "stars": 4,
        })
    return rows


class TestCompilationOnlyArtist:
    def test_tracks_are_rated_not_zeroed(self):
        results = rate_library(_rows(), _cfg())
        assert all(r.stars > 0 for r in results.values()), {
            k: (r.stars, r.tokens) for k, r in results.items()
        }
        assert all(r.catalogue_percentile is not None for r in results.values()), {
            k: (r.diagnostic, r.tokens) for k, r in results.items()
        }

    def test_the_top_track_scores_at_least_as_high_as_the_bottom(self):
        results = rate_library(_rows(), _cfg())
        top = results["abba-9"]
        bottom = results["abba-0"]
        assert top.stars >= bottom.stars
        assert (top.catalogue_percentile or 0) > (bottom.catalogue_percentile or 0)

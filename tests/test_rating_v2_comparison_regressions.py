"""Regression coverage for the comparison-CSV anomalies (2026-12-29)."""

from __future__ import annotations

from types import SimpleNamespace

from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library
from services.popularity.rating_v2.evidence import material_evidence_change


def _row(rid, *, title, listens, users, album="Live Album", artist="Artist", **kw):
    return {
        "id": rid,
        "track_id": rid,
        "artist": artist,
        "album_artist": kw.pop("album_artist", artist),
        "album": album,
        "title": title,
        "year": 2020,
        "releasedate": "",
        "listenbrainz_listens": listens,
        "listenbrainz_users": users,
        "stars": kw.pop("stars", 3),
        **kw,
    }


def _cfg():
    return get_rating_v2_config(
        {
            "rating_v2": {
                "coverage": {
                    "artist_min": 0.0,
                    "album_min": 0.0,
                    "album_tracks_min": 1,
                    "minimum_catalogue_tracks": 1,
                },
                "age_normalisation": {"enabled": False},
            }
        }
    )


class TestLiveOnlyAlbumCurve:
    def test_a_live_only_album_ranks_its_tracks_instead_of_collapsing_to_zero(self):
        rows = [
            _row(
                str(i),
                title=f"Song {i} (Live)",
                listens=100_000 - i * 12_000,
                users=10_000 - i * 1_200,
                is_live=1,
                album_context_live=1,
                recording_mbid=f"live-{i}",
            )
            for i in range(6)
        ]
        results = rate_library(rows, _cfg())

        percentiles = [r.album_percentile for r in results.values()]
        assert all(p is not None for p in percentiles), (
            "a live-only album must not produce album_percentile 0.0 / None for every track"
        )
        assert max(percentiles) > 0.5, (
            "the strongest live track should rank above the middle of its album"
        )
        assert results["3"].album_percentile > 0.15, (
            "a mid-table live track must not look like a bottom-decile deep cut"
        )
        assert "DEEP_CUT_2" not in results["3"].reason


class TestStaleFiveStarRoutes:
    def test_a_live_track_capped_to_four_has_no_five_star_route(self):
        rows = [
            _row("studio", title="Song", listens=100_000, users=10_000),
            _row(
                "live",
                title="Song (Live)",
                listens=200_000,
                users=20_000,
                is_live=1,
                recording_mbid="live-rec",
            ),
            _row("other", title="Other", listens=5_000, users=500),
        ]
        result = rate_library(rows, _cfg())["live"]
        assert result.stars <= 4
        assert result.five_star_route is None


class TestLiveSingleFloor:
    def test_a_confirmed_live_single_reaches_four_despite_live_penalty(self):
        rows = [
            _row(
                "no-leaf-clover",
                title="No Leaf Clover (Live)",
                album="S&M",
                listens=551_817,
                users=59_442,
                is_live=1,
                album_context_live=1,
                recording_mbid="rec-live-nlc",
                single_confidence="high",
                stars=2,
            )
        ]
        for i in range(5):
            rows.append(
                _row(
                    f"live-{i}",
                    title=f"Other Live {i}",
                    album="S&M",
                    listens=5_000 - i * 500,
                    users=500 - i * 50,
                    is_live=1,
                    album_context_live=1,
                    recording_mbid=f"rec-other-{i}",
                    stars=2,
                )
            )
        result = rate_library(rows, _cfg())["no-leaf-clover"]
        assert result.stars == 4, (
            "a confirmed live single must not be crushed by the live penalty/album curve"
        )


class TestMaterialEvidencePreviewGuard:
    def test_an_unapplied_preview_snapshot_does_not_count_as_prior_evidence(self):
        result = SimpleNamespace(
            recording_id="rec1",
            single_confidence_class="HIGH",
            version_collision=False,
            catalogue_identity="artist",
            lb_signal=10.0,
        )
        preview_prior = SimpleNamespace(
            stars=2,
            v2_stars=4,
            recording_id="rec1",
            single_confidence_class="HIGH",
            version_collision=False,
            v2_catalogue_identity="artist",
            v2_lb_signal=10.0,
            rating_input_hash="preview-hash",
        )
        assert material_evidence_change(preview_prior, result) is True

        applied_prior = SimpleNamespace(**{**preview_prior.__dict__, "stars": 4})
        assert material_evidence_change(applied_prior, result) is False

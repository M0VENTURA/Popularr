"""Phase 2B: detector evidence, confidence gate, catalogue dedupe, size bands."""

from __future__ import annotations

from types import SimpleNamespace

from services.enrichment.single_evidence import score_single_evidence
from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import five_star_slots, rate_library
from services.popularity.rating_v2.evidence import (
    confidence_gate,
    material_evidence_change,
)


def _cfg():
    return get_rating_v2_config(
        {
            "rating_v2": {
                "coverage": {
                    "artist_min": 0.0, "album_min": 0.0,
                    "album_tracks_min": 1, "minimum_catalogue_tracks": 1,
                },
                "age_normalisation": {"enabled": False},
            }
        }
    )


class TestSingleEvidence:
    def test_weights_and_video_corroboration(self):
        mb = score_single_evidence(musicbrainz_exact_single_rg=True)
        assert abs(mb["identity_confidence"] - 0.50) < 1e-9
        both = score_single_evidence(
            musicbrainz_exact_single_rg=True, same_recording_mbid=True,
            discogs_exact_single=True,
        )
        assert abs(both["identity_confidence"] - 0.85) < 1e-9
        video_only = score_single_evidence(
            discogs_video={"exact_title": True, "official": True, "similarity": 1.0}
        )
        assert abs(video_only["identity_confidence"] - 0.20) < 1e-9
        assert video_only["identity_confidence"] < 0.45, (
            "video can only corroborate, never establish a single"
        )

    def test_fuzzy_requires_similarity(self):
        low = score_single_evidence(
            discogs_video={"similarity": 0.91}
        )
        ok = score_single_evidence(
            discogs_video={"similarity": 0.93}
        )
        assert low["identity_confidence"] == 0.0
        assert ok["identity_confidence"] > 0.0


class TestConfidenceGate:
    def test_delta_one_needs_medium_confidence(self):
        assert confidence_gate(4, 5, 0.59, False, _cfg()) == (
            4, "REVIEW_LOW_CONFIDENCE",
        )
        assert confidence_gate(4, 5, 0.60, False, _cfg()) == (5, None)

    def test_delta_two_needs_high_confidence_and_material_change(self):
        assert confidence_gate(4, 2, 0.79, True, _cfg()) == (
            4, "REVIEW_LOW_CONFIDENCE",
        )
        assert confidence_gate(4, 2, 0.80, False, _cfg()) == (
            4, "REVIEW_NO_MATERIAL_EVIDENCE",
        )
        assert confidence_gate(4, 2, 0.80, True, _cfg()) == (2, None)

    def test_no_previous_rating_is_not_gated(self):
        assert confidence_gate(0, 5, 0.1, False, _cfg()) == (5, None)

    def test_material_change_detection(self):
        legacy = SimpleNamespace(
            recording_id="", single_confidence_class="", version_collision=False,
            v2_catalogue_identity="", v2_lb_signal=None, rating_input_hash="",
        )
        result = SimpleNamespace(
            recording_id="rec1", single_confidence_class="HIGH",
            version_collision=False, catalogue_identity="artist",
            lb_signal=10.0,
        )
        assert material_evidence_change(legacy, result) is True

        prior = SimpleNamespace(
            recording_id="rec1", single_confidence_class="HIGH",
            version_collision=False, v2_catalogue_identity="artist",
            v2_lb_signal=10.0, rating_input_hash="hash",
        )
        assert material_evidence_change(prior, result) is False


class TestCatalogueDedupe:
    def test_greatest_hits_copies_add_no_observations(self):
        rows = []
        for i in range(8):
            rows.append({
                "id": f"s{i}", "title": f"Song {i}", "artist": "Artist",
                "album": "Studio", "album_artist": "Artist",
                "listenbrainz_listens": 10_000 - i * 500,
                "listenbrainz_users": 1_000 - i * 50,
                "releasedate": "2020-01-01",
            })
        for i in range(8):
            rows.append({
                "id": f"g{i}", "title": f"Song {i}", "artist": "Artist",
                "album": "Greatest Hits", "album_artist": "Artist",
                "listenbrainz_listens": 10_000 - i * 500,
                "listenbrainz_users": 1_000 - i * 50,
                "releasedate": "2020-01-01",
            })
        results = rate_library(rows, _cfg())
        assert results["s0"].catalogue_size == 8, (
            "a greatest-hits copy must not add a catalogue observation"
        )


class TestFiveStarBands:
    def test_formal_size_ceilings(self):
        cfg = _cfg()
        cases = [
            (1, 1, 1), (2, 1, 1), (4, 1, 2), (7, 2, 3),
            (10, 3, 4), (14, 3, 4), (18, 3, 4), (25, 3, 4),
        ]
        for size, normal, peak in cases:
            assert five_star_slots(size, "solid", cfg) == normal
            assert five_star_slots(size, "peak", cfg) == peak

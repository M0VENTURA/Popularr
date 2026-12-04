"""Phase 3: documented genre pipeline, fixtures and hard invariants."""

from __future__ import annotations

import json
from pathlib import Path

from services.enrichment.genre_pipeline import (
    PIPELINE_STAGES,
    family_ambiguity,
    run_genre_pipeline,
)


def _cases() -> dict:
    path = Path(__file__).resolve().parent / "fixtures" / "genre_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


class TestFrozenFixtures:
    def test_suppressed_specific_genres_survive(self):
        failures = []
        for name, case in _cases().items():
            result = run_genre_pipeline(case["source_map"])
            if case["expected"] not in result["core_genres"]:
                failures.append((name, case["expected"], result["core_genres"]))
        assert not failures, failures


class TestPipelineInvariants:
    def test_stage_order_is_declared(self):
        assert PIPELINE_STAGES[0] == "identity_validation"
        assert PIPELINE_STAGES[-1] == "persist_diagnostics_and_hash"
        assert "canonical_candidate_clamp_12" in PIPELINE_STAGES
        assert "scored_selection_pool_6" in PIPELINE_STAGES
        assert "select_max_3_core" in PIPELINE_STAGES

    def test_at_most_three_core_genres(self):
        result = run_genre_pipeline({
            "musicbrainz@track": [
                "Rock", "Pop", "Jazz", "Blues", "Soul", "Funk",
            ],
            "listenbrainz@track": ["Rock", "Pop", "Jazz", "Blues", "Soul", "Funk"],
        })
        assert len(result["core_genres"]) <= 3

    def test_soundtrack_and_comedy_are_markers_not_core(self):
        result = run_genre_pipeline(
            {
                "musicbrainz@track": ["Rock", "Soundtrack", "Comedy"],
                "listenbrainz@track": ["Rock", "Soundtrack", "Comedy"],
            },
            album_title="The Original Motion Picture Soundtrack",
            release_types=("Soundtrack",),
        )
        assert "Soundtrack" not in result["core_genres"]
        assert "Comedy" not in result["core_genres"]
        assert "Soundtrack" in result["markers"]
        assert any("rock" in g.lower() for g in result["core_genres"])

    def test_generated_navidrome_is_not_evidence(self):
        from services.enrichment.genre_selection import DEFAULT_SOURCE_WEIGHTS
        from services.enrichment.genre_sources import GENRE_EVIDENCE_KEYS

        assert DEFAULT_SOURCE_WEIGHTS["navidrome"] == 0.0
        assert "navidrome" not in GENRE_EVIDENCE_KEYS

    def test_identical_inputs_produce_identical_output(self):
        source_map = _cases()["killswitch"]["source_map"]
        first = run_genre_pipeline(source_map)
        second = run_genre_pipeline(source_map)
        assert first["core_genres"] == second["core_genres"]
        assert first["markers"] == second["markers"]
        assert first["genre_input_hash"] == second["genre_input_hash"]


class TestFamilyAmbiguity:
    def _candidates(self, a: float, b: float):
        return [
            {"id": "x", "family": "rock", "score": a},
            {"id": "y", "family": "pop", "score": b},
        ]

    def test_near_tied_first_scan_is_ambiguous(self):
        assert family_ambiguity(
            self._candidates(0.50, 0.47), exact_recording=False
        ) == "GENRE_AMBIGUOUS"

    def test_exact_recording_discriminator_clears_it(self):
        assert family_ambiguity(
            self._candidates(0.50, 0.47), exact_recording=True
        ) is None

    def test_established_family_is_not_first_scan_ambiguity(self):
        assert family_ambiguity(
            self._candidates(0.50, 0.49), existing_family="rock"
        ) is None

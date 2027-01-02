"""Essentia mood as a last-resort family tie-break (never a genre source)."""

from __future__ import annotations

from types import SimpleNamespace

from services.enrichment import mood_prior


def _cand(genre_id, family, score, confidence=1.0):
    return SimpleNamespace(
        genre_id=genre_id, family=family, score=score, confidence=confidence
    )


class TestMoodPrior:
    def test_only_essentia_mood_counts(self):
        assert mood_prior.mood_family_prior("Heavy", mood_source="essentia") == {"metal"}
        assert mood_prior.mood_family_prior("Heavy", mood_source="") == set()
        assert mood_prior.mood_family_prior("Heavy", mood_source="navidrome") == set()

    def test_mood_to_family_mapping(self):
        assert mood_prior.mood_family_prior("Epic", mood_source="essentia") == {"metal"}
        assert "rock" in mood_prior.mood_family_prior("Love", mood_source="essentia")
        assert mood_prior.mood_family_prior("Energetic", mood_source="essentia") == set()

    def test_json_list_mood_parses(self):
        assert mood_prior.mood_family_prior('["Heavy", "Dark"]', mood_source="essentia") == {
            "metal", "electronic",
        }


class TestTheTieBreak:
    def test_a_near_tie_swaps_to_the_mood_supported_family(self):
        alt_rock = _cand("alternative_rock", "rock", 1.00)
        alt_metal = _cand("alternative_metal", "metal", 0.98)  # within 5%
        selected = mood_prior.apply_mood_family_tiebreak(
            [alt_rock], [alt_rock, alt_metal],
            mood="Heavy", mood_source="essentia",
        )
        assert [c.genre_id for c in selected] == ["alternative_metal"]

    def test_a_clear_verdict_is_not_overridden(self):
        alt_rock = _cand("alternative_rock", "rock", 1.00)
        alt_metal = _cand("alternative_metal", "metal", 0.80)  # 20% gap
        selected = mood_prior.apply_mood_family_tiebreak(
            [alt_rock], [alt_rock, alt_metal],
            mood="Heavy", mood_source="essentia",
        )
        assert [c.genre_id for c in selected] == ["alternative_rock"]

    def test_a_matching_selection_is_left_alone(self):
        alt_metal = _cand("alternative_metal", "metal", 0.90)
        alt_rock = _cand("alternative_rock", "rock", 0.90)
        selected = mood_prior.apply_mood_family_tiebreak(
            [alt_metal], [alt_metal, alt_rock],
            mood="Heavy", mood_source="essentia",
        )
        assert [c.genre_id for c in selected] == ["alternative_metal"]

    def test_tag_mood_cannot_swap(self):
        alt_rock = _cand("alternative_rock", "rock", 1.00)
        alt_metal = _cand("alternative_metal", "metal", 1.00)
        selected = mood_prior.apply_mood_family_tiebreak(
            [alt_rock], [alt_rock, alt_metal],
            mood="Heavy", mood_source="",
        )
        assert [c.genre_id for c in selected] == ["alternative_rock"]

"""Specific-descendant ratio, score-based pool clamp, and marker separation."""

from __future__ import annotations

from services.enrichment.genre_selection import (
    Candidate,
    remove_redundant_ancestors,
)


def _cand(genre_id, display, score, specificity=1, family="metal"):
    return Candidate(
        genre_id=genre_id, display=display, family=family,
        specificity=specificity, score=score, confidence=score,
        sources={"musicbrainz"}, entities={"track"},
    )


class TestPreferSpecificDescendant:
    def test_a_weak_child_does_not_delete_a_strong_parent(self):
        parent = _cand("heavy_metal", "Heavy Metal", 3.0)
        child = _cand("power_metal", "Power Metal", 1.0)  # 33%
        kept = remove_redundant_ancestors([parent, child])
        assert "heavy_metal" in {c.genre_id for c in kept}

    def test_a_well_supported_child_absorbs_the_parent(self):
        parent = _cand("heavy_metal", "Heavy Metal", 3.0)
        child = _cand("power_metal", "Power Metal", 2.58)  # 86%
        kept = remove_redundant_ancestors([parent, child])
        ids = {c.genre_id for c in kept}
        assert "power_metal" in ids
        assert "heavy_metal" not in ids


class TestScoredClamp:
    _VALUES = [
        "Rock", "Pop", "Jazz", "Blues", "Soul", "Funk",
        "Country", "Folk", "Reggae", "Metal", "Punk", "Disco",
    ]

    def test_survivors_are_chosen_by_score_not_order(self):
        from services.enrichment.genre_aggregation_service import playlist_pool_genres

        scores = {name: float(i) for i, name in enumerate(self._VALUES)}
        out = playlist_pool_genres(self._VALUES, scores=scores)
        assert len(out) == 8
        assert set(out) == set(self._VALUES[-8:]), (
            "the best-supported genres must survive, not the first eight"
        )

    def test_without_scores_order_is_preserved(self):
        from services.enrichment.genre_aggregation_service import playlist_pool_genres

        out = playlist_pool_genres(self._VALUES)
        assert out == self._VALUES[:8]


class TestMarkerSeparation:
    def test_performance_markers_never_become_genre_candidates(self):
        from services.enrichment.genre_selection import collect_candidates

        candidates, moved = collect_candidates(
            {"musicbrainz_genres": ["Live", "Cover", "Rock"]}
        )
        ids = {c.genre_id for c in candidates}
        assert "rock" in ids
        assert "live" not in ids and "cover" not in ids
        attribute_values = {str(v).casefold() for v in moved.get("attribute", [])}
        assert {"live", "cover"} <= attribute_values

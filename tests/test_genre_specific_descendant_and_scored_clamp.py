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

    def test_without_scores_input_order_is_never_used(self):
        """A stored list with no evidence is ranked by specificity, not order.

        Reported: the by='order' clamp kept moods (Action/Energetic/Dark) and
        dropped Melodic Death Metal, Metalcore and Viking Metal because they
        happened to come later in a stale album-level blend.
        """
        from services.enrichment.genre_aggregation_service import playlist_pool_genres

        values = ["Action", "Dark", "Sport", "Corporate", "Energetic",
                  "Melodic Death Metal", "Progressive Metalcore", "Viking Metal",
                  "Gothic Metal", "Rap Metal", "Skate Punk", "Melodic Hardcore"]
        out = playlist_pool_genres(values)
        assert len(out) == 8
        assert "Melodic Death Metal" in out
        assert "Progressive Metalcore" in out
        assert out != values[:8], "input order must not decide the survivors"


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


class TestCandidateClamp:
    def test_raw_values_are_not_clamped_before_canonicalisation(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            collect_candidates,
        )

        values = [f"Genre {i}" for i in range(25)]
        _candidates, moved = collect_candidates(
            {"musicbrainz_genres": values},
            settings=SelectionSettings(raw_values_per_source=5),
        )
        # SPEC §27: raw strings pass through classification first; only the
        # canonical set is clamped (to 12), never the raw per-source list.
        assert moved.get("clamped_raw", []) == []

    def test_canonical_total_is_retained_by_score(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            select_album_or_track_genres,
        )

        # 20 distinct genres, each from its own source so they all survive
        # corroboration; the clamp must still cut the pool to the top few.
        genres = [
            "Rock", "Pop", "Jazz", "Blues", "Soul", "Funk", "Country", "Folk",
            "Reggae", "Metal", "Punk", "Disco", "House", "Techno", "Ambient",
            "Gospel", "Ska", "Dub", "Trance", "Grime",
        ]
        source_map = {
            f"source{i}": [genre] for i, genre in enumerate(genres)
        }
        result = select_album_or_track_genres(
            source_map,
            settings=SelectionSettings(
                canonical_genres_total=4, final_core_genres=3
            ),
        )
        assert len(result["candidates"]) <= 4

    def test_final_core_genres_is_a_hard_ceiling(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            select_album_or_track_genres,
        )

        source_map = {
            "musicbrainz_genres": ["Rock", "Pop", "Jazz", "Blues", "Soul"],
            "discogs_genres": ["Rock", "Pop", "Jazz", "Blues", "Soul"],
        }
        result = select_album_or_track_genres(
            source_map,
            max_genres=4,
            settings=SelectionSettings(final_core_genres=2),
        )
        core = [g for g in result["genres"] if g not in set(result.get("markers") or [])]
        assert len(core) <= 2

    def test_marker_appending_is_capped(self):
        from services.enrichment.genre_aggregation_service import _append_extra_genres

        out = _append_extra_genres(
            ["Rock"], title="Song", album="Album",
            intercepted_filters={"Live", "Cover", "Acoustic"},
            row={"is_live": 1, "is_cover": 1, "is_acoustic": 1},
        )
        markers = [g for g in out if g != "Rock"]
        assert len(markers) <= 2


class TestNavidromeAndExistingOutput:
    def test_navidrome_has_zero_evidence_weight(self):
        from services.enrichment.genre_selection import DEFAULT_SOURCE_WEIGHTS

        assert DEFAULT_SOURCE_WEIGHTS["navidrome"] == 0.0

    def test_existing_genres_are_not_evidence(self):
        from services.enrichment.genre_selection import select_album_or_track_genres

        result = select_album_or_track_genres(
            {"musicbrainz_genres": ["Rock"]},
            existing_genres="Jazz",
        )
        assert "Jazz" not in result["genres"]

    def test_existing_genre_only_breaks_a_near_tie(self):
        from services.enrichment.genre_selection import (
            Candidate,
            _apply_existing_tie_break,
        )

        a = Candidate("rock", "Rock", "rock", 1, score=1.00)
        b = Candidate("pop", "Pop", "pop", 1, score=0.98)
        out = _apply_existing_tie_break([a, b], {"pop"}, 0.03)
        assert [c.genre_id for c in out] == ["pop", "rock"], (
            "within epsilon the existing answer wins"
        )
        far = Candidate("pop", "Pop", "pop", 1, score=0.50)
        out = _apply_existing_tie_break([a, far], {"pop"}, 0.03)
        assert [c.genre_id for c in out] == ["rock", "pop"], (
            "a clearly weaker existing genre must not win"
        )


class TestSpecificEvidenceRescue:
    def _settings(self):
        from services.enrichment.genre_selection import _settings_from_config

        return _settings_from_config(None)

    def _cand(self, genre_id, display, specificity, score):
        from services.enrichment.genre_selection import Candidate

        return Candidate(
            genre_id=genre_id, display=display, family="metal",
            specificity=specificity, score=score, confidence=score,
            # Two independent groups: a corroborated direct observation.
            sources={"musicbrainz", "discogs"}, entities={"track"},
        )

    def test_a_specific_child_replaces_its_generic_parent(self):
        from services.enrichment.genre_selection import (
            get_vocabulary,
            rescue_specific_evidence,
        )

        parent = self._cand("doom_metal", "Doom Metal", 2, 3.0)
        child = self._cand(
            "traditional_doom_metal", "Traditional Doom Metal", 3, 0.9
        )
        out = rescue_specific_evidence(
            [parent], [parent, child],
            vocab=get_vocabulary(), settings=self._settings(),
        )
        ids = {c.genre_id for c in out}
        assert "traditional_doom_metal" in ids
        assert "doom_metal" not in ids

    def test_a_hybrid_replaces_both_components(self):
        from services.enrichment.genre_selection import (
            get_vocabulary,
            rescue_specific_evidence,
        )

        prog = self._cand("progressive_metal", "Progressive Metal", 2, 2.5)
        death = self._cand("death_metal", "Death Metal", 2, 2.4)
        hybrid = self._cand(
            "progressive_death_metal", "Progressive Death Metal", 3, 1.1
        )
        out = rescue_specific_evidence(
            [prog, death], [prog, death, hybrid],
            vocab=get_vocabulary(), settings=self._settings(),
        )
        ids = {c.genre_id for c in out}
        assert "progressive_death_metal" in ids
        assert "progressive_metal" not in ids
        assert "death_metal" not in ids

    def test_artist_only_evidence_does_not_rescue(self):
        from services.enrichment.genre_selection import (
            Candidate,
            get_vocabulary,
            rescue_specific_evidence,
        )

        parent = self._cand("doom_metal", "Doom Metal", 2, 3.0)
        artist_only = Candidate(
            genre_id="traditional_doom_metal", display="Traditional Doom Metal",
            family="metal", specificity=3, score=1.0, confidence=1.0,
            sources={"musicbrainz"}, entities={"artist"},
        )
        out = rescue_specific_evidence(
            [parent], [parent, artist_only],
            vocab=get_vocabulary(), settings=self._settings(),
        )
        assert {c.genre_id for c in out} == {"doom_metal"}


class TestParentSupportsChild:
    def _pair(self):
        from services.enrichment.genre_selection import Candidate, Contribution

        parent = Candidate(
            "metalcore", "Metalcore", "metal", 2, score=0.75,
            sources={"discogs"}, entities={"album"},
            contributions=[Contribution("discogs", "album", 0.75, "Metalcore")],
        )
        child = Candidate(
            "melodic_metalcore", "Melodic Metalcore", "metal", 3, score=1.85,
            sources={"musicbrainz", "listenbrainz"}, entities={"track"},
            contributions=[
                Contribution("musicbrainz", "track", 1.00, "Melodic Metalcore"),
                Contribution("listenbrainz", "track", 0.85, "Melodic Metalcore"),
            ],
        )
        return parent, child

    def test_parent_evidence_partially_supports_the_child(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            apply_parent_support,
        )

        parent, child = self._pair()
        apply_parent_support([parent, child], settings=SelectionSettings())
        assert abs(child.score - (1.85 + 0.75 * 0.35)) < 1e-9

    def test_the_child_does_not_support_the_parent(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            apply_parent_support,
        )

        parent, child = self._pair()
        apply_parent_support([parent, child], settings=SelectionSettings())
        assert parent.score == 0.75, "support is asymmetric"

    def test_a_direct_same_source_contribution_is_not_double_counted(self):
        from services.enrichment.genre_selection import (
            Candidate,
            Contribution,
            SelectionSettings,
            apply_parent_support,
        )

        parent = Candidate(
            "metalcore", "Metalcore", "metal", 2, score=0.75,
            sources={"discogs"}, entities={"album"},
            contributions=[Contribution("discogs", "album", 0.75, "Metalcore")],
        )
        child = Candidate(
            "melodic_metalcore", "Melodic Metalcore", "metal", 3, score=2.5,
            sources={"musicbrainz", "discogs"}, entities={"track"},
            contributions=[
                Contribution("musicbrainz", "track", 1.0, "Melodic Metalcore"),
                Contribution("discogs", "album", 0.75, "Melodic Metalcore"),
            ],
        )
        apply_parent_support([parent, child], settings=SelectionSettings())
        assert child.score == 2.5

    def test_the_support_can_be_disabled(self):
        from services.enrichment.genre_selection import (
            SelectionSettings,
            apply_parent_support,
        )

        parent, child = self._pair()
        apply_parent_support(
            [parent, child],
            settings=SelectionSettings(parent_support_enabled=False),
        )
        assert child.score == 1.85


class TestCandidateClampConfig:
    def test_settings_read_the_nested_clamp_block(self, monkeypatch):
        import helpers.config_helpers as config_helpers
        from services.enrichment.genre_selection import _settings_from_config

        monkeypatch.setattr(
            config_helpers,
            "get_config",
            lambda: {
                "genres": {
                    "selection": {
                        "candidate_clamp": {
                            "raw_values_per_source": 7,
                            "canonical_genres_total": 9,
                            "final_core_genres": 2,
                            "markers": 1,
                        },
                        "dominant_family_change": {
                            "minimum_track_source_groups": 3,
                        },
                    }
                }
            },
        )
        settings = _settings_from_config(None)
        assert settings.raw_values_per_source == 7
        assert settings.canonical_genres_total == 9
        assert settings.final_core_genres == 2
        assert settings.marker_limit == 1

    def test_the_family_gate_reads_the_config_block(self, monkeypatch):
        import helpers.config_helpers as config_helpers
        from services.enrichment.genre_gates import (
            REJECTED_FAMILY_CHANGE,
            family_change_rejection,
        )

        monkeypatch.setattr(
            config_helpers,
            "get_config",
            lambda: {
                "genres": {
                    "selection": {
                        "dominant_family_change": {
                            "minimum_track_source_groups": 3,
                        }
                    }
                }
            },
        )
        # Only two groups: rejected because the configured minimum is three.
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "discogs"],
            recording_mbid="rec-1",
        ) == REJECTED_FAMILY_CHANGE


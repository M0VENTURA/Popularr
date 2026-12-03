"""The dominant-family-change gate: a weak pool cannot flip a track's family."""

from __future__ import annotations

from services.enrichment.genre_gates import (
    REJECTED_FAMILY_CHANGE,
    family_change_rejection,
    independent_source_groups,
)


class TestSourceGroups:
    def test_musicbrainz_and_listenbrainz_are_one_group(self):
        assert independent_source_groups(["musicbrainz", "listenbrainz"]) == {"metabrainz"}

    def test_discogs_is_its_own_group(self):
        assert independent_source_groups(["musicbrainz@track", "discogs@track"]) == {
            "metabrainz", "discogs",
        }


class TestTheGate:
    def test_same_family_is_not_a_gate(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Hard Rock",
            source_keys=["musicbrainz"],
        ) is None

    def test_a_family_change_without_exact_recording_is_rejected(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "discogs"],
        ) == REJECTED_FAMILY_CHANGE

    def test_a_family_change_with_one_group_is_rejected(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "listenbrainz"],
            recording_mbid="rec-1",
        ) == REJECTED_FAMILY_CHANGE

    def test_a_family_change_with_identity_and_two_groups_is_allowed(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "discogs"],
            recording_mbid="rec-1",
        ) is None

    def test_a_barely_stronger_family_is_rejected_by_the_score_margin(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "discogs"],
            recording_mbid="rec-1",
            scores={"Rock": 1.0, "Reggae": 1.1},  # +10%, margin is 25%
        ) == REJECTED_FAMILY_CHANGE

    def test_a_clearly_stronger_family_passes_the_margin(self):
        assert family_change_rejection(
            current_genres="Rock", proposed_genres="Reggae",
            source_keys=["musicbrainz", "discogs"],
            recording_mbid="rec-1",
            scores={"Rock": 1.0, "Reggae": 1.5},  # +50%
        ) is None


class TestTheVaWriterUsesIt:
    def _track(self, **overrides):
        row = {
            "id": "t1", "artist": "Sugar", "title": "If I Can't Change Your Mind",
            "genres": "Rock", "musicbrainz_genres": '["Reggae"]',
            "discogs_genres": '["Reggae"]',
        }
        row.update(overrides)
        return row

    def test_a_weak_va_family_change_is_not_written(self):
        from services.enrichment.genre_aggregation_service import (
            various_artists_final_genres,
        )

        out = various_artists_final_genres([self._track()], album="Comp")
        assert "t1" not in out, "a Rock→Reggae change on album-only evidence is rejected"

    def test_a_verified_va_family_change_is_written(self):
        from services.enrichment.genre_aggregation_service import (
            various_artists_final_genres,
        )

        out = various_artists_final_genres(
            [self._track(recording_mbid="rec-sugar")], album="Comp"
        )
        assert "t1" in out
        assert any("reggae" in g.lower() for g in out["t1"])

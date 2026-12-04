"""Phase 1: identity, typed config aliases and hashes."""

from __future__ import annotations

from services.popularity.rating_v2.identity import (
    canonical_song_id,
    core_album_membership,
    genre_input_hash,
    is_core_track,
    rating_input_hash,
    recording_id,
    version_class,
)
from services.popularity.rating_v2.types import VersionClass


class TestVersionClass:
    def test_flags_and_title_heuristics(self):
        assert version_class({"title": "Song"}) == VersionClass.STUDIO
        assert version_class({"title": "Song", "is_live": 1}) == VersionClass.LIVE
        assert version_class({"title": "Song", "is_acoustic": 1}) == VersionClass.ACOUSTIC
        assert version_class({"title": "Song", "is_remix": 1}) == VersionClass.REMIX
        assert version_class({"title": "Song (Radio Edit)"}) == VersionClass.RADIO_EDIT
        assert version_class({"title": "Song", "is_bonus": 1}) == VersionClass.BONUS


class TestIdentity:
    def test_versions_share_a_song_but_not_a_recording(self):
        studio = {"id": "1", "title": "Song", "artist": "Artist", "album": "Album"}
        live = {"id": "2", "title": "Song (Live)", "artist": "Artist",
                "album": "Album", "is_live": 1}
        assert canonical_song_id(studio) == canonical_song_id(live)
        assert recording_id(studio) != recording_id(live)

    def test_exact_mbid_is_the_recording_id(self):
        row = {"id": "1", "title": "Song", "artist": "A", "album": "B",
               "recording_mbid": "rec-123"}
        assert recording_id(row) == "rec-123"

    def test_core_membership_excludes_versions_and_dedupes_songs(self):
        rows = [
            {"id": "s", "title": "Song", "artist": "A", "album": "B"},
            {"id": "l", "title": "Song (Live)", "artist": "A", "album": "B",
             "is_live": 1},
            {"id": "d", "title": "Song (Demo)", "artist": "A", "album": "B"},
            {"id": "s2", "title": "Song", "artist": "A", "album": "B"},
        ]
        info = core_album_membership(rows)
        assert is_core_track(rows[0]) is True
        assert is_core_track(rows[1]) is False
        assert is_core_track(rows[2]) is False
        core = [
            i for i in info.values()
            if i["is_core_track"] and not i["duplicate_core"]
        ]
        assert len(core) == 1, "one canonical song consumes one core position"
        assert core[0]["duplicate_core"] is False


class TestHashes:
    def _row(self, **extra):
        row = {
            "id": "1", "title": "Song", "artist": "A", "album": "B",
            "listenbrainz_listens": 100, "listenbrainz_users": 10,
            "musicbrainz_genres": '["Rock"]',
        }
        row.update(extra)
        return row

    def test_rating_hash_is_stable_and_input_sensitive(self):
        a = rating_input_hash(self._row(), config_fingerprint="cfg1")
        b = rating_input_hash(self._row(), config_fingerprint="cfg1")
        assert a == b
        changed = rating_input_hash(
            self._row(listenbrainz_listens=101), config_fingerprint="cfg1"
        )
        assert changed != a
        assert rating_input_hash(
            self._row(), config_fingerprint="cfg2"
        ) != a

    def test_genre_hash_ignores_output_genres(self):
        a = genre_input_hash(self._row(), config_fingerprint="g")
        b = genre_input_hash(self._row(genres="Rock; Pop"), config_fingerprint="g")
        assert a == b, "Popularr-generated output must not enter the genre hash"


class TestSpecAliases:
    def test_spec_keys_map_and_canonical_wins(self):
        from services.popularity.rating_v2.config import get_rating_v2_config

        cfg = get_rating_v2_config({
            "rating_v2": {
                "listenbrainz": {"listens_weight": 0.55},
                "signal": {"listens_weight": 0.10},
                "age_normalisation": {"minimum_cohort_tracks": 77},
                "five_star": {"single_catalogue_min": 0.66, "normal_album_slots": 2},
                "live": {"hard_max_stars": 3},
                "album_upper_tier": {
                    "bands": [{"min_tracks": 9, "max_tracks": 12,
                               "max_4plus": 4, "max_high_single_extra": 2}],
                    "large_album_ratio": 0.30,
                },
            }
        })
        assert cfg["signal"]["listens_weight"] == 0.55  # canonical wins
        assert cfg["age_normalisation"]["minimum_tracks"] == 77
        assert cfg["five_star"]["high_single_catalogue_min"] == 0.66
        assert cfg["five_star"]["slots_normal"] == 2
        assert cfg["live"]["max_stars"] == 3
        band = cfg["upper_tier_limits"]["track_bands"][0]
        assert band["max_4plus"] == 4 and band["single_exceptions"] == 2
        assert cfg["upper_tier_limits"]["large_album_ratio"] == 0.30

    def test_canonical_live_cannot_be_reenabled(self):
        from services.popularity.rating_v2.config import get_rating_v2_config

        cfg = get_rating_v2_config({
            "rating_v2": {"live": {"canonical_live_allows_unlimited": True}}
        })
        assert cfg["live"]["canonical_live_allows_unlimited"] is False

    def test_one_and_two_track_bands(self):
        from services.popularity.rating_v2.config import get_rating_v2_config

        bands = get_rating_v2_config({"rating_v2": {}})["upper_tier_limits"]["track_bands"]
        one = next(b for b in bands if b["min_tracks"] == 1)
        two = next(b for b in bands if b["min_tracks"] == 2)
        assert (one["max_4plus"], one["single_exceptions"]) == (1, 0)
        assert (two["max_4plus"], two["single_exceptions"]) == (2, 0)

    def test_genre_engine_aliases(self, monkeypatch):
        import helpers.config_helpers as ch

        monkeypatch.setattr(
            ch,
            "get_config",
            lambda: {
                "genres": {
                    "selection": {"selection_pool": 6, "source_weights": {"musicbrainz": 1.0}},
                    "genre_engine": {
                        "max_core_genres": 3,
                        "providers": {"discogs": 0.9},
                        "evidence_level_weights": {"artist": 0.2},
                        "hierarchy": {"child_protection_ratio": 0.75,
                                      "parent_support_multiplier": 0.4},
                        "family_change": {"require_exact_recording_for_major_change": False,
                                          "ambiguity_delta": 0.05},
                        "candidate_clamp": {"canonical_candidates_max": 12,
                                            "scored_selection_pool_max": 5},
                    },
                }
            },
        )
        cfg = ch.get_genre_selection_config()
        assert cfg["source_weights"]["discogs"] == 0.9
        assert cfg["entity_weights"]["artist"] == 0.2
        assert cfg["minimum_child_score_ratio"] == 0.75
        assert cfg["parent_support_compatibility"] == 0.4
        assert cfg["dominant_family_change"]["require_exact_recording_match"] is False
        assert cfg["selection_pool"] == 5
        assert cfg["candidate_clamp"]["canonical_genres_total"] == 12
        assert cfg["candidate_clamp"]["final_core_genres"] == 3

"""MusicBrainz promo-only singles stay eligible but are flagged as promo.

MusicBrainz's "official release groups" discography view hides release groups
whose releases are all Promotion. Those release groups are still singles and
must remain imported/considered for single detection, at the promo confidence
cap — on the live search path, the recording lookup path, cached titles, and
the release-cache prefetch.
"""

from __future__ import annotations

import re

import pytest


def _promo_group(group_id: str = "rg-promo", title: str = "Vicious Girl") -> dict:
    return {
        "id": group_id,
        "title": title,
        "primary-type": "Single",
        "releases": [{"status": "Promotion"}],
    }


@pytest.fixture(autouse=True)
def _clear_mb_single_cache():
    from services.enrichment import single_detection_service as sds

    sds._mb_single_rg_cache.clear()
    yield
    sds._mb_single_rg_cache.clear()


class _FakeMBClient:
    def __init__(self, groups=None, details=None, recording=None):
        self.groups = groups or []
        self.details = details or {}
        self.recording = recording or {}

    def search_release_groups(self, query, limit=10):
        return list(self.groups)

    def get_release_group(self, group_id, inc="", timeout=None):
        return dict(self.details.get(group_id) or {})

    def get_recording(self, mbid, inc=None):
        return dict(self.recording)

    def search_recordings(self, query, limit=10):
        return []

    def is_single(self, *args, **kwargs):
        return False


class TestPromoDetection:
    def test_artist_search_promo_only_group_flagged_as_promo(self):
        from services.enrichment.single_detection_service import _detect_musicbrainz

        fake = _FakeMBClient(groups=[_promo_group()])
        result = _detect_musicbrainz(
            "Vicious Girl",
            "The White Room",
            "artist-mbid",
            album_track_count=10,
            mb_client=fake,
            recording_mbid="rec-none",
        )
        assert result["matched"] is True
        assert result["metadata"].get("is_promo") is True

    def test_search_group_without_statuses_loads_detail_to_find_promo(self):
        from services.enrichment.single_detection_service import _detect_musicbrainz

        group = {"id": "rg-promo-2", "title": "Unbreakable", "primary-type": "Single"}
        detail = {"id": "rg-promo-2", "releases": [{"status": "Promotion"}]}
        fake = _FakeMBClient(groups=[group], details={"rg-promo-2": detail})
        result = _detect_musicbrainz(
            "Unbreakable",
            "The White Room",
            "artist-mbid",
            album_track_count=10,
            mb_client=fake,
            recording_mbid="rec-none",
        )
        assert result["matched"] is True
        assert result["metadata"].get("is_promo") is True

    def test_official_and_promo_releases_are_not_promo_only(self):
        from services.enrichment.single_detection_service import _detect_musicbrainz

        group = {
            "id": "rg-mixed",
            "title": "Vicious Girl",
            "primary-type": "Single",
            "releases": [{"status": "Promotion"}, {"status": "Official"}],
        }
        fake = _FakeMBClient(groups=[group])
        result = _detect_musicbrainz(
            "Vicious Girl",
            "The White Room",
            "artist-mbid",
            album_track_count=10,
            mb_client=fake,
            recording_mbid="rec-none",
        )
        assert result["matched"] is True
        assert not result["metadata"].get("is_promo")

    def test_recording_lookup_path_also_flags_promo(self):
        from services.enrichment.single_detection_service import _detect_musicbrainz

        fake = _FakeMBClient(
            recording={
                "title": "Vicious Girl",
                "releases": [
                    {
                        "status": "Promotion",
                        "release-group": {
                            "primary-type": "Single",
                            "title": "Vicious Girl",
                        },
                    }
                ],
            }
        )
        result = _detect_musicbrainz(
            "Vicious Girl",
            "The White Room",
            "artist-mbid",
            album_track_count=10,
            mb_client=fake,
            recording_mbid="rec-1",
        )
        assert result["matched"] is True
        assert result["metadata"].get("is_promo") is True

    def test_cached_mb_promo_title_carries_promo_flag(self):
        from services.enrichment.single_detection_service import _detect_musicbrainz

        fake = _FakeMBClient(groups=[], recording={})
        result = _detect_musicbrainz(
            "Vicious Girl",
            "The White Room",
            None,
            album_track_count=10,
            mb_client=fake,
            mb_cached_singles={"Vicious Girl"},
            mb_cached_promos={"Vicious Girl"},
        )
        assert result["matched"] is True
        assert result["metadata"].get("is_promo") is True
        assert result.get("cached") is True


class TestPromoReleaseCache:
    def test_prefetch_marks_promo_only_mb_group(self, monkeypatch):
        from services.popularity import release_cache_service as rcs

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def search_release_groups(self, query, limit=100):
                if "primarytype:album" in query:
                    return []
                return [_promo_group()]

        monkeypatch.setattr(rcs, "MusicBrainzHttpClient", FakeClient)
        rows = rcs._fetch_musicbrainz_releases("The White Room")
        by_title = {row["title"]: row for row in rows}
        assert by_title["Vicious Girl"]["release_type"] == "single"
        assert by_title["Vicious Girl"]["is_promo"] is True

    def test_prefetch_falls_back_to_promotion_release_search_without_statuses(
        self, monkeypatch
    ):
        from services.popularity import release_cache_service as rcs

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def search_release_groups(self, query, limit=100):
                if "primarytype:album" in query:
                    return []
                return [
                    {
                        "id": "rg-promo-9",
                        "title": "Vicious Girl",
                        "primary-type": "Single",
                    }
                ]

            def search_releases(self, query, limit=100, inc=""):
                assert "status:promotion" in query
                return [
                    {
                        "id": "rel-1",
                        "release-group": {"id": "rg-promo-9", "title": "Vicious Girl"},
                    }
                ]

            def get_release_group(self, group_id, inc="", timeout=None):
                assert inc == "releases"
                return {
                    "id": group_id,
                    "title": "Vicious Girl",
                    "releases": [{"status": "Promotion"}],
                }

        monkeypatch.setattr(rcs, "MusicBrainzHttpClient", FakeClient)
        rows = rcs._fetch_musicbrainz_releases("The White Room")
        assert rows and rows[0]["title"] == "Vicious Girl"
        assert rows[0]["is_promo"] is True

    def test_official_group_wins_over_promo_duplicate(self, monkeypatch):
        from services.popularity import release_cache_service as rcs

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def search_release_groups(self, query, limit=100):
                if "primarytype:album" in query:
                    return []
                return [
                    _promo_group("rg-1"),
                    {
                        "id": "rg-2",
                        "title": "Vicious Girl",
                        "primary-type": "Single",
                        "releases": [{"status": "Official"}],
                    },
                ]

        monkeypatch.setattr(rcs, "MusicBrainzHttpClient", FakeClient)
        rows = rcs._fetch_musicbrainz_releases("The White Room")
        by_title = {row["title"]: row for row in rows}
        assert len(rows) == 1
        assert by_title["Vicious Girl"]["is_promo"] is False


class TestPromoConfidenceCap:
    def test_musicbrainz_promo_is_capped_at_medium(self):
        from services.enrichment.single_detection_service import determine_final_status

        result = determine_final_status(
            album_z=1.5,
            artist_z=1.5,
            musicbrainz=True,
            zscore_high=1.0,
            zscore_medium=0.6,
            high_sources=0,
            medium_sources=1,
            musicbrainz_promo=True,
        )
        assert result == "medium"

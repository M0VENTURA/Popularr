"""EP title tracks count as singles — including the copy that lives on an album.

Reported: single detection was not picking up an EP's title track as a single;
when that track also appears on a full album it should be treated as a Single.
"""

from __future__ import annotations

import pytest

from services.enrichment import discogs_service as discogs_mod
from services.enrichment.discogs_service import DiscogsService
from services.enrichment import single_detection_service as sds

EP_TITLE = "Title Track"


class _FakeEpHttp:
    def __init__(self, *, title_position=2):
        self.releases = [
            {
                "title": EP_TITLE,
                "format": ["CD", "EP"],
                "role": "Main",
                "id": "ep-1",
                "year": 2006,
            }
        ]
        tracks = [{"position": "1", "title": "Other Cut"}]
        tracks.append({"position": str(title_position), "title": EP_TITLE})
        self.details = {
            "ep-1": {
                "formats": [{"name": "CD", "descriptions": ["EP"]}],
                "tracklist": tracks,
            }
        }

    def search_database(self, params, timeout=10.0):
        return []

    def get_artist_releases_all(self, artist_id, max_pages=10):
        return list(self.releases)

    def get_release(self, release_id):
        return self.details.get(str(release_id))


def _svc(http):
    svc = DiscogsService(token="test-token", http_client=http)
    svc.get_artist_id = lambda artist, timeout=10.0: "artist-1"
    return svc


class TestEpTitleTrackIsASingle:
    def test_title_track_not_first_on_the_ep_is_accepted(self):
        status = _svc(_FakeEpHttp(title_position=2)).get_single_status(
            EP_TITLE, "EP Artist"
        )
        assert status["is_single"] is True
        assert status["is_ep_lead"] is True

    def test_album_copy_of_the_ep_title_track_is_treated_as_single(self):
        status = _svc(_FakeEpHttp(title_position=3)).get_single_status(
            EP_TITLE,
            "EP Artist",
            album_context={"album": "A Full Album"},
        )
        assert status["is_single"] is True

    def test_non_title_deep_cut_on_the_ep_stays_not_single(self):
        status = _svc(_FakeEpHttp(title_position=2)).get_single_status(
            "Other Cut", "EP Artist"
        )
        assert status["is_single"] is False

    def test_detection_service_reports_the_album_copy_as_single(self, monkeypatch):
        http = _FakeEpHttp(title_position=2)
        fake_service = _svc(http)
        monkeypatch.setenv("DISCOGS_TOKEN", "test-token")
        monkeypatch.setattr(discogs_mod, "_get_service", lambda token: fake_service)

        result = sds._detect_discogs(
            EP_TITLE, "EP Artist", "A Full Album", "test-token"
        )
        assert result["matched"] is True


class _FakeLastFm:
    def __init__(self, *, ep_track_count=5, ep_has_title=True, album_count=12):
        self.ep_track_count = ep_track_count
        self.ep_has_title = ep_has_title
        self.album_count = album_count

    def check_track_as_single(self, artist, title):
        return False

    def get_album_track_count(self, artist, album):
        if album == "Big Album":
            return self.album_count
        if album == "EP Title":
            return self.ep_track_count
        return 0

    def has_title_track(self, artist, album):
        return album == "EP Title" and self.ep_has_title

    def search_album(self, title, artist="", limit=30):
        if title == "EP Title":
            return [{"name": "EP Title"}]
        return []


class TestLastFmEpTitleTrackOnAnAlbum:
    def test_album_track_is_single_when_same_named_ep_exists(self):
        with sds._CACHE_LOCK:
            sds._album_track_count_cache.clear()
            sds._album_title_track_cache.clear()
        assert sds._detect_lastfm(
            "EP Artist", "Big Album", "EP Title", _FakeLastFm()
        ) is True

    def test_ep_track_not_its_title_track_is_not_a_single(self):
        with sds._CACHE_LOCK:
            sds._album_track_count_cache.clear()
            sds._album_title_track_cache.clear()
        assert sds._detect_lastfm(
            "EP Artist", "Big Album", "EP Title",
            _FakeLastFm(ep_has_title=False),
        ) is False

    def test_large_same_named_release_is_not_a_single(self):
        with sds._CACHE_LOCK:
            sds._album_track_count_cache.clear()
            sds._album_title_track_cache.clear()
        assert sds._detect_lastfm(
            "EP Artist", "Big Album", "EP Title",
            _FakeLastFm(ep_track_count=12),
        ) is False

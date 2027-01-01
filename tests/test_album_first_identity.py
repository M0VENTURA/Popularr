"""One album release is the authority; per-track searches are the fallback.

⭐ THE CONTRACT THIS FILE PINS.

The album's own MusicBrainz release already carries every track's recording id,
release-track id, title, length, credits, writer/genre/ISRC. Identifying the same
row with a title+artist recording SEARCH is an extra request and is ambiguous by
construction. The scan must:

* fetch the album release ONCE and build a snapshot from it,
* identify every mapped row from that snapshot (position first, unique title
  second) with no per-track recording search,
* fall back to the per-track search only for rows that do not map (album not in
  MusicBrainz, ambiguous edition, duplicate local titles without a position,
  bonus tracks),
* never fetch the release at all when the stored identity is already complete or
  the scan mode does not resolve metadata.

Also pinned: a release include set is folded onto one cached request, so the
tracklist pass, the batch, missing tracks and the proposal builder share the same
download instead of each paying for a different ``inc``.
"""

from __future__ import annotations

import httpx
import pytest

from api_clients import musicbrainz_http as mbh

RELEASE_ID = "11111111-1111-1111-1111-111111111111"
REC_ONE = "aaaaaaaa-1111-1111-1111-111111111111"
REC_TWO = "bbbbbbbb-2222-2222-2222-222222222222"


def _release_payload() -> dict:
    return {
        "id": RELEASE_ID,
        "title": "Album",
        "artist-credit": [{"name": "Artist", "artist": {"id": "artist-1", "name": "Artist"}}],
        "release-group": {"id": "group-1", "title": "Album", "primary-type": "Album"},
        "media": [
            {
                "position": 1,
                "tracks": [
                    {
                        "id": "track-one",
                        "position": 1,
                        "number": "1",
                        "title": "One",
                        "length": 200000,
                        "recording": {
                            "id": REC_ONE,
                            "title": "One",
                            "length": 200000,
                            "artist-credit": [{"name": "Artist"}],
                        },
                    },
                    {
                        "id": "track-two",
                        "position": 2,
                        "number": "2",
                        "title": "Two",
                        "length": 300000,
                        "recording": {
                            "id": REC_TWO,
                            "title": "Two",
                            "length": 300000,
                            "artist-credit": [{"name": "Artist"}],
                        },
                    },
                ],
            }
        ],
    }


class _FakeHttp:
    def __init__(self, release: dict | None):
        self.release = release or {}
        self.release_calls = 0

    def get_release(self, mbid, inc=None, timeout=None):
        self.release_calls += 1
        return self.release


class _FakeService:
    def __init__(self, release: dict | None):
        self.http = _FakeHttp(release)

    def recording_metadata_from_release_track(
        self, release, track, *, album_name=None, confidence=1.0
    ):
        recording = track.get("recording") or {}
        return {
            "recording_mbid": recording.get("id"),
            "title": recording.get("title"),
            "writer": "The Writer",
            "composer": "The Composer",
            "genres": ["Rock"],
            "work_mbid": f"work-{recording.get('id')}",
        }

    def lookup_recordings_by_mbid_bulk(self, *_args, **_kwargs):
        raise AssertionError(
            "the album release already supplied this metadata; a bulk recording "
            "search must not run"
        )


def _tracks() -> list[dict]:
    return [
        {
            "id": "local-1",
            "title": "One",
            "artist": "Artist",
            "album": "Album",
            "album_artist": "Artist",
            "disc_number": 1,
            "track_number": 1,
            "duration": 200,
            "musicbrainz_albumid": RELEASE_ID,
        },
        {
            "id": "local-2",
            "title": "Two",
            "artist": "Artist",
            "album": "Album",
            "album_artist": "Artist",
            "disc_number": 1,
            "track_number": 2,
            "duration": 300,
            "musicbrainz_albumid": RELEASE_ID,
        },
    ]


@pytest.fixture()
def fake_service(monkeypatch):
    service = _FakeService(_release_payload())
    import services.enrichment.musicbrainz_service as mbs
    from db.repositories import release_payload_cache as cache

    monkeypatch.setattr(mbs, "get_shared_mb_service", lambda: service)
    # The durable release cache is keyed by release id in the shared DB, while
    # this fake's release payload changes per test — serve every fetch from the
    # fake instead of a payload saved by an earlier test for the same id.
    monkeypatch.setattr(cache, "get_cached_release_raw", lambda *a, **k: None)
    monkeypatch.setattr(cache, "store_release_raw", lambda *a, **k: False)
    monkeypatch.setattr(cache, "store_release_payload", lambda *a, **k: False)
    return service


def test_snapshot_fetches_the_release_once_and_maps_positions(fake_service):
    from services.enrichment.album_release_snapshot import build_album_release_snapshot

    snapshot = build_album_release_snapshot("Artist", "Album", _tracks())

    assert fake_service.http.release_calls == 1
    assert snapshot.source == "musicbrainz"
    assert snapshot.release_mbid == RELEASE_ID

    one = snapshot.match_local(_tracks()[0])
    two = snapshot.match_local(_tracks()[1])
    assert one is not None and one.identity.recording_mbid == REC_ONE
    assert one.by_position is True and one.length_verified is True
    assert two is not None and two.identity.recording_mbid == REC_TWO
    assert snapshot.recordings[REC_ONE]["writer"] == "The Writer"
    assert snapshot.recordings[REC_ONE]["genres"] == ["Rock"]


def test_batch_is_built_from_the_snapshot_without_a_bulk_search(fake_service):
    from services.enrichment.album_release_snapshot import build_album_release_snapshot
    from services.popularity.scan_stage_runner import _build_album_recording_batch
    from services.popularity.popularity_sources import album_recording_batch_key

    snapshot = build_album_release_snapshot("Artist", "Album", _tracks())
    batch = _build_album_recording_batch(
        album="Album", track_dicts=_tracks(), snapshot=snapshot
    )

    entry = batch[album_recording_batch_key("Artist", "One", 1, 1)]
    assert entry["recording_mbid"] == REC_ONE
    assert entry["release_track_mbid"] == "track-one"
    assert entry["title"] == "One"
    assert entry["writer"] == "The Writer"
    assert entry["identity_source"] == "release"
    assert entry["_title_match_confirmed"] is True, (
        "position AND verified length is the only auto-apply combination"
    )


def test_singles_pass_batch_also_identifies_the_album(fake_service):
    """A singles pass resolves track metadata too, so it must get the batch."""
    from services.enrichment.album_release_snapshot import build_album_release_snapshot
    from services.popularity.scan_stage_runner import _build_album_recording_batch

    snapshot = build_album_release_snapshot("Artist", "Album", _tracks())
    batch = _build_album_recording_batch(
        album="Album", track_dicts=_tracks(), snapshot=snapshot
    )

    assert len(batch) == 4, "two position-qualified keys plus two unique title keys"


def test_popularity_only_style_build_uses_stored_identity_without_network(
    fake_service,
):
    from services.enrichment.album_release_snapshot import build_album_release_snapshot
    from services.popularity.scan_stage_runner import _build_album_recording_batch
    from services.popularity.popularity_sources import album_recording_batch_key

    tracks = _tracks()
    tracks[0]["recording_mbid"] = REC_ONE
    tracks[1]["recording_mbid"] = REC_TWO

    snapshot = build_album_release_snapshot(
        "Artist", "Album", tracks, allow_network=False
    )
    assert fake_service.http.release_calls == 0, "no release fetch when forbidden"
    assert snapshot.source == "stored"

    batch = _build_album_recording_batch(
        album="Album", track_dicts=tracks, snapshot=snapshot
    )
    entry = batch[album_recording_batch_key("Artist", "One", 1, 1)]
    assert entry["recording_mbid"] == REC_ONE
    assert entry["identity_source"] == "stored"
    assert entry["_title_match_confirmed"] is False


def test_album_not_in_musicbrainz_leaves_rows_unmatched(fake_service):
    """The user's explicit exception: no album → per-track search stays."""
    from services.enrichment.album_release_snapshot import build_album_release_snapshot
    from services.popularity.scan_stage_runner import _build_album_recording_batch

    fake_service.http.release = {}
    tracks = _tracks()
    for track in tracks:
        track.pop("musicbrainz_albumid", None)

    snapshot = build_album_release_snapshot("Artist", "Album", tracks)
    assert snapshot.source == "missing"

    assert _build_album_recording_batch(
        album="Album", track_dicts=tracks, snapshot=snapshot
    ) == {}


def test_duplicate_titles_without_a_position_are_not_guessed(fake_service):
    from services.enrichment.album_release_snapshot import build_album_release_snapshot
    from services.popularity.scan_stage_runner import _build_album_recording_batch

    release = _release_payload()
    release["media"][0]["tracks"][1]["title"] = "One"
    release["media"][0]["tracks"][1]["recording"]["title"] = "One"
    fake_service.http.release = release

    tracks = [
        {"title": "One", "artist": "Artist", "album": "Album",
         "musicbrainz_albumid": RELEASE_ID, "disc_number": 1},
        {"title": "One", "artist": "Artist", "album": "Album",
         "musicbrainz_albumid": RELEASE_ID, "disc_number": 1},
    ]
    snapshot = build_album_release_snapshot("Artist", "Album", tracks)
    assert _build_album_recording_batch(
        album="Album", track_dicts=tracks, snapshot=snapshot
    ) == {}, "two same-titled rows with no position must fall back"


def test_a_release_include_subset_shares_one_request(monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=_release_payload(), headers={"etag": '"e"'})

    monkeypatch.setattr(mbh, "_strict_throttle", lambda: None)
    mbh._RELEASE_DETAIL_CACHE.clear()
    mbh._ETAG_CACHE.clear()
    mbh._CIRCUIT_OPEN_UNTIL = 0.0
    client = mbh.MusicBrainzHttpClient(
        http_session=httpx.Client(transport=httpx.MockTransport(handler))
    )
    try:
        narrow = client.get_release(RELEASE_ID, inc="recordings+artist-credits")
        full = client.get_release(
            RELEASE_ID, inc=mbh._RELEASE_INC_FULL
        )
    finally:
        mbh._RELEASE_DETAIL_CACHE.clear()
        mbh._ETAG_CACHE.clear()

    assert narrow == full
    assert len(calls) == 1, (
        f"two include sets for one release made {len(calls)} requests; a subset "
        f"must fold onto the canonical include"
    )

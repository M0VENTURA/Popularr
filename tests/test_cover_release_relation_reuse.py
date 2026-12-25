"""Cover detection should reuse work relations from the release metadata.

The album release lookup already requests work-rels/work-level-rels, so the
recording object it returns can carry the work's writer relations and the
recording's ``cover`` attribute. Seeding the cover detector from that payload
removes two per-work ``get_work`` calls.
"""

from __future__ import annotations

from types import SimpleNamespace

from services.enrichment import cover_detection_service as cover_service
from services.enrichment import musicbrainz_service as mb_service
from services.enrichment.cover_detector_impl import CoverDetector


def _recording_detail() -> dict:
    return {
        "id": "rec-self",
        "title": "Song",
        "artist-credit": [
            {"artist": {"id": "artist-self", "name": "Covers Band"}}
        ],
        "relations": [
            {
                "type": "performance",
                "attributes": ["cover"],
                "work": {
                    "id": "work-1",
                    "title": "Song",
                    "relations": [
                        {
                            "type": "composer",
                            "artist": {"id": "writer-1", "name": "The Writer"},
                        },
                        {
                            "type": "based on",
                            "work": {"id": "base-work-1", "title": "Song"},
                        },
                    ],
                },
            }
        ],
    }


def test_seeding_work_metadata_avoids_get_work_calls():
    det = CoverDetector(db_connection=None)
    det.mb = SimpleNamespace(
        get_work=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("get_work should not be called for seeded work data")
        )
    )

    det.seed_work_metadata_from_recording_detail(_recording_detail())

    title, writers = det._work_writers("work-1")
    bases = det._work_base_ids("work-1")
    assert title == "Song"
    assert writers == [{"id": "writer-1", "name": "The Writer"}]
    assert bases == [{"id": "base-work-1", "title": "Song"}]


def test_quick_cover_check_skips_musicbrainz_when_already_flagged(monkeypatch):
    monkeypatch.setattr(
        cover_service,
        "_quick_detector",
        lambda: (_ for _ in ()).throw(
            AssertionError("quick cover detector should not run for a stored verdict")
        ),
    )

    is_cover, reason = cover_service.detect_cover_song(
        "Song",
        "Covers Band",
        track_data={"is_cover": 1, "work_mbid": "work-1"},
    )

    assert is_cover is True
    assert reason == "already_confirmed"


def test_flatten_release_prefers_the_cover_work_relation():
    release = {
        "id": "rel-1",
        "title": "Covered",
        "artist-credit": [
            {"artist": {"id": "artist-self", "name": "Covers Band"}}
        ],
        "release-group": {
            "id": "rg-1",
            "title": "Covered",
            "primary-type": "Album",
        },
        "media": [
            {
                "position": 1,
                "track-count": 1,
                "tracks": [
                    {
                        "id": "rel-track-1",
                        "position": 1,
                        "title": "Song",
                        "recording": {
                            "id": "rec-self",
                            "title": "Song",
                            "artist-credit": [
                                {
                                    "artist": {
                                        "id": "artist-self",
                                        "name": "Covers Band",
                                    }
                                }
                            ],
                            "relations": [
                                {
                                    "type": "performance",
                                    "work": {
                                        "id": "work-plain",
                                        "title": "Song",
                                    },
                                },
                                {
                                    "type": "performance",
                                    "attributes": ["cover"],
                                    "work": {
                                        "id": "work-cover",
                                        "title": "Song",
                                    },
                                },
                            ],
                        },
                    }
                ],
            }
        ],
    }

    payload = mb_service._flatten_release(release, "rel-1")
    track = payload["tracks"][0]
    assert track["is_cover"] is True
    assert track["is_cover_relation"] is True
    assert track["cover_work_mbid"] == "work-cover"
    assert track["work_mbid"] == "work-cover"


def test_recording_metadata_carries_the_cover_relation():
    service = mb_service.MusicBrainzService.__new__(mb_service.MusicBrainzService)
    recording = {
        "id": "rec-self",
        "title": "Song",
        "artist-credit": [
            {"artist": {"id": "artist-self", "name": "Covers Band"}}
        ],
        "relations": [
            {
                "type": "performance",
                "attributes": ["cover"],
                "work": {"id": "work-cover", "title": "Song"},
            }
        ],
    }

    meta = service._recording_to_metadata(recording, "rec-self", 1.0)

    assert meta["is_cover"] is True
    assert meta["is_cover_relation"] is True
    assert meta["cover_work_mbid"] == "work-cover"
    assert meta["work_mbid"] == "work-cover"

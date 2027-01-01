"""A MusicBrainz 503 during the tracklist check must not veto the release binding.

Reported in the scan logs: "MusicBrainz release-group rejected by tracklist
check … tracklist_similarity=0.0" for albums whose release-group had matched
by name — during a 503 burst. ``release_group_tracklist_similarity`` returned
0.0 both for "different album" and for "the release could not be fetched", and
the guard treated the second as a mismatch: the album stayed unbound and was
re-checked on every later scan.

``release_group_tracklist_verdict`` now says which it was: ``None``
(unavailable) is "unknown" and keeps the name match; a real below-floor
similarity still rejects.
"""

from __future__ import annotations

import pytest

from services.enrichment import musicbrainz_service as mbm
from services.popularity.stages import album_stage


def _library(*titles: str) -> list[dict[str, object]]:
    return [{"title": t} for t in titles]


def _mb_metadata(*titles: str) -> dict[str, object]:
    return {
        "tracks": [
            {"mb_title": t, "mb_track_number": i + 1, "mb_disc_number": 1}
            for i, t in enumerate(titles)
        ]
    }


@pytest.fixture
def release_unavailable(monkeypatch):
    """The release fetch fails as it does under a 503 burst."""
    monkeypatch.setattr(
        mbm, "fetch_musicbrainz_release_metadata", lambda _rid: None
    )
    monkeypatch.setattr(
        mbm,
        "get_musicbrainz_best_release",
        lambda *a, **k: {"best_release": {"id": "rel-1"}},
    )


@pytest.fixture
def release_readable(monkeypatch):
    monkeypatch.setattr(
        mbm, "fetch_musicbrainz_release_metadata",
        lambda _rid: _mb_metadata("Alpha", "Beta", "Gamma"),
    )
    monkeypatch.setattr(
        mbm,
        "get_musicbrainz_best_release",
        lambda *a, **k: {"best_release": {"id": "rel-1"}},
    )


class TestVerdictTriState:
    def test_unavailable_release_is_unknown_not_a_mismatch(self, release_unavailable):
        passed, similarity, state = mbm.release_group_tracklist_verdict(
            "rg-1", _library("Alpha"), artist="Band", album="Album"
        )
        assert passed is None
        assert state == "release_unavailable"

    def test_a_fetch_exception_is_unknown(self, monkeypatch):
        def _boom(_rid):
            raise RuntimeError("503 Service Unavailable")

        monkeypatch.setattr(mbm, "fetch_musicbrainz_release_metadata", _boom)
        monkeypatch.setattr(
            mbm,
            "get_musicbrainz_best_release",
            lambda *a, **k: {"best_release": {"id": "rel-1"}},
        )
        passed, _similarity, state = mbm.release_group_tracklist_verdict(
            "rg-1", _library("Alpha"), artist="Band", album="Album"
        )
        assert passed is None
        assert state == "release_unavailable"

    def test_a_readable_mismatch_is_still_a_rejection(self, release_readable):
        passed, similarity, state = mbm.release_group_tracklist_verdict(
            "rg-1",
            _library("Totally", "Different"),
            artist="Band",
            album="Album",
        )
        assert passed is False
        assert similarity == 0.0
        assert state == "ok"

    def test_a_readable_match_passes(self, release_readable):
        passed, similarity, state = mbm.release_group_tracklist_verdict(
            "rg-1", _library("Alpha", "Beta", "Gamma"), artist="Band", album="Album"
        )
        assert passed is True
        assert similarity == 1.0
        assert state == "ok"


class TestGuardKeepsTheNameMatchWhenUnavailable:
    def test_corroborator_accepts_when_tracklist_unavailable(self, release_unavailable):
        assert album_stage._tracklist_corroborates_release_group(
            "Band", "Album", "Band", _library("Alpha"), "rg-1", {}
        ) is True

    def test_corroborator_still_rejects_a_real_mismatch(self, release_readable):
        assert album_stage._tracklist_corroborates_release_group(
            "Band", "Album", "Band", _library("Totally", "Different"), "rg-1", {}
        ) is False

    def test_lookup_binds_the_group_when_tracklist_unavailable(
        self, monkeypatch, release_unavailable
    ):
        class _FakeSvc:
            def search_releasegroup_matches(self, artist, album, limit=3):
                return [{
                    "id": "rg-candidate",
                    "title": "Album",
                    "primary_type": "album",
                    "secondary_types": [],
                    "match_score": 0.95,
                }]

        monkeypatch.setattr(album_stage, "get_shared_mb_service", lambda: _FakeSvc())
        _resolved, mbid = album_stage._lookup_musicbrainz_album_type(
            "Band", "Album", "Band", _library("Alpha")
        )
        assert mbid == "rg-candidate", (
            "a 503 during the tracklist check must not veto the release-group binding"
        )

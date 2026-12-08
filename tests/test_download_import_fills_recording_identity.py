"""A download import must fill ISRC + artist MBID from the RECORDING.

Reported: tracks imported from the download queue still arrived missing:

    MusicBrainz Release Track ID: empty -> d7c5419e-…
    MusicBrainz Artist ID:        empty -> 142b343d-bf5a-428c-a64f-6d1a7566bbe9
    ISRC:                         empty -> US5TA1800090

Root cause: every identity fill in ``_apply_stored_metadata`` reads a RELEASE
tracklist, and that entire block is gated on ``release_mbid``:

    if _track_missing and release_mbid:      # ← single-track download has no release

A single-track Soulseek download routinely has a ``recording_mbid`` and no
release at all, so nothing filled them — even though ISRC and artist MBID are
RECORDING-level facts that one request can supply.

Two fixes are pinned here:

1. ``_RECORDING_INC_SUPERSET`` now includes ``isrcs``, so the recording fetch
   can return an ISRC at all (it did not before).
2. ``_apply_stored_metadata`` falls back to the recording for ISRC + artist
   MBID when no release is available.

⚠️ The RELEASE TRACK ID is deliberately NOT filled from the recording: it names
a position on ONE specific release, so inventing it would stamp a position on
the wrong album. That is asserted here too.
"""

from __future__ import annotations

import pytest

from services.downloads import download_completion_service as dcs


class _FakeService:
    def __init__(self, identity=None, calls=None):
        self._identity = identity or {}
        self._calls = calls if calls is not None else []

    def get_track_identity_for_recording(self, recording_mbid):
        self._calls.append(("identity", recording_mbid))
        return dict(self._identity)

    def get_credit_roles_for_recording(self, recording_mbid):
        self._calls.append(("roles", recording_mbid))
        return {}

    def get_recording(self, recording_mbid):
        self._calls.append(("recording", recording_mbid))
        return {}


@pytest.fixture()
def capture(monkeypatch):
    """Capture what ``_apply_stored_metadata`` hands to the tag/DB writers."""
    written: dict[str, dict] = {}

    def _fake_update(path, meta):
        written["meta"] = dict(meta)
        return True

    import services.metadata.tag_file_service as tfs

    monkeypatch.setattr(tfs, "update_file_metadata", _fake_update, raising=False)
    monkeypatch.setattr(dcs, "_fetch_import_art", lambda item: None, raising=False)
    monkeypatch.setattr(dcs, "_resolve_album_level_metadata", lambda item: {}, raising=False)
    return written


def _use_service(monkeypatch, svc) -> None:
    """Patch the shared service where the import looks it up."""
    monkeypatch.setattr(
        "services.enrichment.musicbrainz_service.get_shared_mb_service",
        lambda: svc,
    )


def _item(**overrides):
    base = {
        "id": 42,
        "title": "Traitor's Gate",
        "artist": "Slipknot",
        "album": "All Hope Is Gone",
        "album_artist": "Slipknot",
        "recording_mbid": "11111111-2222-3333-4444-555555555555",
        "release_mbid": None,
        "metadata": {},
    }
    base.update(overrides)
    return base


class TestRecordingIdentityFillsTheGap:
    def test_isrc_and_artist_id_come_from_the_recording(
        self, capture, monkeypatch, tmp_path
    ):
        svc = _FakeService(
            {
                "isrc": "US5TA1800090",
                "musicbrainz_artistid": "142b343d-bf5a-428c-a64f-6d1a7566bbe9",
            }
        )
        monkeypatch.setattr(
            "services.enrichment.musicbrainz_service.get_shared_mb_service",
            lambda: svc,
        )

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"x")
        dcs._apply_stored_metadata(_item(), str(audio))

        meta = capture["meta"]
        assert meta.get("isrc") == "US5TA1800090"
        assert meta.get("musicbrainz_artistid") == "142b343d-bf5a-428c-a64f-6d1a7566bbe9"

    def test_it_is_a_fallback_not_an_overwrite(self, capture, monkeypatch, tmp_path):
        """A value already resolved from the release must win."""
        svc = _FakeService({"isrc": "RECORDING-ISRC", "musicbrainz_artistid": "OTHER"})
        monkeypatch.setattr(
            "services.enrichment.musicbrainz_service.get_shared_mb_service",
            lambda: svc,
        )

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"x")
        item = _item(metadata={"isrc": "STORED-ISRC"})
        dcs._apply_stored_metadata(item, str(audio))

        assert capture["meta"].get("isrc") == "STORED-ISRC"
        # The artist id was NOT stored, so the recording fills it.
        assert capture["meta"].get("musicbrainz_artistid") == "OTHER"

    def test_no_recording_mbid_means_no_lookup(self, capture, monkeypatch, tmp_path):
        calls: list = []
        svc = _FakeService({"isrc": "X"}, calls=calls)
        monkeypatch.setattr(
            "services.enrichment.musicbrainz_service.get_shared_mb_service",
            lambda: svc,
        )

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"x")
        dcs._apply_stored_metadata(_item(recording_mbid=None), str(audio))

        assert not [c for c in calls if c[0] == "identity"], (
            "no recording id means there is nothing to look up"
        )

    def test_release_track_id_is_never_invented(self, capture, monkeypatch, tmp_path):
        """The one field that MUST stay empty without a release."""
        svc = _FakeService(
            {
                "isrc": "US5TA1800090",
                "musicbrainz_artistid": "142b343d-bf5a-428c-a64f-6d1a7566bbe9",
                # Even if the service were to offer one, the import must not
                # take a release-track id from a recording-level lookup.
                "musicbrainz_releasetrackid": "d7c5419e-302f-49bd-bb01-592ee1a5da70",
            }
        )
        monkeypatch.setattr(
            "services.enrichment.musicbrainz_service.get_shared_mb_service",
            lambda: svc,
        )

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"x")
        dcs._apply_stored_metadata(_item(), str(audio))

        assert not capture["meta"].get("musicbrainz_releasetrackid"), (
            "a release-track id is a position on a specific release; inventing "
            "one from the recording stamps a position on the wrong album"
        )

    def test_a_failed_lookup_leaves_the_import_intact(self, capture, monkeypatch, tmp_path):
        class _Boom:
            def get_track_identity_for_recording(self, mbid):
                raise RuntimeError("MusicBrainz down")

        monkeypatch.setattr(
            "services.enrichment.musicbrainz_service.get_shared_mb_service",
            lambda: _Boom(),
        )

        audio = tmp_path / "song.flac"
        audio.write_bytes(b"x")
        assert dcs._apply_stored_metadata(_item(), str(audio)) is True
        assert capture["meta"].get("title") == "Traitor's Gate"


class TestTheRecordingIncludeAsksForIsrc:
    def test_the_cached_superset_includes_isrcs(self):
        """Without this the recording fetch cannot return an ISRC at all."""
        from api_clients.musicbrainz_http import (
            _RECORDING_INC_SUPERSET,
            _RECORDING_INC_TOKENS,
        )

        assert "isrcs" in _RECORDING_INC_TOKENS
        assert "isrcs" in _RECORDING_INC_SUPERSET
        # The rest of the superset must be untouched.
        for token in ("artist-credits", "work-rels", "genres"):
            assert token in _RECORDING_INC_TOKENS

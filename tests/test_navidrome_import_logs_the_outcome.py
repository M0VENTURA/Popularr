"""The import log must say what was WRITTEN, not only what was attempted.

Reported: "Navidrome import log is only showing this, but should show what's
being imported".

The only per-album line fires BEFORE any work happens::

    Navidrome Import - "Weird Al" Yankovic - Album 12/16: The Hamilton Polka

so for album 13/16 the log shows album 12/16 announced, album 13/16
announced, album 14/16 announced — and never whether any of them stored a
single row. An album whose batch was refused by the database (or which turned
out to have no importable tracks) read exactly like a successful import.

The fix adds ONE outcome line per album. Deliberately NOT per track: that
would flood a 70,000-track import. The per-track detail already exists at INFO
in ``info.log``.
"""

from __future__ import annotations

import pytest

from services.scanning import navidrome_import as ni


class _Client:
    """One album, whose track fetch is supplied by the test."""

    def __init__(self, album_id, tracks):
        self._album_id = album_id
        self._tracks = tracks

    def fetch_artist_albums(self, artist_id):
        return [{"id": self._album_id, "name": "Absolution", "songCount": len(self._tracks)}]

    def fetch_album_tracks(self, album_id):
        return {
            "tracks": self._tracks,
            "artist": "Muse",
            "artistId": "ar-1",
            "name": "Absolution",
            "id": album_id,
        }


@pytest.fixture()
def captured(monkeypatch):
    """Capture ``log_unified`` and neutralise the DB/scan side effects."""
    logged: list[str] = []
    monkeypatch.setattr(ni, "log_unified", lambda msg, **kw: logged.append(str(msg)))
    monkeypatch.setattr(ni, "normalize_existing_artist_rows_safe", lambda **k: None)
    monkeypatch.setattr(ni, "sanitize_artist_rows_safe", lambda **k: None)
    monkeypatch.setattr(ni, "compute_artist_album_diff", lambda **k: None)
    # An EMPTY local library: every key the import unpacks must be present.
    monkeypatch.setattr(
        ni,
        "prefetch_artist_state",
        lambda **k: {
            "existing_track_ids": set(),
            "navidrome_track_ids": set(),
            "existing_album_tracks": {},
            "existing_album_rows": {},
            "existing_album_artists": {},
            "albums_needing_reimport": set(),
            "existing_album_fingerprints": {},
            "existing_album_dirty": {},
            "existing_by_path": {},
            "existing_by_mbid": {},
            "known_rows_by_id": {},
        },
    )
    return logged


def _tracks(n):
    return [
        {
            "id": f"t{i}",
            "title": f"Track {i}",
            "artist": "Muse",
            "albumArtist": "Muse",
            "album": "Absolution",
            "trackNumber": i + 1,
        }
        for i in range(n)
    ]


class TestTheAlbumOutcomeIsLogged:
    def test_a_successful_album_reports_the_track_count(self, captured, monkeypatch):
        monkeypatch.setattr(ni, "upsert_tracks_bulk", lambda payloads: True)
        monkeypatch.setattr(ni, "save_album_state", lambda **k: None)
        monkeypatch.setattr(ni, "mark_navidrome_import_confirmed", lambda ids: 0)
        monkeypatch.setattr(ni, "mark_navidrome_import_seen", lambda ids: 0)
        monkeypatch.setattr(ni, "_normalise_va_album_artist", lambda p, a: None)
        monkeypatch.setattr(ni, "_heal_contaminated_va_album_artist", lambda p, a: None)

        ni.scan_artist_to_db(
            "Muse", "ar-1", force=True, client=_Client("al-1", _tracks(3))
        )

        combined = "\n".join(captured)
        assert "3 track(s) written" in combined, (
            "the log announced the album but never confirmed what it stored"
        )

    def test_a_refused_batch_is_reported_as_not_written(self, captured, monkeypatch):
        monkeypatch.setattr(ni, "upsert_tracks_bulk", lambda payloads: False)
        monkeypatch.setattr(ni, "save_album_state", lambda **k: None)

        ni.scan_artist_to_db(
            "Muse", "ar-1", force=True, client=_Client("al-1", _tracks(2))
        )

        combined = "\n".join(captured)
        assert "NOT written" in combined, (
            "a refused batch looked identical to a successful import"
        )
        assert "database refused the batch" in combined

    def test_an_empty_album_says_so(self, captured, monkeypatch):
        monkeypatch.setattr(ni, "upsert_tracks_bulk", lambda payloads: True)
        monkeypatch.setattr(ni, "save_album_state", lambda **k: None)

        ni.scan_artist_to_db(
            "Muse", "ar-1", force=True, client=_Client("al-1", [])
        )

        assert any("no importable tracks" in line for line in captured), (
            "an album with nothing to import must not look like a silent success"
        )

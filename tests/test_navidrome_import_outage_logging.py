"""Navidrome import DB outages must pause, not flood errors or continue writing.

Reported from the import log:
* ``scan_artist_to_db failed`` repeated full tracebacks during a Postgres restart,
* ``Bulk track persist failed`` per album for the same outage,
* per-track ``metadata conflict`` warnings repeated across import runs.
"""

from __future__ import annotations

import pytest

from db.engine import DatabaseUnavailable
from services.scanning import navidrome_import as ni


class _CaptureLogger:
    def __init__(self):
        self.debug_calls: list[tuple[str, dict]] = []
        self.exception_calls: list[tuple[str, dict]] = []
        self.warning_calls: list[tuple[str, dict]] = []
        self.info_calls: list[tuple[str, dict]] = []

    def debug(self, message, **kwargs):
        self.debug_calls.append((message, kwargs))

    def exception(self, message, **kwargs):
        self.exception_calls.append((message, kwargs))

    def warning(self, message, **kwargs):
        self.warning_calls.append((message, kwargs))

    def info(self, message, **kwargs):
        self.info_calls.append((message, kwargs))


class _Client:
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


def _prefetch_state():
    return {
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
    }


class TestDatabaseOutageDoesNotLogTracebacks:
    def test_scan_artist_logs_debug_and_reraises(self, monkeypatch):
        logger = _CaptureLogger()
        monkeypatch.setattr(ni, "logger", logger)
        monkeypatch.setattr(ni, "log_unified", lambda *a, **k: None)
        monkeypatch.setattr(
            ni,
            "prefetch_artist_state",
            lambda **kwargs: (_ for _ in ()).throw(DatabaseUnavailable(5.0)),
        )

        with pytest.raises(DatabaseUnavailable):
            ni.scan_artist_to_db("Muse", "ar-1", freshness_verified=True)

        assert logger.exception_calls == []
        assert any(
            "paused for database recovery" in message
            for message, _ in logger.debug_calls
        )

    def test_bulk_persist_pauses_instead_of_logging_per_album(
        self, monkeypatch
    ):
        logger = _CaptureLogger()
        monkeypatch.setattr(ni, "logger", logger)
        monkeypatch.setattr(ni, "log_unified", lambda *a, **k: None)
        monkeypatch.setattr(ni, "normalize_existing_artist_rows_safe", lambda **k: None)
        monkeypatch.setattr(ni, "sanitize_artist_rows_safe", lambda **k: None)
        monkeypatch.setattr(ni, "compute_artist_album_diff", lambda **k: None)
        monkeypatch.setattr(ni, "prefetch_artist_state", lambda **k: _prefetch_state())
        monkeypatch.setattr(
            ni,
            "upsert_tracks_bulk",
            lambda payloads: (_ for _ in ()).throw(DatabaseUnavailable(5.0)),
        )

        with pytest.raises(DatabaseUnavailable):
            ni.scan_artist_to_db(
                "Muse",
                "ar-1",
                force=True,
                client=_Client("al-1", _tracks(2)),
                freshness_verified=True,
            )

        assert not any(
            "Bulk track persist failed" in message
            for message, _ in logger.warning_calls
        )


class TestStopDuringPauseAbortsRetry:
    def test_stop_requested_while_waiting_does_not_retry(
        self, monkeypatch
    ):
        from services.scanning.pipelines import navidrome_pipeline as np

        state = {"calls": 0, "stopped": False}
        stop_flag = [False]

        def _scan():
            state["calls"] += 1
            raise DatabaseUnavailable(2.0)

        def _wait(**kwargs):
            state["stopped"] = True
            stop_flag[0] = True
            return False

        monkeypatch.setattr(np, "wait_for_db_available", _wait)
        monkeypatch.setattr(np, "log_unified", lambda *a, **k: None)
        monkeypatch.setattr(np, "is_stop_requested", lambda _file: state["stopped"])

        with pytest.raises(DatabaseUnavailable):
            np._import_artist_with_db_wait(
                _scan,
                artist_name="Artist",
                progress_file=None,
                stop_flag=stop_flag,
            )

        assert state["calls"] == 1

"""Playlist-index sync must defer while Rating V2 or Navidrome scanning is active."""

from __future__ import annotations

import pytest

from services.playlists import playlist_index_service as svc


@pytest.fixture
def pending_path(monkeypatch, tmp_path):
    path = tmp_path / "playlist_index_sync_pending.json"
    monkeypatch.setattr(svc, "_pending_path", lambda: str(path))
    return path


class _NoFetchClient:
    def __init__(self, status=None):
        self._status = status
        self.fetch_calls = 0

    def fetch_all_playlists(self):
        self.fetch_calls += 1
        raise AssertionError("enumerating playlists must not happen while blocked")

    def get_scan_status(self, timeout=30):
        return self._status


class TestPlaylistIndexSyncGate:
    def test_deferred_while_rating_v2_running(self, pending_path, monkeypatch):
        import services.popularity.rating_v2.jobs as jobs

        monkeypatch.setattr(jobs, "is_rating_v2_running", lambda *a, **k: True)
        client = _NoFetchClient()
        stats = svc.sync_playlist_index([client])
        assert stats["deferred"] == 1
        assert "Rating V2" in stats["deferred_reason"]
        assert client.fetch_calls == 0
        pending = svc.playlist_index_sync_pending()
        assert pending is not None
        assert "Rating V2" in pending["reason"]

    def test_deferred_while_navidrome_scan_is_active(
        self, pending_path, monkeypatch
    ):
        import services.popularity.rating_v2.jobs as jobs

        monkeypatch.setattr(jobs, "is_rating_v2_running", lambda *a, **k: False)
        client = _NoFetchClient({
            "success": True,
            "scanning": True,
            "scanType": "quick-selective",
        })
        stats = svc.sync_playlist_index([client])
        assert stats["deferred"] == 1
        assert "Navidrome scan in progress" in stats["deferred_reason"]
        assert client.fetch_calls == 0
        assert svc.playlist_index_sync_pending() is not None

    def test_deferred_when_scan_status_unavailable(
        self, pending_path, monkeypatch
    ):
        import services.popularity.rating_v2.jobs as jobs

        monkeypatch.setattr(jobs, "is_rating_v2_running", lambda *a, **k: False)
        client = _NoFetchClient({
            "success": False,
            "timeout": True,
            "error": "timed out",
        })
        stats = svc.sync_playlist_index([client])
        assert stats["deferred"] == 1
        assert "unavailable" in stats["deferred_reason"]

    def test_marker_round_trip_and_clear(self, pending_path):
        svc.clear_playlist_index_sync_pending()
        assert svc.playlist_index_sync_pending() is None
        svc.mark_playlist_index_sync_pending("Navidrome scan in progress")
        pending = svc.playlist_index_sync_pending()
        assert pending and pending["pending"] is True
        assert pending["reason"] == "Navidrome scan in progress"
        svc.clear_playlist_index_sync_pending()
        assert svc.playlist_index_sync_pending() is None

    def test_scheduler_flush_runs_when_pending_marker_exists(self, monkeypatch):
        from contextlib import nullcontext

        from services.scheduler import scheduler_service as sched

        called: list[str] = []
        monkeypatch.setattr(svc, "playlist_index_sync_pending", lambda: {"pending": True})
        monkeypatch.setattr(
            sched, "_job_tick_lock", lambda job_id: nullcontext(True)
        )

        def _refresh():
            called.append("refresh")
            return {"changed": 1, "entries": 2, "errors": 0}

        monkeypatch.setattr(
            "services.popularity.stages.finalise_stage.refresh_playlist_index",
            _refresh,
        )
        sched._run_playlist_index_flush_job()
        assert called == ["refresh"]

    def test_scheduler_flush_noops_without_pending_marker(self, monkeypatch):
        from contextlib import nullcontext

        from services.scheduler import scheduler_service as sched

        called: list[str] = []
        monkeypatch.setattr(svc, "playlist_index_sync_pending", lambda: None)
        monkeypatch.setattr(
            sched, "_job_tick_lock", lambda job_id: nullcontext(True)
        )
        monkeypatch.setattr(
            "services.popularity.stages.finalise_stage.refresh_playlist_index",
            lambda: called.append("refresh") or {},
        )
        sched._run_playlist_index_flush_job()
        assert called == []

    def test_scheduler_registers_deferred_flush_job(self):
        from pathlib import Path

        src = (
            Path(__file__).resolve().parents[1]
            / "services" / "scheduler" / "scheduler_service.py"
        ).read_text(encoding="utf-8")
        assert "playlist_index_flush" in src
        assert "playlist_index_sync_pending" in src
        assert "refresh_playlist_index" in src

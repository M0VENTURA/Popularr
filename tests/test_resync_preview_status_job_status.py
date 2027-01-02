"""The resync preview's status must report the JOB's status, not the column.

REPORTED: the Genre -> Playlist Resync preview "runs very slowly and doesn't
seem to finish to the point that apply is able to be selected".

Root cause: ``read_progress_file`` puts the ``ScanState.status`` COLUMN into
``status``, and only a scan SESSION writes that column. The preview is a bare
background job that reports ``running``/``complete``/``failed`` in
``extra_data["status"]`` — the column stayed at its default ``idle``. The
preview status route injects the preview snapshot only when
``status == "complete"``; against "idle" that was never true, so a finished
preview returned no result and the card cleared (Apply never enabled).
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from db.engine import db_session, get_engine


@pytest.fixture(autouse=True)
def _scan_states_table():
    with get_engine().connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS scan_states (
                scan_type VARCHAR PRIMARY KEY,
                is_running BOOLEAN DEFAULT FALSE,
                status VARCHAR DEFAULT 'idle',
                stop_requested BOOLEAN DEFAULT FALSE,
                current_artist VARCHAR,
                last_scanned_artist VARCHAR,
                extra_data TEXT DEFAULT '{}',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))
        conn.commit()
    with db_session() as session:
        session.execute(text("DELETE FROM scan_states"))
        session.commit()
    yield


def _seed_job_row(scan_type: str, *, job_status: str, is_running: bool = False) -> None:
    with db_session() as session:
        session.execute(
            text(
                "INSERT INTO scan_states (scan_type, is_running, status, extra_data) "
                "VALUES (:t, :r, 'idle', :e)"
            ),
            {
                "t": scan_type,
                "r": is_running,
                "e": json.dumps({"status": job_status}),
            },
        )
        session.commit()


class TestJobReportedStatus:
    def test_the_column_says_idle_but_the_job_says_complete(self, monkeypatch):
        from services.scanning import scan_state as ss
        from services.enrichment import genre_playlist_resync_service as svc

        _seed_job_row(svc.PREVIEW_SCAN_TYPE, job_status="complete")
        # read_progress_file reads the ORM JSONB column (not usable on SQLite);
        # what matters is that it reports the COLUMN value "idle".
        monkeypatch.setattr(
            ss, "read_progress_file",
            lambda path: {"status": "idle", "is_running": False},
        )
        state = ss.read_progress_file_job_status(svc.PREVIEW_PROGRESS_FILE)
        assert state["status"] == "complete", (
            "a finished preview must report complete, not the column's idle"
        )

    def test_a_failed_job_reports_failed(self, monkeypatch):
        from services.scanning import scan_state as ss
        from services.enrichment import genre_playlist_resync_service as svc

        _seed_job_row(svc.SCAN_TYPE, job_status="failed")
        monkeypatch.setattr(
            ss, "read_progress_file",
            lambda path: {"status": "idle", "is_running": False},
        )
        assert ss.read_progress_file_job_status(f"{svc.SCAN_TYPE}_progress.json")["status"] == "failed"

    def test_no_row_leaves_the_original_status(self, monkeypatch):
        from services.scanning import scan_state as ss

        monkeypatch.setattr(
            ss, "read_progress_file",
            lambda path: {"status": "idle", "is_running": False},
        )
        assert ss.read_progress_file_job_status("genre_playlist_resync_preview_progress.json")["status"] == "idle"


@pytest.mark.asyncio
class TestThePreviewStatusRouteInjectsTheSnapshot:
    async def test_a_completed_preview_returns_its_result(self, client, monkeypatch):
        from services.scanning import scan_state as ss
        from services.enrichment import genre_playlist_resync_service as svc

        _seed_job_row(svc.PREVIEW_SCAN_TYPE, job_status="complete")
        monkeypatch.setattr(
            ss, "read_progress_file",
            lambda path: {"status": "idle", "is_running": False},
        )
        monkeypatch.setattr(
            svc, "load_preview_snapshot",
            lambda: {"ok": True, "summary": {"playlists_touched": 3}},
        )
        resp = await client.get("/api/genres/playlist-resync/preview/status")
        assert resp.status_code == 200
        data = await resp.get_json()
        assert data["status"] == "complete"
        assert data["resync_result"]["summary"]["playlists_touched"] == 3

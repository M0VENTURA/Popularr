"""Efficiency and diagnostic fixes for queue maintenance.

Covers:
* bulk discovery dedupe + library counting (the cleanup hook's N+1 queries),
* album-art miss caching across a multi-track import,
* the completion pass time budget,
* DB-clock stuck reset ages and per-row reset reasons.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest


class _Row:
    def __init__(self, mapping):
        self._mapping = mapping


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def first(self):
        return self.fetchone()


class _Session:
    def __init__(self, rows_per_query):
        self._rows_per_query = list(rows_per_query)
        self.statements: list[tuple[str, dict | None]] = []

    def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        rows = self._rows_per_query.pop(0) if self._rows_per_query else []
        return _Result(rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestBulkDiscoveryQueries:
    def test_bulk_existing_lookup_matches_any_candidate(self, monkeypatch):
        from db.repositories import queue_admin as qadmin

        session = _Session([
            [
                _Row({"file_path": "/downloads/A.mp3", "found_filename": "A.mp3"}),
            ],
        ])
        monkeypatch.setattr(qadmin, "db_session", lambda: session)

        matched = qadmin.find_existing_discovered_file_values([
            ("/downloads/A.mp3", "A.mp3", "Artist/A.mp3"),
        ])

        assert matched == {"/downloads/A.mp3", "A.mp3"}
        assert len(session.statements) == 1
        sql, params = session.statements[0]
        assert "file_path IN" in sql
        assert "found_filename IN" in sql
        assert set(params["values"]) == {
            "/downloads/A.mp3", "A.mp3", "Artist/A.mp3",
        }

    def test_bulk_existing_lookup_chunks_values(self, monkeypatch):
        from db.repositories import queue_admin as qadmin

        session = _Session([[], []])
        monkeypatch.setattr(qadmin, "db_session", lambda: session)

        matched = qadmin.find_existing_discovered_file_values(
            [
                ("/downloads/A.mp3", "A.mp3", "A/A.mp3"),
                ("/downloads/B.mp3", "B.mp3", "B/B.mp3"),
            ],
            chunk_size=3,
        )

        assert matched == set()
        assert len(session.statements) == 2

    def test_enqueue_uses_bulk_values_without_per_file_queries(self, monkeypatch):
        from services.downloads import download_scan_service as dss

        def _unexpected(**kwargs):
            raise AssertionError("per-file lookup ran despite bulk values")

        class _File:
            def __init__(self, full_path, filename, rel_path):
                self.full_path = full_path
                self.filename = filename
                self.rel_path = rel_path

        monkeypatch.setattr(dss, "find_existing_discovered_file", _unexpected)

        stats = dss.enqueue_discovered_files(
            [
                _File("/downloads/A.mp3", "A.mp3", "A/A.mp3"),
                _File("/downloads/B.mp3", "B.mp3", "B/B.mp3"),
            ],
            existing_values={"/downloads/A.mp3", "B.mp3"},
        )

        assert stats["already_in_queue"] == 2
        assert stats["queued"] == 0

    def test_library_count_is_batched(self, monkeypatch):
        from services.downloads import download_scan_service as dss

        session = _Session([
            [_Row({"file_path": "/downloads/A.mp3"})],
            [_Row({"file_path": "/downloads/C.mp3"})],
        ])
        monkeypatch.setattr(dss, "db_session", lambda: session)

        count = dss._count_library_file_paths(
            ["/downloads/A.mp3", "/downloads/B.mp3", "/downloads/C.mp3"],
            chunk_size=2,
        )

        assert count == 2
        assert len(session.statements) == 2
        assert all("file_path IN" in sql for sql, _ in session.statements)


class TestAlbumArtMissCache:
    def test_repeated_album_art_misses_do_not_retry_every_provider(
        self, monkeypatch
    ):
        from services.enrichment import album_art_service as aas

        aas._album_art_miss_cache.clear()
        calls: dict[str, int] = {}

        def _missing(name):
            def _fetch(*args, **kwargs):
                calls[name] = calls.get(name, 0) + 1
                return None

            return _fetch

        for name in (
            "fetch_album_art_from_navidrome",
            "fetch_album_art_from_musicbrainz",
            "fetch_album_art_from_discogs",
            "fetch_album_art_from_audiodb",
        ):
            monkeypatch.setattr(aas, name, _missing(name))
        monkeypatch.setattr(
            aas, "fetch_album_art_record", lambda artist, album: (None, None, None)
        )
        monkeypatch.setattr(aas, "db_session", lambda: _Session([[]]))

        try:
            assert aas.get_or_fetch_album_art("Artist", "Album") == (None, None)
            assert aas.get_or_fetch_album_art("Artist", "Album") == (None, None)

            assert calls == {
                "fetch_album_art_from_navidrome": 1,
                "fetch_album_art_from_musicbrainz": 1,
                "fetch_album_art_from_discogs": 1,
                "fetch_album_art_from_audiodb": 1,
            }
        finally:
            aas._album_art_miss_cache.clear()


class TestCompletionPassBudget:
    def test_defers_items_once_the_pass_budget_is_spent(self, monkeypatch):
        import time as time_module

        from db.repositories import queue as queue_repo
        import api_clients.slskd_http as slskd_http
        import services.downloads.download_scan_service as scan_svc
        import services.downloads.download_completion_service as dcs

        rows = [
            _Row({"id": 1, "status": "downloading"}),
            _Row({"id": 2, "status": "downloading"}),
            _Row({"id": 3, "status": "downloading"}),
        ]
        monkeypatch.setattr(dcs, "_COMPLETION_PASS_BUDGET_SECONDS", 0.01)
        monkeypatch.setattr(dcs, "_reconcile_stale_moving", lambda: {})
        monkeypatch.setattr(dcs, "_db_now_naive", lambda: datetime.now())
        monkeypatch.setattr(
            queue_repo, "get_queue_status_counts", lambda: {"downloading": 3}
        )
        monkeypatch.setattr(slskd_http, "get_slskd_client", lambda: None)
        monkeypatch.setattr(scan_svc, "resolve_downloads_dir", lambda: "/downloads")
        monkeypatch.setattr(dcs, "_scan_download_filesystem", lambda directory: [])
        monkeypatch.setattr(dcs, "_collect_slskd_completed_map", lambda *a, **k: {})
        monkeypatch.setattr(dcs, "_load_claimed_files", lambda: set())
        monkeypatch.setattr(dcs, "db_session", lambda: _Session([rows]))

        processed: list[int] = []

        def _fake_process(item, **kwargs):
            processed.append(item["id"])
            time_module.sleep(0.02)

        monkeypatch.setattr(dcs, "_process_single_downloading_item", _fake_process)

        stats = dcs.check_completed_downloads()

        assert processed == [1], "the pass kept starting items after the budget"
        assert stats["deferred"] == 2


class TestStuckResetDiagnostics:
    def test_age_is_taken_from_the_db_clock(self, monkeypatch):
        from services.queue import queue_cleanup_service as qcs

        captured: list[dict] = []

        def _warning(message, **kwargs):
            captured.append({"message": message, **kwargs})

        monkeypatch.setattr(qcs.logger, "warning", _warning)
        now = datetime(2026, 12, 23, 15, 44, 55)
        row = _Row({
            "id": 12347,
            "updated_at": now - timedelta(minutes=2),
            "slskd_progress_at": now - timedelta(minutes=40),
            "updated_age_seconds": 120,
            "progress_age_seconds": 2400,
            "slskd_transfer_id": None,
            "found_filename": "x.flac",
            "retry_count": 0,
        })

        qcs._log_stuck_resets(
            [row],
            old_status="downloading",
            new_status="failed",
            reason="fallback",
            reason_for_row=lambda value: qcs._downloading_reset_reason(value, 1200),
        )

        assert len(captured) == 1
        assert captured[0]["age_seconds"] == 120
        assert captured[0]["progress_age_seconds"] == 2400
        assert "no byte progress" in captured[0]["reset_reason"]

    def test_downloading_reset_reason_names_the_trigger(self):
        from services.queue import queue_cleanup_service as qcs

        assert "no update" in qcs._downloading_reset_reason(
            {"updated_age_seconds": 4000, "progress_age_seconds": 100}, 1200
        )
        assert "no byte progress" in qcs._downloading_reset_reason(
            {"updated_age_seconds": 120, "progress_age_seconds": 1300}, 1200
        )

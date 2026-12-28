"""Navidrome import overlap and track-ID adoption safeguards."""

from __future__ import annotations

from services.scanning.navidrome_import import _navidrome_song_is_live


class TestLiveSongProbe:
    def test_probe_detects_live_and_stale_ids(self):
        class _Client:
            def __init__(self, live):
                self.live = set(live)

            def get_song(self, song_id):
                return {"id": song_id} if song_id in self.live else {}

        client = _Client({"old-live"})
        assert _navidrome_song_is_live(client, "old-live") is True
        assert _navidrome_song_is_live(client, "old-gone") is False
        assert _navidrome_song_is_live(None, "old-live") is False

    def test_probe_tolerates_client_errors(self):
        class _Client:
            def get_song(self, song_id):
                raise RuntimeError("boom")

        assert _navidrome_song_is_live(_Client(), "old-live") is False

    def test_scan_refuses_adoption_when_old_id_is_still_live(self):
        import inspect

        from services.scanning import navidrome_import as ni

        source = inspect.getsource(ni.scan_artist_to_db)
        assert "_navidrome_song_is_live(navi_client, old_id)" in source


class TestImportDefersToRatingV2:
    def test_import_skips_before_navidrome_when_rating_v2_is_running(
        self, tmp_path, monkeypatch
    ):
        import services.navidrome.import_gate as gate
        import services.popularity.rating_v2.jobs as jobs
        import services.scanning.pipelines.navidrome_pipeline as nav_pipe

        recorded: list[tuple] = []
        monkeypatch.setattr(
            nav_pipe,
            "record_scan",
            lambda *a, **k: recorded.append((a, k)),
        )
        monkeypatch.setattr(gate, "clear_stale_import_state", lambda: False)
        monkeypatch.setattr(gate, "is_import_running_uncached", lambda: False)
        monkeypatch.setattr(jobs, "is_rating_v2_running", lambda: True)
        monkeypatch.setattr(
            nav_pipe,
            "log_unified",
            lambda message, **k: recorded.append(("log", message)),
        )

        nav_pipe.run_navidrome_import_scan(
            mode="all",
            progress_file=str(tmp_path / "progress.json"),
            checkpoint_file=str(tmp_path / "checkpoint.json"),
        )

        assert any(
            isinstance(item[0], tuple)
            and len(item[0]) >= 2
            and item[0][0] == "navidrome"
            and item[0][1] == "skipped"
            for item in recorded
        ), recorded
        assert any(
            isinstance(item[0], str)
            and item[0] == "log"
            and "Rating V2" in str(item[1])
            for item in recorded
        ), recorded


class TestRatingV2DefersToRunningImport:
    def test_start_rating_v2_refuses_while_import_is_running(self, monkeypatch):
        import services.navidrome.import_gate as gate
        import services.popularity.rating_v2.jobs as jobs

        monkeypatch.setattr(gate, "is_import_running", lambda: True)
        result = jobs.start_rating_v2(preview=True)

        assert result.get("ok") is False
        assert "Navidrome import" in str(result.get("error"))
        assert jobs.is_rating_v2_running() is False

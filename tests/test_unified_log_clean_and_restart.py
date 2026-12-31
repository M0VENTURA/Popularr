"""Unified scan log cleanup + server restart banner in every log stream."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from helpers import logging_config as lc

REPO_ROOT = Path(__file__).resolve().parent.parent


def _record(name: str, message: str, level: int = logging.INFO) -> logging.LogRecord:
    rec = logging.LogRecord(
        name=name, level=level, pathname=__file__, lineno=1, msg=message,
        args=(), exc_info=None,
    )
    logging.Logger(name).filter(rec)
    return rec


class TestUnifiedLogAllowlist:
    def test_scan_namespaces_are_kept(self):
        f = lc.UnifiedLogFilter()
        for name, msg in [
            ("popularr.unified", "[SCAN] [1/10] Artist — Album · 12 tracks"),
            ("popularr.unified", "[SCAN] [WARN] No result for 10m 01s — still running"),
            ("popularr.restart", "========== SERVER RESTART =========="),
            ("services.popularity.scan_stage_runner", "Album release year unified"),
            ("services.popularity.pipeline", "Popularity scan interrupted by database outage"),
            ("services.popularity.stages.album_stage", "Album stars posted"),
            ("services.popularity.stages.finalise_stage", "Album finalisation complete"),
            ("services.popularity.rating_v2.service", "[RATING_V2] Stars written 1,200/1,300"),
            ("services.scanning.scan_session_service", "Scan session claimed scan_type='full_scan'"),
            ("services.scanning.pipeline", "Artist scan started"),
            ("services.metadata.album_tag_sync_service", "Album file tags synced"),
            ("services.enrichment.cover_detector_impl", "Starting cover detection"),
        ]:
            assert f.filter(_record(name, msg)) is True, name

    def test_startup_milestones_are_kept(self):
        f = lc.UnifiedLogFilter()
        for name, msg in [
            ("helpers.app_bootstrap", "All application blueprints successfully registered total=27"),
            ("helpers.test_site_mode", "UI active — serving the rebuilt tree"),
            ("helpers.leader_lock", "[LEADER] this process owns the background workers"),
            ("helpers.task_manager", "[RETRY_SCHEDULER] Auto-start on boot: ENABLED"),
            ("app", "Another worker is the leader. Running in web-only mode."),
            ("services.scheduler.scheduler_service", "Queue processor is managed externally — scheduler queue job disabled"),
        ]:
            assert f.filter(_record(name, msg)) is True, (name, msg)

    def test_startup_allowlist_does_not_admit_recurring_worker_noise(self):
        f = lc.UnifiedLogFilter()
        for name, msg in [
            ("helpers.task_manager", "retry scheduler tick complete"),
            ("services.scheduler.scheduler_service", "Transient DB error in jobstore attempt=1"),
            ("services.scheduler.scheduler_service", "Drained the Navidrome rating push queue pushed=2"),
            ("helpers.app_bootstrap", "Reloaded one blueprint after a retry"),
        ]:
            assert f.filter(_record(name, msg)) is False, (name, msg)

    def test_low_value_scan_internals_are_dropped(self):
        f = lc.UnifiedLogFilter()
        for name, msg in [
            ("services.popularity.popularity_sources", "Preloaded ListenBrainz album tracklist"),
            ("services.popularity.stages.track_stage", "ListenBrainz score reconciled from its listen count"),
            ("services.popularity.release_cache_service", "[RELEASE_CACHE] Artist releases cached"),
            ("services.metadata.album_missing_service", "Missing-track list healed against the library"),
            ("services.popularity.scan_stage_runner", "[SCAN] section completed section='enrich_album'"),
            ("popularr.unified", "[SCAN] Still checking 10/100 albums · no new result for 15s"),
        ]:
            assert f.filter(_record(name, msg)) is False, name

    def test_non_scan_namespaces_are_dropped(self):
        f = lc.UnifiedLogFilter()
        for name, msg in [
            ("services.catalogue_mutation_lock", "catalogue mutation lock held"),
            ("api_clients.musicbrainz_http", "GET release returned 200"),
            ("services.playlists.playlist_service", "Cover set for playlist"),
            ("services.downloads.download_completion_service", "Download completed"),
            ("services.queue.queue_worker", "Queue worker cycle"),
            ("db.engine", "Connection pool reset"),
            ("routes.album_routes", "Applied MusicBrainz ID"),
            ("__main__", "Queue worker startup state"),
        ]:
            assert f.filter(_record(name, msg)) is False, name

    def test_import_and_queue_prefixed_messages_are_dropped_even_in_scan_loggers(self):
        f = lc.UnifiedLogFilter()
        for msg in (
            "[NAVIDROME_IMPORT] track ID adopted",
            "[QUEUE] searching Soulseek",
            "[SEARCH] results in 12s",
            "[PLAYLISTS] Created Navidrome playlist",
        ):
            assert f.filter(_record("services.scanning.pipeline", msg)) is False, msg

    def test_actual_routing_keeps_bootstrap_noise_out_of_unified_scan_log(
        self, monkeypatch, tmp_path
    ):
        original_path = os.environ.get("LOG_PATH")
        monkeypatch.setenv("LOG_PATH", str(tmp_path))
        lc.setup_logging("RoutingProbe")
        try:
            logging.getLogger("helpers.app_bootstrap").info("BOOTSTRAP_NOISE_PROBE")
            logging.getLogger("services.popularity.scan_stage_runner").info(
                "SCAN_NARRATIVE_PROBE"
            )
            logging.getLogger("services.catalogue_mutation_lock").info("LOCK_NOISE_PROBE")
            for name in ("", "popularr.unified"):
                for h in logging.getLogger(name).handlers:
                    h.flush()
            unified = (tmp_path / "unified_scan.log").read_text(encoding="utf-8", errors="ignore")
            info = (tmp_path / "info.log").read_text(encoding="utf-8", errors="ignore")
            assert "SCAN_NARRATIVE_PROBE" in unified
            assert "BOOTSTRAP_NOISE_PROBE" not in unified
            assert "LOCK_NOISE_PROBE" not in unified
            # Other logs still keep the application/infrastructure lines.
            assert "BOOTSTRAP_NOISE_PROBE" in info
            assert "LOCK_NOISE_PROBE" in info
        finally:
            for h_name in (
                "", "popularr.unified", "popularr.navidrome_import",
                "popularr.musicbrainz", "popularr.activity",
            ):
                for h in list(logging.getLogger(h_name).handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
            if original_path is None:
                monkeypatch.delenv("LOG_PATH", raising=False)
            else:
                monkeypatch.setenv("LOG_PATH", original_path)
            lc.setup_logging("WebUI")


class TestRestartBannerReachesEveryLogFile:
    def test_server_restart_banner_is_written_to_all_six_logs(
        self, monkeypatch, tmp_path
    ):
        original_path = os.environ.get("LOG_PATH")
        monkeypatch.setenv("LOG_PATH", str(tmp_path))
        lc.setup_logging("RestartProbe")
        try:
            for h_name in (
                "", "popularr.unified", "popularr.navidrome_import",
                "popularr.musicbrainz", "popularr.activity",
            ):
                for h in logging.getLogger(h_name).handlers:
                    h.flush()
            for filename in (
                "unified_scan.log",
                "activity.log",
                "navidrome_import.log",
                "musicbrainz.log",
                "error.log",
                "debug.log",
            ):
                path = tmp_path / filename
                assert path.exists(), f"{filename} was not created"
                text = path.read_text(encoding="utf-8", errors="ignore")
                assert "SERVER RESTART" in text, f"{filename} has no restart banner"
            # The restart line is emitted once, not duplicated through the
            # navidrome/musicbrainz error_file handlers.
            error_text = (tmp_path / "error.log").read_text(
                encoding="utf-8", errors="ignore"
            )
            assert error_text.count("SERVER RESTART") == 1
        finally:
            for h_name in (
                "", "popularr.unified", "popularr.navidrome_import",
                "popularr.musicbrainz", "popularr.activity",
            ):
                for h in list(logging.getLogger(h_name).handlers):
                    try:
                        h.close()
                    except Exception:
                        pass
            if original_path is None:
                monkeypatch.delenv("LOG_PATH", raising=False)
            else:
                monkeypatch.setenv("LOG_PATH", original_path)
            lc.setup_logging("WebUI")


class TestRestartBannerViewerStyle:
    def test_viewer_marks_restart_lines_with_dedicated_class(self):
        js = (
            REPO_ROOT / "test_site" / "static" / "js" / "pages" / "logs.js"
        ).read_text(encoding="utf-8")
        css = (
            REPO_ROOT / "test_site" / "static" / "css" / "logs.css"
        ).read_text(encoding="utf-8")
        assert "SERVER RESTART" in js
        assert "log-restart" in js
        assert ".log-line.log-restart" in css

    def test_viewer_has_colour_families_for_scan_narrative(self):
        js = (
            REPO_ROOT / "test_site" / "static" / "js" / "pages" / "logs.js"
        ).read_text(encoding="utf-8")
        css = (
            REPO_ROOT / "test_site" / "static" / "css" / "logs.css"
        ).read_text(encoding="utf-8")
        for tone in (
            "start", "end", "album", "track",
            "rating", "playlist", "heartbeat", "detail",
        ):
            assert f"return '{tone}'" in js
            assert f".log-line.log-scan-{tone}" in css, tone
        for tag in (
            "log-tag-scan", "log-tag-fullscan", "log-tag-popularity",
            "log-tag-finalise", "log-tag-rating", "log-tag-playlist",
            "log-tag-logger",
        ):
            assert tag in js and f".{tag}" in css, tag
        assert "log-stars" in js and ".log-stars" in css

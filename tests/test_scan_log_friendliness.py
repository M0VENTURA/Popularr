"""Friendly scan narrative: clear album/stage lines, technical detail in debug."""

from __future__ import annotations

from pathlib import Path

from helpers import config_helpers as ch
from helpers import scan_log


def _capture(monkeypatch) -> list[str]:
    lines: list[str] = []

    def _emit(message, **kwargs):
        lines.append(str(message))

    from helpers import logging_config as lc

    monkeypatch.setattr(lc, "log_unified", _emit)
    monkeypatch.setattr(
        lc, "log_unified_level", lambda message, level="info", **k: _emit(message)
    )
    monkeypatch.setattr(
        lc, "log_scan_detail", lambda message, **k: lines.append("DEBUG " + str(message))
    )
    return lines


class TestFriendlyScanLines:
    def test_scan_start_is_readable_and_omits_internal_context(self, monkeypatch):
        lines = _capture(monkeypatch)
        scan_log.scan_started(
            scope="Various Artists — Punk Goes Metal",
            mode="Normal Scan (single album)",
            albums=1,
            tracks=27,
            scan_id="scan-207715",
            force=False,
        )
        line = lines[0]
        assert "Starting Normal Scan (single album)" in line
        assert "Various Artists — Punk Goes Metal" in line
        assert "1 album(s)" in line and "27 track(s)" in line
        assert "scan_id=" not in line
        assert "force=" not in line
        assert "event=scan.started" in line

    def test_album_start_does_not_repeat_the_artist(self, monkeypatch):
        lines = _capture(monkeypatch)
        scan_log.album_started(
            index=1,
            total=1,
            album="Various Artists — Punk Goes Metal",
            tracks=27,
            artist="Various Artists",
        )
        line = lines[0]
        assert "[1/1]" in line
        assert line.count("Various Artists") == 1
        assert "Punk Goes Metal" in line
        assert "27 tracks" in line
        assert "event=album.started" in line

    def test_track_lines_name_the_track_artist_without_ids(self, monkeypatch):
        lines = _capture(monkeypatch)
        cfg = ch.get_scan_logging_config(
            {
                "logging": {
                    "progress": {
                        "show_track_starts": True,
                        "show_track_completions": True,
                    }
                }
            }
        )
        scan_log.track_started(
            "Rocker",
            artist="The Vibrators",
            album="Punk Goes Metal",
            track_id="171V5oli542ySj5Rm8mW2o",
            config=cfg,
        )
        scan_log.track_checked(
            index=1,
            total=27,
            title="Rocker",
            score=80.0,
            track_id="171V5oli542ySj5Rm8mW2o",
            config=cfg,
        )
        info_lines = [line for line in lines if not line.startswith("DEBUG ")]
        joined = "\n".join(info_lines)
        assert "Checking: Rocker — The Vibrators" in joined
        assert "Checked 1/27: Rocker" in joined
        assert "track_id=" not in joined
        assert any(
            line.startswith("DEBUG ") and "track_id=" in line for line in lines
        ), "technical detail should still be available at debug level"

    def test_final_results_include_star_distribution(self, monkeypatch):
        lines = _capture(monkeypatch)
        cfg = ch.get_scan_logging_config(
            {"logging": {"results": {"show_final_ratings": True}}}
        )
        scan_log.album_final_results(
            "Punk Goes Metal",
            [
                {"title": "Rocker", "stars": 5, "final_score": 84.0, "genres": "Punk"},
                {"title": "One", "stars": 3, "final_score": 40.0, "genres": "Punk"},
            ],
            config=cfg,
        )
        joined = "\n".join(lines)
        assert "Final results: Punk Goes Metal" in joined
        assert "Distribution: 5★: 1 | 4★: 0 | 3★: 1 | 2★: 0 | 1★: 0" in joined


class TestTechnicalNoiseStaysOutOfTheNarrative:
    def test_scan_config_dump_is_debug_only(self):
        src = (
            Path(__file__).resolve().parents[1]
            / "services" / "popularity" / "pipeline.py"
        ).read_text(encoding="utf-8")
        start = src.index("def _log_scan_config")
        end = src.index("\ndef _is_db_outage_error", start)
        body = src[start:end]
        assert "log_scan_detail(" in body
        assert "log_unified(" not in body

    def test_rating_canonical_links_are_debug_only(self):
        src = (
            Path(__file__).resolve().parents[1]
            / "services" / "popularity" / "rating_v2" / "engine.py"
        ).read_text(encoding="utf-8")
        idx = src.index("CANONICAL_LINK_CREATED track=%s studio=%s")
        snippet = src[max(0, idx - 120): idx]
        assert "logger.debug(" in snippet
        assert "logger.info(" not in snippet

    def test_unified_filter_keeps_scan_narrative_but_drops_internal_lines(self):
        import logging

        from helpers import logging_config as lc

        filt = lc.UnifiedLogFilter()

        def _record(name, message):
            return logging.LogRecord(
                name=name,
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg=message,
                args=(),
                exc_info=None,
            )

        assert filt.filter(
            _record(
                "popularr.unified",
                "[SCAN] 🎵 Starting Normal Scan (single album): "
                "Various Artists — Punk Goes Metal · 1 album · 27 tracks",
            )
        )
        assert filt.filter(
            _record(
                "popularr.unified",
                "[POPULARITY_PIPELINE] Starting popularity scan — "
                "Various Artists — Punk Goes Metal",
            )
        )
        for message in (
            "CANONICAL_LINK_CREATED track=abc studio=def",
            "[FINALISE_TIMING] artist='Various Artists' total=0.001s",
            "SCAN section completed section='album_track_phase' elapsed_s=1",
        ):
            assert filt.filter(
                _record("services.popularity.scan_stage_runner", message)
            ) is False, message

    def test_section_timings_and_concurrency_init_are_debug_only(self):
        root = Path(__file__).resolve().parents[1]
        runner = (
            root / "services" / "popularity" / "scan_stage_runner.py"
        ).read_text(encoding="utf-8")
        idx = runner.index('"[SCAN] section completed"')
        assert "logger.debug(" in runner[max(0, idx - 200): idx]
        concurrency = (
            root / "services" / "scanning" / "scan_concurrency.py"
        ).read_text(encoding="utf-8")
        idx = concurrency.index("Concurrent scan cap initialised")
        assert "logger.debug(" in concurrency[max(0, idx - 120): idx]

"""Essentia scan pipeline helper."""

from __future__ import annotations

import structlog

from helpers.config_helpers import get_config
from services.scanning.scan_state import write_progress_file

logger = structlog.get_logger(__name__)


def run_essentia_pipeline(
    *,
    progress_file: str,
    force: bool = False,
    artist_filter: str = "",
    album_filter: str = "",
    track_id_filter: str = "",
    resume_from_artist: str = "",
) -> str:
    """Run Essentia local mood/genre enrichment.

    Returns the terminal status (``completed`` / ``stopped`` / ``failed``) so
    the caller's scan-session row states what actually happened — the scanner
    exits early with a ``skipped``/``error`` result when the script is missing
    or the tag-write policy forbids writing, and reporting that as "completed"
    is what made a scan that never started look like a successful one.
    """
    from services.scanning.pipelines.essentia_scanner import run_essentia_mood_scan

    try:
        cfg = get_config() or {}
        essentia_cfg = cfg.get("essentia", {}) if isinstance(cfg, dict) else {}

        logger.info(
            "Essentia scan pipeline starting",
            script_path=str(essentia_cfg.get("script_path", "") or ""),
            models_dir=str(essentia_cfg.get("models_dir", "") or ""),
            force=force,
        )
        write_progress_file(progress_file, "essentia_mood_scan", True, {"status": "running"})

        result = run_essentia_mood_scan(
            script_path=essentia_cfg.get("script_path", ""),
            models_dir=essentia_cfg.get("models_dir", ""),
            mood_threshold=float(essentia_cfg.get("mood_threshold", 0.005)),
            per_file_timeout=int(essentia_cfg.get("per_file_timeout", 300)),
            force=force,
            progress_file=progress_file,
            tag_genres=bool(essentia_cfg.get("tag_genres", False)),
            num_genres=int(essentia_cfg.get("num_genres", 3)),
            genre_threshold=float(essentia_cfg.get("genre_threshold", 15.0)),
            genre_format=essentia_cfg.get("genre_format", "parent_child"),
            tag_moods=bool(essentia_cfg.get("tag_moods", True)),
            parse_json_features=bool(essentia_cfg.get("parse_json_features", True)),
            delete_json_after_import=bool(essentia_cfg.get("delete_json_after_import", True)),
            json_output_dir=str(essentia_cfg.get("json_output_dir", "") or "").strip(),
            artist_filter=artist_filter,
            album_filter=album_filter,
            track_id_filter=track_id_filter,
            resume_from_artist=resume_from_artist,
            cpu_nice=int(essentia_cfg.get("cpu_nice", 10)),
            inter_file_delay=float(essentia_cfg.get("inter_file_delay", 0.0)),
            write_file_tags=bool(essentia_cfg.get("write_file_tags", True)),
        )

        if result.get("stopped"):
            write_progress_file(progress_file, "essentia_mood_scan", False, {"status": "stopped", "exit_code": 0})
            return "stopped"
        if result.get("error"):
            logger.warning(
                "Essentia scan did not run",
                reason=str(result.get("error")),
                skipped=str(result.get("skipped") or ""),
            )
            write_progress_file(progress_file, "essentia_mood_scan", False, {"status": "error", "error": result.get("error"), "exit_code": 1})
            return "failed"
        if result.get("skipped"):
            logger.warning(
                "Essentia scan skipped",
                reason=str(result.get("skipped")),
                detail=str(result.get("error") or ""),
            )
            write_progress_file(progress_file, "essentia_mood_scan", False, {"status": "skipped", "error": result.get("error"), "exit_code": 0})
            return "stopped"
        write_progress_file(progress_file, "essentia_mood_scan", False, {"status": "complete", "exit_code": 0})
        return "completed"

    except Exception as exc:
        logger.exception("Essentia pipeline failed", error=str(exc))
        write_progress_file(progress_file, "essentia_mood_scan", False, {"status": "error", "error": str(exc), "exit_code": 1})
        raise

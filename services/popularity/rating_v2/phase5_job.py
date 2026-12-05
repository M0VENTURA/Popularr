"""Background Phase 5 dry-run job for the Config page and Dashboard.

Read-only: computes V2 ratings and validation summaries, writes artifacts under
the state directory, and never applies stars/genres/playlists.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from helpers.config_helpers import get_state_directory
from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library
from services.popularity.rating_v2.phase5_validation import (
    export_dry_run,
    rating_distribution,
    validate_album_caps,
    validate_generated_playlists,
    validate_genre_provenance,
    validate_playlist_invariants,
    validate_singles,
)
from services.popularity.rating_v2.service import load_rating_v2_rows

_LOCK = threading.Lock()
_RUNNING = False
STATUS_FILE = "phase5_dry_run_status.json"
REPORT_FILE = "phase5_dry_run_report.json"
CSV_FILE = "phase5_dryrun.csv"


def _state_dir() -> Path:
    try:
        return Path(get_state_directory())
    except Exception:
        return Path(os.environ.get("SCAN_STATE_DIR", "/state"))


def _path(name: str) -> Path:
    return _state_dir() / name


def _write(payload: dict[str, Any]) -> None:
    path = _path(STATUS_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def get_phase5_dry_run_status() -> dict[str, Any]:
    path = _path(STATUS_FILE)
    if not path.exists():
        return {"status": "never_run"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "unknown"}


def start_phase5_dry_run() -> dict[str, Any]:
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return {"ok": False, "status": "running", "message": "already running"}
        _RUNNING = True
    _write({
        "status": "running",
        "started_at": datetime.now().isoformat(),
        "report_path": str(_path(REPORT_FILE)),
        "csv_path": str(_path(CSV_FILE)),
    })

    def _run() -> None:
        global _RUNNING
        try:
            from services.catalogue_mutation_lock import catalogue_lock_status

            lock_state = catalogue_lock_status()
            held = bool(lock_state.get("held"))
            csv_path = _path(CSV_FILE)
            dry = export_dry_run(csv_path)
            rows = load_rating_v2_rows()
            results = rate_library(rows)
            cfg = get_rating_v2_config()
            report = {
                "status": "done",
                "result": "PARTIAL" if held else "COMPLETE",
                "lock_warning": (
                    f"catalogue mutation lock held by {lock_state.get('job')} "
                    f"(pid {lock_state.get('pid')}) since "
                    f"{lock_state.get('held_since')}"
                ) if held else "",
                "completed_at": datetime.now().isoformat(),
                "tracks": len(rows),
                "material_deltas": len(dry.get("material_deltas") or []),
                "deltas": dry.get("deltas") or {},
                "rating_distribution": rating_distribution(rows, results),
                "album_caps": validate_album_caps(rows, results, cfg),
                "singles": validate_singles(rows, results),
                "playlists": validate_generated_playlists(),
                "playlist_invariants": validate_playlist_invariants(),
                "genres": validate_genre_provenance(),
                "csv_path": str(csv_path),
            }
            _path(REPORT_FILE).write_text(
                json.dumps(report, indent=2, default=str), encoding="utf-8"
            )
            _write(report)
        except Exception as exc:
            _write({
                "status": "failed",
                "completed_at": datetime.now().isoformat(),
                "error": str(exc),
            })
        finally:
            with _LOCK:
                _RUNNING = False

    threading.Thread(target=_run, name="phase5-dry-run", daemon=True).start()
    return {"ok": True, "status": "running"}

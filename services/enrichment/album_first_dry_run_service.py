"""Run ``tools/album_first_dry_run.py`` from the Config page.

WHY A SUBPROCESS
----------------
The tool is deliberately standalone: it disables logging and reconfigures
structlog at import time (``logging.disable(CRITICAL)``) so its own run is quiet.
Importing it into the web process would therefore silence the application's logs
for the rest of the process's life. Running it as a child process keeps that
meddling isolated and makes "the Config button runs the same command you would
type" literally true.

READ-ONLY
---------
The tool never writes: it reads the library, computes the ALBUM-FIRST + v2
report, calls ``session.rollback()`` and prints. This service only captures that
stdout — there is no apply path here, and none should be added without the same
preview/apply confirmation the other genre actions use.

PROGRESS
--------
The report can take minutes on a large library, so the run happens on a daemon
thread and its state is published to a ``scan_states`` row (like the
genre/playlist resync). The Config card polls the row and shows the finished
report; the text is small enough to ride in ``extra_data.dry_run_report``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

#: Dedicated ``scan_states`` row — never a real scan type, so it cannot be
#: resumed or mistaken for a scan.
SCAN_TYPE = "album_first_dry_run"
PROGRESS_FILE = f"{SCAN_TYPE}_progress.json"

#: The tool loads the whole library and runs a per-album selection in pure
#: Python; a 69k-track library is minutes, not seconds.
DEFAULT_TIMEOUT_SECONDS = 1800.0

#: A progress row older than this is a dead job (daemon thread killed by a
#: restart), not a running one.
_PROGRESS_STALE_SECONDS = 15 * 60

_LOCK = threading.Lock()
_RUNNING = False


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def tool_path() -> str:
    """Absolute path of the dry-run tool (kept public for the test/route)."""
    return os.path.join(_repo_root(), "tools", "album_first_dry_run.py")


def _timeout_seconds() -> float:
    raw = str(os.environ.get("ALBUM_FIRST_DRY_RUN_TIMEOUT_SECONDS") or "").strip()
    if raw:
        try:
            return max(10.0, float(raw))
        except (TypeError, ValueError):
            pass
    return DEFAULT_TIMEOUT_SECONDS


def _write_progress(
    *,
    running: bool,
    percent: float,
    phase: str,
    detail: str = "",
    status: str | None = None,
    report: str | None = None,
    error: str = "",
) -> None:
    """Publish one progress frame. A progress write must never abort the run."""
    try:
        from services.scanning.scan_state import write_progress_with_current_artist

        extra: dict[str, Any] = {
            "status": status or ("running" if running else "complete"),
            "mode": SCAN_TYPE,
            "percent_complete": max(0.0, min(100.0, float(percent))),
            "current_stage": phase,
            "current_item": detail,
            "processed_items": 0,
            "total_items": 0,
        }
        if report is not None:
            extra["dry_run_report"] = report
        if error:
            extra["error"] = error
        write_progress_with_current_artist(
            PROGRESS_FILE, SCAN_TYPE, running, extra=extra
        )
    except Exception as exc:
        logger.debug("Album-first dry run progress write failed", error=str(exc))


def _progress_row_is_stale(
    state: dict[str, Any], stale_after: float = _PROGRESS_STALE_SECONDS
) -> bool:
    if not state.get("is_running"):
        return False
    raw = str(state.get("last_updated") or "").strip()
    if not raw:
        return False
    try:
        from datetime import datetime

        updated = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return False
    now = datetime.now(updated.tzinfo) if updated.tzinfo else datetime.now()
    return (now - updated).total_seconds() > stale_after


def is_running() -> bool:
    """True while this process, or a live progress row, says a run is going."""
    if _RUNNING:
        return True
    try:
        from services.scanning.scan_state import read_progress_file

        state = read_progress_file(PROGRESS_FILE) or {}
        return bool(state.get("is_running")) and not _progress_row_is_stale(state)
    except Exception:
        return False


def _claim() -> bool:
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return False
        _RUNNING = True
        return True


def _release() -> None:
    global _RUNNING
    with _LOCK:
        _RUNNING = False


def run_album_first_dry_run(*, timeout: float | None = None) -> dict[str, Any]:
    """Execute the tool and capture its report. Returns a plain dict."""
    command = [sys.executable, tool_path()]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=_repo_root(),
            capture_output=True,
            text=True,
            # The report contains non-ASCII (em dashes); a host locale that is
            # not UTF-8 must not turn a successful run into a decode failure.
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout or _timeout_seconds()),
        )
    except subprocess.TimeoutExpired:
        elapsed = round(time.monotonic() - started, 1)
        return {
            "ok": False,
            "report": "",
            "error": (
                f"Dry run timed out after {int(timeout or _timeout_seconds())}s. "
                "It may still be loading; raise ALBUM_FIRST_DRY_RUN_TIMEOUT_SECONDS "
                "if the library is very large."
            ),
            "seconds": elapsed,
            "command": " ".join(command),
        }
    except Exception as exc:
        return {
            "ok": False,
            "report": "",
            "error": f"{type(exc).__name__}: {exc}",
            "seconds": round(time.monotonic() - started, 1),
            "command": " ".join(command),
        }

    elapsed = round(time.monotonic() - started, 1)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        return {
            "ok": False,
            "report": stdout.strip(),
            "error": (stderr.strip() or f"exit code {proc.returncode}"),
            "seconds": elapsed,
            "command": " ".join(command),
        }
    return {
        "ok": True,
        "report": stdout.strip(),
        "error": "",
        "seconds": elapsed,
        "command": " ".join(command),
    }


def start_album_first_dry_run(*, timeout: float | None = None) -> dict[str, Any]:
    """Start the read-only dry run on a background thread."""
    if not _claim():
        return {"ok": True, "started": False, "already_running": True}

    _write_progress(
        running=True,
        percent=5.0,
        phase="Loading",
        detail="Reading the library and computing the album-first report…",
    )

    def _run() -> None:
        try:
            result = run_album_first_dry_run(timeout=timeout)
            if result.get("ok"):
                _write_progress(
                    running=False,
                    percent=100.0,
                    phase="Complete",
                    detail=f"Report ready in {result.get('seconds', 0)}s",
                    status="complete",
                    report=str(result.get("report") or ""),
                )
            else:
                _write_progress(
                    running=False,
                    percent=0.0,
                    phase="Failed",
                    detail="Dry run failed",
                    status="failed",
                    report=str(result.get("report") or ""),
                    error=str(result.get("error") or "unknown error"),
                )
        except Exception as exc:
            logger.error("Album-first dry run failed", error=str(exc))
            _write_progress(
                running=False,
                percent=0.0,
                phase="Failed",
                detail="Dry run failed",
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            _release()

    threading.Thread(
        target=_run, name="album-first-dry-run", daemon=True
    ).start()
    return {
        "ok": True,
        "started": True,
        "message": "Album-first dry run started — it writes nothing.",
    }


def reset_for_tests() -> None:
    global _RUNNING
    with _LOCK:
        _RUNNING = False

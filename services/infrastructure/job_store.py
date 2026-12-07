"""Cross-process job records for background exports.

WHY THIS EXISTS
---------------
The web app runs under hypercorn with several worker processes
(``SPTNR_GUNICORN_WORKERS``, 4 by default), and each worker is a separate OS
process with its own module globals.  An export job lived only in the process
that created it, so:

    POST /start    -> worker A creates the job, remembers it in ``_JOBS``
    GET  /status   -> usually worker B: no record, polling stops silently
    GET  /download -> usually worker C: no record, ``Report not ready`` 404

The file itself was written fine and the job had genuinely finished — only the
in-memory registry was unreachable.  Every retry made it worse: a new job id
was created, in some worker, and orphaned the same way.

So each job also writes a small JSON sidecar next to its output file.  Readers
look in the local process first, then fall back to the sidecar, which every
worker can see because they share the container filesystem.  Writes are atomic
(temp file + ``os.replace``) so a reader never sees a half-written record.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Iterable

import structlog

logger = structlog.get_logger(__name__)

#: Sidecar filename inside each job's own export directory.
RECORD_NAME = "job.json"

#: Last sidecar write per job id, for ``min_interval`` throttling.
_last_write: dict[str, float] = {}
_last_write_lock = threading.Lock()

#: One lock per job id, so parallel writers in this process take turns.
#: ⚠️ Windows rejects a concurrent ``os.replace`` onto the same target with a
#: sharing violation (WinError 5/32), so two threads updating one job — a
#: progress tick and a state change — would otherwise fail against each other.
_write_locks: dict[str, threading.Lock] = {}
_write_locks_guard = threading.Lock()

#: ``os.replace`` attempts. Covers cross-PROCESS collisions, which the
#: per-process lock cannot prevent (a rare overlap between workers).
_REPLACE_ATTEMPTS = 5


def _write_lock_for(job_id: str) -> threading.Lock:
    with _write_locks_guard:
        lock = _write_locks.get(job_id)
        if lock is None:
            lock = threading.Lock()
            _write_locks[job_id] = lock
        return lock


def exports_root() -> str:
    """Shared root every export job directory lives under."""
    return os.path.join(tempfile.gettempdir(), "popularr_exports")


def job_dir(job_id: str, prefix: str = "") -> str:
    return os.path.join(exports_root(), f"{prefix}{job_id}")


def record_path(directory: str) -> str:
    return os.path.join(directory, RECORD_NAME)


def _jsonable(value: Any) -> Any:
    """Best-effort plain-JSON copy (tuples, sets, Paths, nested dicts)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    return str(value)


def persist_job(
    job: dict[str, Any],
    directory: str,
    *,
    volatile: Iterable[str] = (),
    min_interval: float = 0.0,
) -> bool:
    """Write ``job`` to its sidecar. Returns True when a write happened.

    ``volatile`` names fields that are process-local and must not be recorded
    (e.g. the playlist worker's ``entries`` list).  ``min_interval`` throttles
    progress writes so a per-file loop does not cause one write per audio file;
    terminal states pass ``0.0`` so they always land.
    """
    job_id = str(job.get("id") or "")
    if not job_id:
        return False

    if min_interval > 0:
        now = time.monotonic()
        with _last_write_lock:
            if now - _last_write.get(job_id, 0.0) < min_interval:
                return False
            _last_write[job_id] = now

    payload = {
        key: _jsonable(value)
        for key, value in job.items()
        if key not in volatile and not str(key).startswith("_")
    }
    path = record_path(directory)
    # ⚠️ Unique per WRITE, not per process. Parallel writers — several threads
    # in one worker, or several workers — must never share a temp name, or they
    # race on the same file and every ``os.replace`` but the last fails.
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"

    with _write_lock_for(job_id):
        try:
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            for attempt in range(1, _REPLACE_ATTEMPTS + 1):
                try:
                    os.replace(tmp, path)
                    return True
                except OSError:
                    # A worker in ANOTHER process is mid-replace. Back off and
                    # retry rather than dropping the record.
                    if attempt == _REPLACE_ATTEMPTS:
                        raise
                    time.sleep(0.05 * attempt)
        except Exception as exc:
            logger.debug("Could not persist job record", job_id=job_id, error=str(exc))
            return False
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def load_job(
    job_id: str,
    *,
    prefix: str = "",
    view: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Read a job record written by ANY worker, or None when there is none."""
    path = record_path(job_dir(job_id, prefix))
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return view(data) if view else data


def load_all(
    *,
    prefix: str = "",
    view: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Every job record on disk (any worker), newest ``created`` last."""
    root = exports_root()
    try:
        names = os.listdir(root)
    except OSError:
        return []

    jobs: list[dict[str, Any]] = []
    for name in names:
        if prefix and not name.startswith(prefix):
            continue
        if not prefix and name.startswith("report-"):
            continue
        path = os.path.join(root, name, RECORD_NAME)
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("id"):
            jobs.append(view(data) if view else data)
    jobs.sort(key=lambda j: j.get("created") or 0)
    return jobs


def remove_job(job_id: str, *, prefix: str = "") -> None:
    """Delete a job's sidecar and its whole export directory."""
    directory = job_dir(job_id, prefix)
    with _last_write_lock:
        _last_write.pop(str(job_id), None)
    try:
        shutil.rmtree(directory, ignore_errors=True)
    except Exception as exc:
        logger.debug("Could not remove job directory", job_id=job_id, error=str(exc))

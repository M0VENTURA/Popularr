"""The "Rebuild all Essential Collections" background job.

WHY THIS EXISTS
---------------
A full scan builds Essential Collections only inside
``_close_artist_essential_section``, i.e. per artist the scan actually reached.
Artists inside the freshness/skip window are never reached, so their collection
is never rebuilt — and because a different subset is fresh each run, the
membership churns between reports while the total stays flat (report 26: 227 of
604 eligible artists covered; 15 lost and 17 new between reports 22 and 26).

``_refresh_all_essential_collections`` is the only function that reconciles the
FULL eligible set, and it was reachable from just two places, neither of them a
scan. This job exposes it deliberately, reports what it did, and — crucially —
can be run WITHOUT deleting anything.

⚠️ A JOB MUST BE VISIBLE TO EVERY WORKER. Hypercorn runs 4 processes with
independent module globals, so the registry is backed by ``job_store`` sidecars
exactly like the popularity export. Without that, the status poll almost always
lands on a worker that has never heard of the job.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

import structlog

from services.infrastructure import job_store

logger = structlog.get_logger(__name__)

_JOBS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()
_MAX_JOBS = 5
_JOB_PREFIX = "essentials-"


def _job_dir(job_id: str) -> str:
    return job_store.job_dir(job_id, _JOB_PREFIX)


def _persist(job: dict[str, Any]) -> None:
    job_store.persist_job(job, _job_dir(str(job.get("id") or "")))


def _prune_locked() -> None:
    if len(_JOBS) <= _MAX_JOBS:
        return
    ordered = sorted(_JOBS.values(), key=lambda j: j.get("created") or 0)
    for old in ordered[: len(_JOBS) - _MAX_JOBS]:
        _JOBS.pop(old.get("id"), None)
        job_store.remove_job(str(old.get("id") or ""), prefix=_JOB_PREFIX)


def _view(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "dry_run": bool(job.get("dry_run")),
        "phase": job.get("phase"),
        "total": job.get("total") or 0,
        "processed": job.get("processed") or 0,
        "built": job.get("built") or 0,
        "skipped": job.get("skipped") or 0,
        "failed": job.get("failed") or 0,
        "stale": job.get("stale") or [],
        "stale_removed": job.get("stale_removed") or 0,
        "error": job.get("error"),
        "created": job.get("created"),
        "finished": job.get("finished"),
        # Why each artist was skipped, so the result is auditable rather than
        # three counters.
        "skipped_reasons": job.get("skipped_reasons") or {},
        "failures": job.get("failures") or [],
    }


def _worker(
    job: dict[str, Any],
    *,
    only_missing: bool,
    dry_run: bool,
    remove_stale: bool = False,
) -> None:
    try:
        from services.popularity import essential_coverage_service as cov

        job["status"] = "running"
        job["phase"] = "Listing eligible artists…"
        _persist(job)

        coverage = cov.build_coverage_report()
        records = coverage.get("artists") or []
        if only_missing:
            # Rebuild only what is absent. A full pass is the reconciliation;
            # this is the cheap repair, and the default, because rewriting a
            # correct playlist costs a Navidrome round trip each.
            records = [r for r in records if not r.get("has_collection")]
        job["total"] = len(records)
        job["phase"] = "Rebuilding…"
        _persist(job)

        from services.popularity.stages.finalise_stage import (
            _delete_playlist_from_navidrome,
            _sync_essential_playlist,
        )

        for index, record in enumerate(records, 1):
            artist = str(record.get("artist") or "")
            if not artist:
                continue
            reason = str(record.get("reason") or "")
            # Report-only rows never reach the builder: they have no eligible
            # tracks and would be deleted or refused anyway.
            if reason == cov.REASON_BELOW_MIN_TRACKS:
                job["skipped"] = int(job.get("skipped") or 0) + 1
                _bump(job, "below_min_tracks")
                job["processed"] = index
                continue
            if reason == cov.REASON_EXCLUDED_ARTIST:
                job["skipped"] = int(job.get("skipped") or 0) + 1
                _bump(job, "excluded_artist")
                job["processed"] = index
                continue

            try:
                wrote = _sync_essential_playlist(artist, dry_run=dry_run)
            except Exception as exc:
                job["failed"] = int(job.get("failed") or 0) + 1
                failures = list(job.get("failures") or [])
                if len(failures) < 50:  # bounded: a systemic failure must not
                    failures.append({"artist": artist, "error": str(exc)})
                    job["failures"] = failures
                logger.warning(
                    "Essential rebuild failed", artist=artist, error=str(exc)
                )
                job["processed"] = index
                continue

            if wrote:
                job["built"] = int(job.get("built") or 0) + 1
                _bump(job, "built")
            else:
                job["skipped"] = int(job.get("skipped") or 0) + 1
                _bump(job, "filters_dropped_below_minimum")
            job["processed"] = index
            # Throttled: one write per artist would be a JSON write per artist
            # across every worker's shared filesystem.
            job_store.persist_job(
                job, _job_dir(str(job["id"])), min_interval=1.0
            )

        # ⭐ STALE REMOVAL IS OPT-IN AND DELETES. Report 26 named "Visions of
        # Atlantis (0 eligible)" and "Slash (4)" — collections that exist for an
        # artist who no longer has enough eligible tracks. They are REPORTED
        # always and only REMOVED when the caller asked, because deletion is the
        # one irreversible action in this job.
        try:
            stale = cov.stale_collections()
        except Exception as exc:
            logger.warning("Stale collection scan failed", error=str(exc))
            stale = []
        job["stale"] = stale
        job["stale_removed"] = 0
        if remove_stale:
            job["phase"] = "Removing stale collections…"
            _persist(job)
            for record in stale:
                playlist = str(record.get("playlist") or "")
                if not playlist:
                    continue
                if dry_run:
                    job["stale_removed"] = int(job.get("stale_removed") or 0) + 1
                    continue
                try:
                    if _delete_playlist_from_navidrome(playlist):
                        job["stale_removed"] = int(job.get("stale_removed") or 0) + 1
                        logger.info(
                            "Removed stale Essential Collection",
                            playlist=playlist,
                            eligible_tracks=record.get("eligible_tracks"),
                        )
                except Exception as exc:
                    logger.warning(
                        "Stale collection removal failed",
                        playlist=playlist,
                        error=str(exc),
                    )

        job["status"] = "done"
        job["phase"] = "Finished"
    except Exception as exc:
        logger.error("Essential rebuild job failed", error=str(exc))
        job.update({"status": "error", "error": str(exc)})
    finally:
        job["finished"] = time.time()
        # Terminal state always lands, even on the error path.
        _persist(job)


def _bump(job: dict[str, Any], key: str) -> None:
    reasons = dict(job.get("skipped_reasons") or {})
    reasons[key] = int(reasons.get(key) or 0) + 1
    job["skipped_reasons"] = reasons


def create_rebuild_job(
    *, only_missing: bool = True, dry_run: bool = False, remove_stale: bool = False
) -> dict[str, Any]:
    """Start a rebuild of every Essential Collection; returns the job view.

    ``remove_stale`` is DESTRUCTIVE and therefore off by default: it deletes
    collections whose artist no longer has enough eligible tracks. They are
    always reported (``job["stale"]``) whether or not it is set.
    """
    job: dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "status": "pending",
        "dry_run": bool(dry_run),
        "remove_stale": bool(remove_stale),
        "phase": "Queued",
        "total": 0,
        "processed": 0,
        "built": 0,
        "skipped": 0,
        "failed": 0,
        "stale": [],
        "stale_removed": 0,
        "error": None,
        "skipped_reasons": {},
        "failures": [],
        "created": time.time(),
        "finished": None,
    }
    with _LOCK:
        _prune_locked()
        _JOBS[job["id"]] = job
    # Record BEFORE the thread starts: a poll that beats the worker must still
    # resolve on another worker rather than 404.
    _persist(job)

    thread = threading.Thread(
        target=_worker,
        args=(job,),
        kwargs={
            "only_missing": only_missing,
            "dry_run": dry_run,
            "remove_stale": remove_stale,
        },
        name="essentials-rebuild",
        daemon=True,
    )
    thread.start()
    return _view(job)


def get_job(job_id: str) -> dict[str, Any] | None:
    """The job, from this worker's registry or any worker's record."""
    with _LOCK:
        job = _JOBS.get(str(job_id))
        if job:
            return _view(job)
    return job_store.load_job(str(job_id), prefix=_JOB_PREFIX, view=_view)


def latest_job() -> dict[str, Any] | None:
    with _LOCK:
        local = max(
            (_view(j) for j in _JOBS.values()),
            key=lambda j: j.get("created") or 0,
            default=None,
        )
    remote = job_store.load_all(prefix=_JOB_PREFIX, view=_view) or []
    candidates = ([local] if local else []) + remote
    if not candidates:
        return None
    return max(candidates, key=lambda j: j.get("created") or 0)

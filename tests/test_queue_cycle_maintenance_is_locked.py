"""Queue maintenance and batch processing use separate, narrow locks.

REPORTED
--------
> Fix Duplicate Logger Output — double `[QUEUE] Checking X completed
> download(s)` lines ...

The standalone ``queue_worker`` process and the APScheduler
``download_queue_processor`` thread both dispatch queue items independently, so
maintenance must be serialised cross-process. It runs under its OWN lock
(``queue_maintenance_lock``), separate from the batch cycle lock: a slow
maintenance hook must not block the batch, and the cycle lock spans only
selection + claiming, never item processing.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _wire(monkeypatch, *, acquired: bool | str, calls: list[str]):
    """Replace the lock, the maintenance hooks and the batch with recorders."""
    import services.queue.queue_orchestrator as orch

    @contextmanager
    def _lock(**_kwargs):
        calls.append("lock")
        yield acquired

    def _maintenance():
        calls.append("maintenance")
        return {"hooks": 1, "failures": 0}, 200

    def _batch(*args, **kwargs):
        calls.append(f"batch:{kwargs.get('use_cycle_lock')!r}")
        return (
            {"total": 0, "processed": 0, "succeeded": 0, "skipped": 0, "failed": 0},
            200,
        )

    monkeypatch.setattr("services.queue.queue_lock.queue_cycle_lock", _lock)
    monkeypatch.setattr(orch, "run_maintenance", _maintenance)
    monkeypatch.setattr(orch, "process_next_batch", _batch)
    return orch


class TestMaintenanceRunsUnderItsOwnLock:
    def test_the_maintenance_lock_is_taken_before_maintenance_runs(self, monkeypatch):
        calls: list[str] = []
        orch = _wire(monkeypatch, acquired=True, calls=calls)

        payload, status = orch.process_cycle()

        assert status == 200
        assert calls[0] == "lock", (
            "maintenance must be serialised under the maintenance lock. "
            f"Order: {calls}"
        )
        assert calls.index("maintenance") > calls.index("lock")
        assert payload["maintenance"] == {"hooks": 1, "failures": 0}, (
            "the maintenance payload must still reach the response"
        )

    def test_the_batch_uses_its_own_cycle_lock(self, monkeypatch):
        """The cycle lock must NOT be held around the whole batch, so the batch
        takes it itself for claiming only (``use_cycle_lock=True``)."""
        calls: list[str] = []
        orch = _wire(monkeypatch, acquired=True, calls=calls)

        orch.process_cycle()

        assert "batch:True" in calls, (
            f"process_next_batch must take the cycle lock itself: {calls}"
        )

    def test_a_contended_maintenance_lock_skips_maintenance_but_runs_batch(
        self, monkeypatch
    ):
        calls: list[str] = []
        orch = _wire(monkeypatch, acquired=False, calls=calls)

        payload, status = orch.process_cycle()

        assert status == 200
        assert "maintenance" not in calls, (
            f"maintenance ran while another driver held its lock: {calls}"
        )
        assert calls == ["lock", "batch:True"]
        assert payload.get("maintenance") is None

    def test_the_hooks_can_be_skipped_without_taking_the_lock(self, monkeypatch):
        """CONTROL — ``run_maintenance_hooks=False`` still runs the batch."""
        calls: list[str] = []
        orch = _wire(monkeypatch, acquired=True, calls=calls)

        payload, _status = orch.process_cycle(run_maintenance_hooks=False)

        assert "lock" not in calls
        assert "maintenance" not in calls
        assert "batch:True" in calls
        assert payload["maintenance"] is None


class TestTheSuggestedFixWouldNotHaveWorked:
    """The advice's `logger.propagate = False` was already in place."""

    def test_the_unified_logger_already_propagates_nothing(self):
        source = (Path(__file__).resolve().parents[1]
                  / "helpers" / "logging_config.py").read_text(encoding="utf-8")
        # Anchor on the dictConfig ENTRY, not the first mention of the name —
        # `log_unified()` mentions it earlier and would give a window that
        # contains no dictConfig at all.
        assert '"popularr.unified": {' in source, "the dictConfig entry is missing"
        idx = source.index('"popularr.unified": {')
        window = source[idx: idx + 260]
        assert '"propagate": False' in window, (
            "popularr.unified is configured with propagate: False — the "
            "suggested fix would have been a no-op"
        )
        # and re-asserted at emit time, so a third-party reconfiguration
        # cannot switch it back on.
        assert "_lg.propagate = False" in source

"""The process-wide concurrent-scan cap.

Every popularity scan funnels through ``run_popularity_scan``; too many at once
is what drove PostgreSQL out of memory on the reported library. The cap must
admit ``max_concurrent_scans`` scans and refuse the next one rather than piling
on.
"""

from __future__ import annotations

import threading

import pytest

from services.scanning import scan_concurrency as sc


@pytest.fixture(autouse=True)
def _fresh_semaphore(monkeypatch):
    monkeypatch.delenv("POPULARR_MAX_CONCURRENT_SCANS", raising=False)
    monkeypatch.delenv("POPULARR_SCAN_SLOT_WAIT_SECONDS", raising=False)
    sc.reset_for_tests()
    yield
    sc.reset_for_tests()


def test_default_cap_is_two():
    assert sc.DEFAULT_MAX_CONCURRENT_SCANS == 2


def test_the_cap_reads_the_environment_override(monkeypatch):
    monkeypatch.setenv("POPULARR_MAX_CONCURRENT_SCANS", "3")
    # Env override wins over the (absent) config.
    assert sc.max_concurrent_scans() == 3


def test_a_scan_beyond_the_cap_is_refused(monkeypatch):
    monkeypatch.setenv("POPULARR_MAX_CONCURRENT_SCANS", "1")
    monkeypatch.setenv("POPULARR_SCAN_SLOT_WAIT_SECONDS", "0.2")

    started = threading.Event()
    release = threading.Event()

    def _hold():
        with sc.scan_slot("first"):
            started.set()
            release.wait(5)

    worker = threading.Thread(target=_hold, daemon=True)
    worker.start()
    assert started.wait(5)

    with pytest.raises(sc.ScanConcurrencyError):
        with sc.scan_slot("second"):
            pass

    release.set()
    worker.join(5)

    # Once the first scan released its slot, a new scan may start.
    with sc.scan_slot("third"):
        pass

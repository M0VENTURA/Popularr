"""A busy Navidrome must not be mistaken for an unreachable one."""

from __future__ import annotations

from api_clients.navidrome import NavidromeClient


class _FakeClient(NavidromeClient):
    def __init__(self, statuses):
        self._statuses = list(statuses)

    def get_scan_status(self, *, timeout: int = 30):
        if self._statuses:
            return self._statuses.pop(0)
        # Stay idle with no new lastScan; the wait loop should not hang in tests.
        return {"success": True, "scanning": False, "lastScan": 100}

    def start_scan(self, full_scan: bool = False) -> bool:
        return True


def _run(statuses, **kwargs) -> bool:
    client = _FakeClient(statuses)
    return client.trigger_and_wait_for_scan(poll_interval_seconds=0, **kwargs)


def test_repeated_timeouts_while_draining_do_not_defer():
    """Three timeouts used to be read as 'server down'. They are 'busy'."""
    assert _run([
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": True, "scanning": False, "lastScan": 100},
        {"success": True, "scanning": True, "lastScan": 100},
        {"success": True, "scanning": False, "lastScan": 101},
    ])


def test_timeouts_during_the_scan_do_not_defer():
    assert _run([
        {"success": True, "scanning": False, "lastScan": 100},
        {"success": True, "scanning": True, "lastScan": 100},
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": False, "timeout": True, "error": "ReadTimeout"},
        {"success": True, "scanning": False, "lastScan": 101},
    ])


def test_real_unreachable_failures_still_fail_fast():
    assert not _run([
        {"success": False, "error": "Connection refused"},
        {"success": False, "error": "Connection refused"},
        {"success": False, "error": "Connection refused"},
    ])

"""A long metadata job must request ONE Navidrome scan at its end."""

from __future__ import annotations

import services.scanning.navidrome_rescan_service as rescan

# Captured before the autouse ``_no_real_navidrome_rescan`` fixture stubs the
# module attribute, so the guard itself can be exercised.
_REAL_REQUEST = rescan.request_rescan


def _count_requests(monkeypatch):
    calls: list[str] = []

    def _request(reason: str = "metadata save") -> bool:
        calls.append(reason)
        return True

    monkeypatch.setattr(rescan, "request_rescan", _request)
    return calls


def test_marks_and_flushes_inside_a_batch_do_not_scan(monkeypatch):
    calls = _count_requests(monkeypatch)
    rescan.reset_rescan_state()

    with rescan.defer_rescan("star rating resync"):
        rescan.mark_rescan_required("file tags written")
        assert rescan.flush_rescan_if_required("per-album boundary") is True
        assert calls == [], "nothing may scan while albums are still being written"

    assert calls == ["star rating resync"], "exactly one scan after the last album"


def test_direct_rescan_request_inside_a_batch_is_deferred(monkeypatch):
    import services.scanning.navidrome_scan_service as scan

    # If the guard fails, the real request path reaches this and the {} config
    # makes it return False instead of spawning a scan.
    monkeypatch.setattr(scan, "get_navidrome_config", lambda: {})
    rescan.reset_rescan_state()

    with rescan.defer_rescan("star rating resync"):
        assert _REAL_REQUEST("per-artist boundary") is True
        assert rescan.is_rescan_required() is True
        assert rescan.get_rescan_state()["running"] is False


def test_nested_batches_collapse_into_the_outermost_flush(monkeypatch):
    calls = _count_requests(monkeypatch)
    rescan.reset_rescan_state()

    with rescan.defer_rescan("outer"):
        with rescan.defer_rescan("inner"):
            rescan.mark_rescan_required("file tags written")
        assert calls == [], "the inner exit must not scan"

    assert calls == ["outer"]


def test_requests_outside_a_batch_still_scan_immediately(monkeypatch):
    calls = _count_requests(monkeypatch)
    rescan.reset_rescan_state()

    rescan.mark_rescan_required("file tags written")
    assert rescan.flush_rescan_if_required("save") is True

    assert calls == ["save"]

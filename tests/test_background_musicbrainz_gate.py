"""The background MusicBrainz gate: scans get the shared 1 req/s budget.

The startup metadata heal and automatic queue matching run in another process
but use the same deployment-wide MusicBrainz budget as a scan. These pin the
gate's read-only behaviour: detect a live scan from ``scan_states``, ignore a
stale crash row, and wait (bounded) for the scan to finish.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from services.scanning import scan_activity as gate


def _stamp(hours_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _patch_rows(monkeypatch, rows: dict[str, dict]) -> None:
    monkeypatch.setattr(
        "services.scanning.scan_state.get_scan_progress_path", lambda scan: scan
    )
    monkeypatch.setattr(
        "services.scanning.scan_state.read_progress_file",
        lambda path: rows.get(path, {}),
    )


def test_a_running_scan_is_detected(monkeypatch):
    _patch_rows(monkeypatch, {
        "popularity_scan": {"is_running": True, "last_updated": _stamp()},
        "full_scan": {"is_running": False, "last_updated": _stamp()},
    })

    active = gate.active_scan_types(scan_types=("popularity_scan", "full_scan"))

    assert active == {"popularity_scan"}
    assert gate.scan_is_running(scan_types=("popularity_scan", "full_scan")) is True


def test_a_stale_running_row_is_not_live(monkeypatch):
    """A row left ``is_running`` by a crashed worker must not block the heal."""
    _patch_rows(monkeypatch, {
        "full_scan": {"is_running": True, "last_updated": _stamp(hours_ago=7)},
    })

    assert gate.scan_is_running(scan_types=("full_scan",)) is False


def test_wait_returns_when_the_scan_finishes(monkeypatch):
    values = iter([True, True, False])
    monkeypatch.setattr(gate, "scan_is_running", lambda **_kw: next(values))
    monkeypatch.setattr(gate.time, "sleep", lambda _seconds: None)

    assert gate.wait_for_scans_to_finish(timeout_seconds=10, poll_seconds=0) is True


def test_wait_times_out(monkeypatch):
    monkeypatch.setattr(gate, "scan_is_running", lambda **_kw: True)
    clock = iter([0.0, 1.0, 2.0])
    monkeypatch.setattr(gate.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(gate.time, "sleep", lambda _seconds: None)

    assert gate.wait_for_scans_to_finish(timeout_seconds=1.0, poll_seconds=0) is False

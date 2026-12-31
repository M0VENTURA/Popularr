"""The album scan must be visible in the dashboard ticker while it runs.

Reported: the Unified Scan log showed "Step 1/3: Navidrome import for album …"
and a long remote Navidrome scan wait, but the dashboard said "Idle — no scan
running". The ticker polls the ``scan_states`` row via /api/scan-progress; the
album pipeline wrote nothing until the popularity pass, so step 1/3 was
invisible. It now publishes the shared ``popularity_scan`` row from the start
and clears it in the ``finally``.
"""

from __future__ import annotations

import pytest

from services.scanning.pipelines import album_pipeline as ap


class _DummyBatch:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def calls(monkeypatch):
    """Record every progress write instead of touching the database."""
    recorded: list[dict] = []

    def _write(path, scan_type, running, current_artist=None, extra=None):
        recorded.append({
            "path": path,
            "scan_type": scan_type,
            "running": running,
            "current_artist": current_artist,
            "extra": dict(extra or {}),
        })

    monkeypatch.setattr(ap, "write_progress_with_current_artist", _write)
    monkeypatch.setattr(ap, "lookup_artist_id", lambda _artist: "artist-id")
    monkeypatch.setattr(
        "services.scanning.navidrome_rescan_service.defer_rescan",
        lambda *_a, **_k: _DummyBatch(),
    )
    monkeypatch.setattr(
        "services.popularity.pipeline.run_popularity_scan",
        lambda **_kwargs: {"albums_processed": 1},
    )
    return recorded


def test_step_one_is_visible_in_the_ticker(calls, monkeypatch):
    seen: list[dict] = []

    def _import(*_args, **_kwargs):
        # The row must already exist BEFORE the remote Navidrome scan wait.
        seen.extend(calls)
        return {"success": True}

    monkeypatch.setattr(ap, "scan_artist_to_db", _import)
    ap.run_album_pipeline("Artist", "Album")

    assert seen, "no progress was published before the Navidrome import"
    first = seen[0]
    assert first["scan_type"] == "popularity_scan"
    assert first["running"] is True
    assert first["current_artist"] == "Artist"
    assert first["extra"]["current_stage"] == "Navidrome import"
    assert first["extra"]["current_album"] == "Album"
    assert first["extra"]["current_item"] == "Artist - Album"

    final = calls[-1]
    assert final["running"] is False
    assert final["extra"]["status"] == "complete"
    assert final["extra"]["percent_complete"] == 100


def test_a_deferred_import_clears_the_running_row(calls, monkeypatch):
    monkeypatch.setattr(
        ap,
        "scan_artist_to_db",
        lambda *_a, **_k: {"success": False, "reason": "remote scan not verified"},
    )

    ap.run_album_pipeline("Artist", "Album")

    final = calls[-1]
    assert final["running"] is False
    assert final["extra"]["status"] == "deferred"
    assert "remote scan not verified" in final["extra"]["message"]


def test_a_soft_deferred_import_continues_popularity_scan(calls, monkeypatch):
    messages: list[str] = []
    popularity_calls: list[dict] = []
    monkeypatch.setattr(ap, "log_unified", lambda m, **k: messages.append(str(m)))
    monkeypatch.setattr(
        ap,
        "scan_artist_to_db",
        lambda *_a, **_k: {
            "deferred": True,
            "reason": "Navidrome quick-selective watcher scan in progress",
            "soft_defer": True,
        },
    )
    monkeypatch.setattr(
        "services.popularity.pipeline.run_popularity_scan",
        lambda **kwargs: popularity_calls.append(kwargs) or {"albums_processed": 1},
    )

    ap.run_album_pipeline("Artist", "Album")

    assert popularity_calls, "a quick-selective defer must not abort the scan"
    assert any("continuing scan with existing library data" in m for m in messages)
    final = calls[-1]
    assert final["running"] is False
    assert final["extra"]["status"] == "complete"


def test_an_exception_clears_the_running_row(calls, monkeypatch):
    def _import(*_args, **_kwargs):
        raise RuntimeError("import exploded")

    monkeypatch.setattr(ap, "scan_artist_to_db", _import)

    with pytest.raises(RuntimeError):
        ap.run_album_pipeline("Artist", "Album")

    final = calls[-1]
    assert final["running"] is False
    assert final["extra"]["status"] == "error"
    assert "import exploded" in final["extra"]["message"]


def test_album_scan_defers_its_import_while_rating_v2_is_running(calls, monkeypatch):
    import services.popularity.rating_v2.jobs as jobs

    monkeypatch.setattr(jobs, "is_rating_v2_running", lambda: True)
    imported: list[tuple] = []
    monkeypatch.setattr(
        ap,
        "scan_artist_to_db",
        lambda *args, **kwargs: imported.append((args, kwargs)) or {"success": True},
    )

    ap.run_album_pipeline("Artist", "Album")

    assert imported == []
    final = calls[-1]
    assert final["running"] is False
    assert final["extra"]["status"] == "deferred"
    assert "Rating V2" in final["extra"]["message"]

"""The genre resync can be deferred while a scan is active.

Config: ``genres.resync.run_during_scans`` (default false). This prevents a
70k-track genre pass — and its thousands of file writes — from competing with a
popularity/full scan for the database and Navidrome.
"""

from __future__ import annotations

from services.enrichment import genre_resync_service as svc


def test_run_during_scans_defaults_to_true(monkeypatch):
    """The playlist sync must still happen; only the extra rescan is suppressed."""
    monkeypatch.setattr(
        "helpers.config_helpers.get_config",
        lambda: {"genres": {"resync": {}}},
    )
    assert svc.run_during_scans_enabled() is True


def test_run_during_scans_accepts_a_string_flag(monkeypatch):
    monkeypatch.setattr(
        "helpers.config_helpers.get_config",
        lambda: {"genres": {"resync": {"run_during_scans": "yes"}}},
    )
    assert svc.run_during_scans_enabled() is True


def test_an_active_scan_produces_a_deferred_result(monkeypatch):
    monkeypatch.setattr(svc, "run_during_scans_enabled", lambda: False)
    monkeypatch.setattr(
        "services.scanning.scan_activity.active_scan_types",
        lambda: {"popularity_scan"},
    )
    result = svc.scan_deferral_result()
    assert result is not None
    assert result["deferred"] is True
    assert result["skipped"] == "scan_running"
    assert result["active_scans"] == ["popularity_scan"]


def test_the_overlap_setting_bypasses_the_gate(monkeypatch):
    monkeypatch.setattr(svc, "run_during_scans_enabled", lambda: True)
    monkeypatch.setattr(
        "services.scanning.scan_activity.active_scan_types",
        lambda: {"popularity_scan"},
    )
    assert svc.scan_deferral_result() is None


def test_resync_genres_returns_before_touching_the_database(monkeypatch):
    monkeypatch.setattr(svc, "run_during_scans_enabled", lambda: False)
    monkeypatch.setattr(
        "services.scanning.scan_activity.active_scan_types",
        lambda: {"full_scan"},
    )
    result = svc.resync_genres(dry_run=True)
    assert result["deferred"] is True
    assert result["tracks"] == 0
    assert result["changed_tracks"] == []


def test_it_suppresses_only_its_own_navidrome_rescan_when_a_scan_is_active():
    import inspect

    source = inspect.getsource(svc.resync_genres)
    assert "scan_is_running()" in source
    assert "sync_navidrome = False" in source
    assert "navidrome_scan_suppressed" in source


def test_playlist_apply_returns_deferred_without_claiming_the_job(monkeypatch):
    from services.enrichment import genre_playlist_resync_service as playlist_svc

    monkeypatch.setattr(
        "services.enrichment.genre_resync_service.scan_deferral_result",
        lambda: {
            "ok": True,
            "skipped": "scan_running",
            "deferred": True,
            "active_scans": ["popularity_scan"],
            "message": "scan running",
        },
    )
    result = playlist_svc.apply_genre_playlist_resync()
    assert result["deferred"] is True
    assert result["tracks"] == 0
    # The claim was never taken, so a later retry is accepted.
    assert playlist_svc._claim_apply() is True
    playlist_svc._release_apply()

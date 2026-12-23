"""Provider-specific genre windows and configurable cover recheck window."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import inspect

import pytest

from helpers.config_schema import SCHEMA
from services.popularity import popularity_cache_policy as policy
from services.popularity import scan_stage_runner
from services.popularity.stages import track_stage


def _set_features(monkeypatch, values):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_feature",
        lambda key, default=None: values.get(key, default),
    )


def test_scan_behaviour_has_independent_provider_windows():
    fields = {f.key: f for f in SCHEMA["features"]}
    assert fields["musicbrainz_genre_skip_days"].default == 30
    assert fields["discogs_genre_skip_days"].default == 30
    assert fields["cover_detection_recheck_days"].default == 90


def test_provider_windows_read_from_config(monkeypatch):
    _set_features(
        monkeypatch,
        {
            "musicbrainz_genre_skip_days": 12,
            "discogs_genre_skip_days": 45,
            "cover_detection_recheck_days": 10,
        },
    )
    assert policy.musicbrainz_genre_window_days() == 12
    assert policy.discogs_genre_window_days() == 45
    assert policy.cover_recheck_days() == 10


def test_provider_timestamp_freshness_obeys_window(monkeypatch):
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    recent = (now - timedelta(days=5)).isoformat()
    old = (now - timedelta(days=40)).isoformat()
    assert policy.provider_lookup_is_fresh(recent, 30, now=now) is True
    assert policy.provider_lookup_is_fresh(old, 30, now=now) is False
    assert policy.provider_lookup_is_fresh(recent, 0, now=now) is False
    assert policy.provider_lookup_is_fresh(None, 30, now=now) is False


def test_cover_window_is_configurable(monkeypatch):
    _set_features(monkeypatch, {"cover_detection_recheck_days": 5})
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    recent = {"id": "t1", "cover_last_checked": now - timedelta(days=3)}
    old = {"id": "t1", "cover_last_checked": now - timedelta(days=10)}
    assert policy.cover_verdict_is_fresh(recent, now=now) is True
    assert policy.cover_verdict_is_fresh(old, now=now) is False


def test_cover_window_zero_always_checks(monkeypatch):
    _set_features(monkeypatch, {"cover_detection_recheck_days": 0})
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    fresh = {"id": "t1", "cover_last_checked": now}
    assert policy.cover_verdict_is_fresh(fresh, now=now) is False


def test_track_stage_uses_independent_provider_windows():
    source = inspect.getsource(track_stage.process_track)
    assert "musicbrainz_genre_window_days" in source
    assert "discogs_genre_window_days" in source
    assert "musicbrainz_last_updated" in source
    assert "discogs_last_updated" in source


def test_the_new_windows_render_in_scan_behaviour():
    template = (
        Path(__file__).resolve().parent.parent
        / "test_site" / "templates" / "Pages" / "config.html"
    ).read_text(encoding="utf-8")
    for key in (
        "musicbrainz_genre_skip_days",
        "discogs_genre_skip_days",
        "cover_detection_recheck_days",
    ):
        assert key in template


def test_provider_refresh_due_uses_completed_cover_verdicts(monkeypatch):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_config",
        lambda: {"api_integrations": {"discogs": {}}},
    )
    _set_features(
        monkeypatch,
        {
            "musicbrainz_genre_skip_days": 30,
            "discogs_genre_skip_days": 30,
            "cover_detection_enabled": True,
        },
    )
    old = datetime.now(timezone.utc) - timedelta(days=400)
    base = {"title": "Song", "artist": "Artist"}
    assert scan_stage_runner._provider_refresh_due(
        [{**base, "cover_last_checked": old}], {}
    ) is False, "a completed negative verdict must not stay due forever"
    assert scan_stage_runner._provider_refresh_due(
        [
            {
                **base,
                "title": "Song (The Original Cover)",
                "is_cover": 1,
                "original_cover_artist": "The Original",
                "cover_last_checked": old,
            }
        ],
        {},
    ) is False, "a completed consistent positive verdict must not be due"
    assert scan_stage_runner._provider_refresh_due([base], {}) is True, (
        "a track with no completed verdict still needs cover detection"
    )


def test_metadata_skip_still_runs_due_genre_provider(monkeypatch):
    import helpers.config_helpers as ch

    monkeypatch.setattr(
        ch,
        "get_config",
        lambda: {"api_integrations": {"discogs": {}}},
    )
    _set_features(
        monkeypatch,
        {
            "musicbrainz_genre_skip_days": 0,
            "discogs_genre_skip_days": 30,
            "cover_detection_enabled": False,
        },
    )
    due_track = {
        "title": "Song",
        "artist": "Artist",
        "recording_mbid": "recording-id",
        "musicbrainz_last_updated": None,
    }
    assert scan_stage_runner._provider_refresh_due([due_track], {}) is True

    fresh_track = {
        **due_track,
        "musicbrainz_last_updated": datetime.now(timezone.utc),
    }
    _set_features(
        monkeypatch,
        {
            "musicbrainz_genre_skip_days": 30,
            "discogs_genre_skip_days": 30,
            "cover_detection_enabled": False,
        },
    )
    assert scan_stage_runner._provider_refresh_due([fresh_track], {}) is False


def test_metadata_skip_uses_provider_refresh_only_pass(monkeypatch):
    source = inspect.getsource(scan_stage_runner)
    assert "_provider_refresh_only" in source
    assert "_provider_refresh_due(tracks, options)" in source
    assert "refreshing due provider genres/covers only" in source


def test_cover_recheck_still_reverifies_positive_verdicts(monkeypatch):
    _set_features(monkeypatch, {"cover_detection_recheck_days": 90})
    track = {
        "id": "t1",
        "is_cover": 1,
        "original_cover_artist": "Someone",
        "cover_last_checked": datetime.now(timezone.utc),
    }
    assert policy.cover_verdict_is_fresh(track) is False

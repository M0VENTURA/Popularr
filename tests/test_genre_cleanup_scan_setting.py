"""The scan's genre cleanup is its own scan setting.

``features.genre_cleanup_during_scans`` (Scan Behaviour card, default on) gates
the inline per-track re-canonicalisation of stored Final Genres that the album
loop runs before the skip gate — a rewrite, not a lookup, and one the load-time
scan plan can skip for an album inside its window.
"""

from __future__ import annotations

from helpers import config_helpers as ch
from helpers.config_schema import SCHEMA
from services.popularity import scan_stage_runner as runner


def test_the_setting_is_exposed_in_scan_behaviour():
    fields = {f.key: f for f in SCHEMA["features"]}
    field = fields["genre_cleanup_during_scans"]
    assert field.default is True
    assert field.kind == "select"
    assert field.group == "scan_behaviour"


def test_the_setting_defaults_on():
    assert ch._DEFAULT_FEATURE_FLAGS["genre_cleanup_during_scans"] is True


def test_cleanup_is_skipped_when_the_setting_is_off(monkeypatch):
    monkeypatch.setattr(
        "helpers.config_helpers.get_feature",
        lambda key, default=None: (
            False if key == "genre_cleanup_during_scans" else default
        ),
    )
    called: list = []
    monkeypatch.setattr(
        "services.enrichment.genre_finalise.finalise_genres",
        lambda *a, **k: called.append(1),
    )

    result = runner._cleanup_album_genres_in_scan(
        [{"id": "t1", "genres": "rock", "genre_source": ""}],
        artist="A",
        album="B",
    )

    assert result == 0
    assert called == []

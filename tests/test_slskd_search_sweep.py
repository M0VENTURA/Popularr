"""slskd search sweep: terminal flags, ownership and convergence."""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest


class _Http:
    def __init__(self, searches=None):
        self.searches = list(searches or [])
        self.deleted: list[str] = []

    def get_json(self, path, timeout=None, default=None):
        if str(path).strip("/") == "searches":
            return self.searches
        return default

    def delete_search(self, search_id):
        self.deleted.append(search_id)
        self.searches = [s for s in self.searches if s.get("id") != search_id]
        return True

    def stop_search(self, search_id):
        return True


@pytest.fixture()
def svc():
    module = importlib.import_module("services.downloads.slskd_service")
    module.SlskdService.reset_owned_searches()
    return module


@pytest.mark.parametrize(
    "state",
    [
        "Completed, TimedOut",
        "Completed, Cancelled",
        "Completed, ResponseLimitReached",
        "Completed, Errored",
    ],
)
def test_combined_completed_states_are_terminal(svc, state):
    assert svc.SlskdService.is_terminal_search_state(state) is True


def test_terminal_unowned_search_is_deleted_after_orphan_age(svc, monkeypatch):
    monkeypatch.setattr(
        "helpers.config_helpers.get_config", lambda: {"queue": {"search_orphan_age_seconds": 60}}
    )
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    http = _Http([{"id": "s1", "state": "Completed, TimedOut", "startedAt": old}])
    service = svc.SlskdService(http_client=http)

    service.clear_stale_searches()

    assert http.deleted == ["s1"]


def test_sweep_converges_and_does_not_repeat_ids(svc, monkeypatch):
    monkeypatch.setattr(
        "helpers.config_helpers.get_config", lambda: {"queue": {"search_orphan_age_seconds": 60}}
    )
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    http = _Http([{"id": "s1", "state": "Completed, Cancelled", "startedAt": old}])
    service = svc.SlskdService(http_client=http)
    service.clear_stale_searches()
    service.clear_stale_searches()
    assert http.deleted == ["s1"]
    assert http.searches == []

"""Regression: unowned terminal searches are deleted on the FIRST sweep."""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest


class _Http:
    def __init__(self, searches):
        self.searches = list(searches)
        self.deleted: list[str] = []

    def get_json(self, path, timeout=None, default=None):
        if str(path).strip("/") == "searches":
            return list(self.searches)
        return default

    def delete_search(self, search_id):
        self.deleted.append(search_id)
        self.searches = [s for s in self.searches if s.get("id") != search_id]
        return True

    def stop_search(self, search_id):
        return True


@pytest.mark.parametrize(
    "state",
    [
        "Completed, TimedOut",
        "Completed, Cancelled",
        "Completed, ResponseLimitReached",
        "Completed, Errored",
    ],
)
def test_unowned_terminal_is_deleted_first_sweep_and_never_returns(state, monkeypatch):
    module = importlib.import_module("services.downloads.slskd_service")
    module.SlskdService.reset_owned_searches()
    monkeypatch.setattr(
        "helpers.config_helpers.get_config",
        lambda: {"queue": {"search_orphan_age_seconds": 3600}},
    )
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    http = _Http([{"id": "s1", "state": state, "startedAt": old}])
    service = module.SlskdService(http_client=http)

    service.clear_stale_searches()
    assert http.deleted == ["s1"]
    assert http.searches == []

    service.clear_stale_searches()
    assert http.deleted == ["s1"]

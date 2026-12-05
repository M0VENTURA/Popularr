"""slskd ownership survives a process restart via the database."""

from __future__ import annotations

import importlib


def test_owned_id_is_reloaded_from_db(db_session):
    module = importlib.import_module("services.downloads.slskd_service")
    svc = module.SlskdService
    svc.reset_owned_searches()
    svc.mark_search_owned("persisted-1")
    # Simulate a restart: drop only the in-process set.
    with svc._OWNED_SEARCH_LOCK:
        svc._OWNED_SEARCH_IDS.clear()
    assert "persisted-1" in svc._owned_search_ids_snapshot()

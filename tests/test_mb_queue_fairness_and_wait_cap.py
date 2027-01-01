"""MusicBrainz request queue: anti-starvation aging and the wait cap.

REPORTED (full-scan debug log, 7 h)::

    WARNING [api_clients.musicbrainz_http] MusicBrainz overloaded (5xx). Circuit breaker open.
    WARNING [services.popularity.stages.album_stage] [ENRICH] section still running
            section='album_type.musicbrainz.release_group_search' elapsed_s=90.6 artist='Ad Infinitum'
    WARNING [services.popularity.scan_stage_runner] [SCAN] section abandoned (timeout)
            section='enrich_album' elapsed_s=120.001 budget_seconds=120.0 artist='Ad Infinitum'

The scan's background (priority 3) lookups sat pending while WebUI (1) and
download-queue (2) lookups kept being served — ``peek_next_pending`` was strict
``priority ASC`` so a trickle of higher-priority work starved them for minutes.
And a queued lookup waited up to ONE HOUR (``MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS``
default 3600 s) for the single global slot — far longer than the album phase's
own 120 s budget, so the phase was abandoned, retried immediately, and ran
into the same wait again.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from db.engine import db_session, get_engine
from db.repositories import musicbrainz_request_queue as repo
from db.schema import TABLES_TO_ENSURE
from services.enrichment import musicbrainz_request_dispatcher as mq


@pytest.fixture(autouse=True)
def _queue_table():
    with get_engine().begin() as conn:
        conn.execute(text(TABLES_TO_ENSURE["musicbrainz_request_queue"]))
    with db_session() as session:
        session.execute(text("DELETE FROM musicbrainz_request_queue"))
        session.commit()
    mq.reset_for_tests()
    yield
    mq.reset_for_tests()
    with get_engine().begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS musicbrainz_request_queue"))


def _age(request_id: str, seconds: int) -> None:
    stamp = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=seconds)
    with db_session() as session:
        session.execute(
            text(
                "UPDATE musicbrainz_request_queue SET created_at = :stamp "
                "WHERE request_id = :rid"
            ),
            {"stamp": stamp, "rid": request_id},
        )
        session.commit()


class TestAntiStarvation:
    def test_an_aged_background_row_is_served_before_a_fresh_foreground_row(self):
        repo.enqueue("bg", priority=3, endpoint="release-group/", params="{}", timeout=1.0)
        _age("bg", 300)
        repo.enqueue("fg", priority=1, endpoint="release/fg", params="{}", timeout=1.0)

        row = repo.peek_next_pending()
        assert row is not None
        assert row["request_id"] == "bg", (
            "a row that has waited past the aging window must not be starved by "
            "newer higher-priority lookups"
        )

    def test_fresh_rows_keep_strict_priority_order(self):
        repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)
        repo.enqueue("fg", priority=1, endpoint="release/fg", params="{}", timeout=1.0)

        row = repo.peek_next_pending()
        assert row is not None
        assert row["request_id"] == "fg"

    def test_aged_rows_are_served_oldest_first(self):
        repo.enqueue("old", priority=4, endpoint="release/old", params="{}", timeout=1.0)
        _age("old", 600)
        repo.enqueue("less_old", priority=3, endpoint="release/less", params="{}", timeout=1.0)
        _age("less_old", 300)

        row = repo.peek_next_pending()
        assert row is not None
        assert row["request_id"] == "old"

    def test_a_still_unserved_aged_row_stays_ahead_of_fresh_rows(self):
        repo.enqueue("bg", priority=3, endpoint="release/bg", params="{}", timeout=1.0)
        _age("bg", 300)
        for i in range(3):
            repo.enqueue(
                f"fg{i}", priority=1, endpoint=f"release/fg{i}", params="{}", timeout=1.0
            )

        assert repo.peek_next_pending()["request_id"] == "bg"


class TestWaitCap:
    def test_the_cap_defaults_to_three_minutes(self, monkeypatch):
        monkeypatch.delenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", raising=False)
        assert repo.queue_max_wait_seconds() == 180.0
        assert mq._max_wait_seconds(None) == 180.0

    def test_the_cap_honours_the_env_override(self, monkeypatch):
        monkeypatch.setenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "90")
        assert repo.queue_max_wait_seconds() == 90.0
        assert mq._max_wait_seconds(None) == 90.0

    def test_the_effective_wait_never_drops_below_its_floor(self, monkeypatch):
        monkeypatch.setenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "45")
        assert mq._max_wait_seconds(None) == 60.0

    def test_a_callers_own_timeout_can_raise_the_cap(self, monkeypatch):
        monkeypatch.delenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", raising=False)
        assert mq._max_wait_seconds(400) == 460.0

    def test_the_pending_ttl_never_drops_below_the_cap(self, monkeypatch):
        monkeypatch.setenv("MUSICBRAINZ_REQUEST_QUEUE_MAX_WAIT_SECONDS", "9000")
        assert repo._pending_ttl() >= timedelta(seconds=9000)

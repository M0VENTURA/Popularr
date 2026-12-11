"""The download page's per-album "Retry all" must revive waiting rows.

Reported: "On the albums on the download page, can we have an option for retry
all for albums that are backed off, or waiting for release?"

Before this, ``retryGroup`` filtered ``status === 'failed'`` only, and
``pending_release`` / ``backed_off`` are ACTIVE statuses — so an album waiting
on a backoff window or a release date had no button at all. The new
``queue_retry_group`` handles all three in one statement, with the same
"already has a file / local source goes back to unmatched" fallback as
``queue_requeue``.
"""

from __future__ import annotations

import os
import pathlib
import tempfile

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOWNLOAD_QUEUE_JS = REPO_ROOT / "test_site" / "static" / "js" / "pages" / "download-queue.js"


@pytest.fixture()
def queue_env(monkeypatch):
    """Fresh SQLite DB with the columns ``queue_retry_group`` touches."""
    tmp = tempfile.mkdtemp()
    engine = create_engine(f"sqlite:///{os.path.join(tmp, 'retry-group.db')}")
    sess_factory = sessionmaker(bind=engine, expire_on_commit=False)

    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE download_queue (
                id INTEGER PRIMARY KEY,
                status TEXT,
                file_path TEXT,
                source TEXT,
                retry_count INTEGER DEFAULT 0,
                failure_reason TEXT,
                next_retry_at TEXT,
                updated_at TEXT
            )
        """))

    class _Session:
        def __init__(self, session):
            self._session = session

        def execute(self, *args, **kwargs):
            return self._session.execute(*args, **kwargs)

        def commit(self):
            self._session.commit()

        def __enter__(self):
            return self

        def __exit__(self, exc_type, *exc):
            if exc_type is None:
                self._session.commit()
            else:
                self._session.rollback()
            return False

    session = sess_factory()
    monkeypatch.setattr(
        "services.queue.queue_processing_service.db_session",
        lambda *a, **kw: _Session(session),
    )
    return engine


def _seed(engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO download_queue
                (id, status, file_path, source, retry_count, failure_reason, next_retry_at)
            VALUES
                (1, 'failed',          NULL,    NULL,      4, 'boom',    '2026-12-20 00:00:00'),
                (2, 'backed_off',      NULL,    NULL,      3, 'busy',    '2026-12-20 00:00:00'),
                (3, 'pending_release', '/tmp/a', NULL,     1, 'waiting', '2026-12-20 00:00:00'),
                (4, 'completed',       '/tmp/b', NULL,     0, NULL,      NULL),
                (5, 'pending_release', NULL,    'local',   0, 'waiting', '2026-12-20 00:00:00'),
                (6, 'failed',          NULL,    NULL,      2, 'boom',    NULL)
        """))


def test_retry_group_revives_failed_backed_off_and_pending_release(queue_env):
    from services.queue.queue_processing_service import queue_retry_group

    _seed(queue_env)
    result = queue_retry_group([1, 2, 3, 4, 5], None)

    assert result["success"] is True
    assert result["updated_count"] == 4  # 1, 2, 3, 5 — not completed, not 6

    with queue_env.connect() as conn:
        rows = {
            row.id: (row.status, row.retry_count, row.failure_reason, row.next_retry_at)
            for row in conn.execute(text(
                "SELECT id, status, retry_count, failure_reason, next_retry_at "
                "FROM download_queue"
            ))
        }

    assert rows[1] == ("queued", 0, None, None)
    assert rows[2] == ("queued", 0, None, None)
    # A row that already has a file goes back to ``unmatched`` (requeue maths).
    assert rows[3] == ("unmatched", 0, None, None)
    # Completed is untouched.
    assert rows[4][0] == "completed"
    # local/discovered sources go back to ``unmatched`` too.
    assert rows[5][0] == "unmatched"
    # A row outside the requested ids is untouched.
    assert rows[6][0] == "failed"


def test_retry_group_clamps_statuses_and_never_touches_completed(queue_env):
    from services.queue.queue_processing_service import queue_retry_group

    _seed(queue_env)
    # ``completed`` is not a retryable status; it must be clamped out even when
    # the client asks for it explicitly.
    result = queue_retry_group([1, 4, 6], ["failed", "completed"])

    assert result["success"] is True
    assert result["updated_count"] == 2  # 1 and 6

    with queue_env.connect() as conn:
        statuses = {
            row.id: row.status
            for row in conn.execute(text("SELECT id, status FROM download_queue"))
        }
    assert statuses[4] == "completed"


def test_retry_group_requires_ids(queue_env):
    from services.queue.queue_processing_service import queue_retry_group

    assert queue_retry_group([], None)["success"] is False
    assert queue_retry_group(None, None)["success"] is False
    assert queue_retry_group(["nonsense", 0, -3], None)["success"] is False


async def test_route_forwards_ids_and_statuses(client, monkeypatch):
    from routes.queue import processing_routes as routes

    captured = {}

    def fake_retry_group(queue_ids, statuses=None):
        captured["queue_ids"] = queue_ids
        captured["statuses"] = statuses
        return {"success": True, "updated_count": len(queue_ids or [])}

    monkeypatch.setattr(routes, "queue_retry_group", fake_retry_group)

    response = await client.post(
        "/api/queue/retry-group",
        json={"queue_ids": [11, 12, 13], "statuses": ["backed_off"]},
    )
    assert response.status_code == 200
    data = await response.get_json()
    assert data == {"success": True, "updated_count": 3}
    assert captured == {"queue_ids": [11, 12, 13], "statuses": ["backed_off"]}


def test_download_page_offers_a_retry_for_active_groups():
    source = DOWNLOAD_QUEUE_JS.read_text(encoding="utf-8")

    assert "/api/queue/retry-group" in source, (
        "the group retry must use the bulk endpoint, not N per-item requeues"
    )
    assert "'failed', 'backed_off', 'pending_release'" in source, (
        "a backed-off / pending-release album must be retryable from its group"
    )
    assert "data.updated_count" in source, (
        "the toast must read the server's updated_count, not an undefined field"
    )

"""Durable retry queue for background MusicBrainz tasks.

Delayed MusicBrainz work used to be lost across a restart or cancellation.
This queue persists each deferred operation so the scheduler can retry it once
the provider/breaker is healthy again.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "062_musicbrainz_retry_queue"
down_revision: Union[str, None] = "061_cover_retry_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DDL = """
CREATE TABLE IF NOT EXISTS musicbrainz_retry_queue (
    retry_key TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    payload TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 3,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMP,
    last_error TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS musicbrainz_retry_queue")

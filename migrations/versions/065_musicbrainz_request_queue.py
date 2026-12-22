"""Cross-process priority request queue for MusicBrainz HTTP calls."""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "065_musicbrainz_request_queue"
down_revision: Union[str, None] = "064_remaining_musicbrainz_lookup_stamps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DDL = """
CREATE TABLE IF NOT EXISTS musicbrainz_request_queue (
    request_id TEXT PRIMARY KEY,
    priority INTEGER NOT NULL DEFAULT 3,
    endpoint TEXT NOT NULL,
    params TEXT,
    timeout DOUBLE PRECISION,
    status TEXT NOT NULL DEFAULT 'pending',
    result TEXT,
    error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    started_at TIMESTAMP,
    completed_at TIMESTAMP
)
"""


def upgrade() -> None:
    op.execute(_DDL)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_mb_request_queue_pending "
        "ON musicbrainz_request_queue (status, priority, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS musicbrainz_request_queue")

"""Persistent negative single-detection verdict cache by recording/ISRC.

Revision ID: 067_single_verdict_cache
Revises: 066_playlist_rules_and_artist_country
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "067_single_verdict_cache"
down_revision: Union[str, None] = "066_playlist_rules_and_artist_country"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DDL = """
CREATE TABLE IF NOT EXISTS single_verdict_cache (
    cache_key TEXT PRIMARY KEY,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def upgrade() -> None:
    op.execute(_DDL)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS single_verdict_cache")

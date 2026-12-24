"""Add track artist country and user-authored playlist rules.

Revision ID: 066_playlist_rules_and_artist_country
Revises: 065_musicbrainz_request_queue
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "066_playlist_rules_and_artist_country"
down_revision: Union[str, None] = "065_musicbrainz_request_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_RULES_DDL = """
CREATE TABLE IF NOT EXISTS playlist_rules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rules TEXT NOT NULL DEFAULT '{}',
    enabled BOOLEAN DEFAULT TRUE,
    last_generated_at TIMESTAMP,
    last_track_count INTEGER,
    last_error TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""


def _tracks_columns() -> set[str]:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "tracks" not in inspector.get_table_names():
        return set()
    return {column["name"] for column in inspector.get_columns("tracks")}


def upgrade() -> None:
    # Older migrations/tests may start from a partial database without tracks.
    # Add the column through alembic's portable operation when the table exists.
    if "tracks" in sa.inspect(op.get_bind()).get_table_names():
        if "artist_country" not in _tracks_columns():
            op.add_column(
                "tracks",
                sa.Column("artist_country", sa.Text(), nullable=True),
            )
    op.execute(_RULES_DDL)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_playlist_rules_enabled "
        "ON playlist_rules (enabled)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS playlist_rules")
    if (
        "tracks" in sa.inspect(op.get_bind()).get_table_names()
        and "artist_country" in _tracks_columns()
    ):
        try:
            op.drop_column("tracks", "artist_country")
        except Exception:
            pass

"""Add cover_retry_queue for durable MusicBrainz cover-lookup retries.

Revision ID: 061_cover_retry_queue
Revises: 060_backfill_genre_lookup_stamps
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "061_cover_retry_queue"
down_revision: Union[str, None] = "060_backfill_genre_lookup_stamps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("cover_retry_queue"):
        return
    op.create_table(
        "cover_retry_queue",
        sa.Column("retry_key", sa.Text(), primary_key=True),
        sa.Column("track_id", sa.Text()),
        sa.Column("scope_type", sa.Text(), nullable=False, server_default="track"),
        sa.Column("scope_key", sa.Text()),
        sa.Column("artist", sa.Text()),
        sa.Column("album", sa.Text()),
        sa.Column("work_mbid", sa.Text()),
        sa.Column("recording_mbid", sa.Text()),
        sa.Column("title", sa.Text()),
        sa.Column("lookup_metadata", sa.Text()),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime()),
        sa.Column("last_error", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP")),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("cover_retry_queue"):
        op.drop_table("cover_retry_queue")

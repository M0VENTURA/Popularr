"""Resumable Navidrome rating push queue.

Revision ID: 050_rating_push_queue
Revises: 049_phase5_rollback
Create Date: 2026-12-05
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "050_rating_push_queue"
down_revision: Union[str, None] = "049_phase5_rollback"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("rating_push_queue"):
        return
    op.create_table(
        "rating_push_queue",
        sa.Column("track_id", sa.Text(), primary_key=True),
        sa.Column("stars", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0"),
        sa.Column("last_error", sa.Text()),
        sa.Column("next_attempt_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("rating_push_queue"):
        op.drop_table("rating_push_queue")

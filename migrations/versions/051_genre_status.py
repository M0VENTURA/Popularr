"""Add tracks.genre_status for evidence-state tracking.

Revision ID: 051_genre_status
Revises: 050_rating_push_queue
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "051_genre_status"
down_revision: Union[str, None] = "050_rating_push_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("tracks"):
        return
    if "genre_status" not in {c["name"] for c in inspector.get_columns("tracks")}:
        op.add_column("tracks", sa.Column("genre_status", sa.Text(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("tracks") and "genre_status" in {
        c["name"] for c in inspector.get_columns("tracks")
    }:
        op.drop_column("tracks", "genre_status")

"""Resume state for long Rating V2 writes.

A database restart mid-run used to make the next run rewrite diagnostics from
batch 0. This table stores the run's own ``computed_at`` and the last committed
track id so the writer can continue after a crash.

Revision ID: 046_rating_v2_progress
Revises: 045_tracks_rating_provenance
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "046_rating_v2_progress"
down_revision: Union[str, None] = "045_tracks_rating_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "rating_v2_progress"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("state_key", sa.Text(), primary_key=True),
        sa.Column("computed_at", sa.DateTime(), nullable=True),
        sa.Column("cursor_id", sa.Text(), nullable=True),
        sa.Column("total", sa.Integer(), nullable=True),
        sa.Column("status", sa.Text(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=True
        ),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)

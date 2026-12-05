"""Stale-track reconciliation queue.

Revision ID: 053_stale_reconciliation
Revises: 052_owned_searches
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "053_stale_reconciliation"
down_revision: Union[str, None] = "052_owned_searches"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("stale_track_reconciliation"):
        return
    op.create_table(
        "stale_track_reconciliation",
        sa.Column("track_id", sa.Text(), primary_key=True),
        sa.Column("artist", sa.Text()),
        sa.Column("album", sa.Text()),
        sa.Column("replacement_track_id", sa.Text()),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("first_seen", sa.DateTime()),
        sa.Column("last_seen", sa.DateTime()),
        sa.Column("grace_until", sa.DateTime()),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("stale_track_reconciliation"):
        op.drop_table("stale_track_reconciliation")

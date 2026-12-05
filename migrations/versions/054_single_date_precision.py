"""Add tracks.single_date_precision (DAY/MONTH/YEAR).

Revision ID: 054_single_date_precision
Revises: 053_stale_reconciliation
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "054_single_date_precision"
down_revision: Union[str, None] = "053_stale_reconciliation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("tracks"):
        return
    if "single_date_precision" not in {
        c["name"] for c in inspector.get_columns("tracks")
    }:
        op.add_column(
            "tracks", sa.Column("single_date_precision", sa.Text(), nullable=True)
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("tracks") and "single_date_precision" in {
        c["name"] for c in inspector.get_columns("tracks")
    }:
        op.drop_column("tracks", "single_date_precision")

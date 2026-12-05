"""Persist slskd search ownership across restarts.

Revision ID: 052_owned_searches
Revises: 051_genre_status
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "052_owned_searches"
down_revision: Union[str, None] = "051_genre_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("slskd_owned_searches"):
        return
    op.create_table(
        "slskd_owned_searches",
        sa.Column("search_id", sa.Text(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("slskd_owned_searches"):
        op.drop_table("slskd_owned_searches")

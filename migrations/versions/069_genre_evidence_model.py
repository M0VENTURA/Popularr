"""Add per-genre source groups and separate Discogs styles.

Revision ID: 069_genre_evidence_model
Revises: 068_scan_sessions_and_leases
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "069_genre_evidence_model"
down_revision: Union[str, None] = "068_scan_sessions_and_leases"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"


def _existing() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def _json_type():
    if op.get_bind().dialect.name == "postgresql":
        return postgresql.JSONB()
    return sa.Text()


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    existing = _existing()
    for name in ("genre_source_groups", "discogs_styles"):
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, _json_type(), nullable=True))


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    existing = _existing()
    for name in ("genre_source_groups", "discogs_styles"):
        if name in existing:
            try:
                op.drop_column(_TABLE, name)
            except Exception:
                pass

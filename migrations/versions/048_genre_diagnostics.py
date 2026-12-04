"""SPEC Phase 3: persist genre pipeline diagnostics.

Revision ID: 048_genre_diagnostics
Revises: 047_identity_and_diagnostics
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "048_genre_diagnostics"
down_revision: Union[str, None] = "047_identity_and_diagnostics"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"
_COLUMNS: dict[str, Any] = {
    "genre_diagnostics": sa.Text(),
    "genre_pipeline_version": sa.Text(),
}


def _existing() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    existing = _existing()
    for name, type_ in _COLUMNS.items():
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    existing = _existing()
    for name in _COLUMNS:
        if name in existing:
            try:
                op.drop_column(_TABLE, name)
            except Exception:
                pass

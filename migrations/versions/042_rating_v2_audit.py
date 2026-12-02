"""Add V2 audit columns: base stars, demotion reason, catalogue identity/size.

Revision ID: 042_rating_v2_audit
Revises: 041_rating_v2
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "042_rating_v2_audit"
down_revision: Union[str, None] = "041_rating_v2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"

_COLUMNS: dict[str, Any] = {
    "v2_base_stars": sa.Integer(),
    "v2_demotion_reason": sa.String(128),
    "v2_catalogue_identity": sa.String(255),
    "v2_catalogue_size": sa.Integer(),
    "v2_single_override": sa.String(32),
}


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    existing = _existing_columns()
    for name, type_ in _COLUMNS.items():
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    existing = _existing_columns()
    for name in _COLUMNS:
        if name not in existing:
            continue
        try:
            op.drop_column(_TABLE, name)
        except Exception:
            pass

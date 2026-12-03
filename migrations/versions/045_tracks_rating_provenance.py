"""Add rating provenance + rollback columns.

Only ``rating_source = 'user'`` is a genuine, permanently-exempt user choice.
Legacy Popularr/V1 ratings (``popularity_frozen`` with no user provenance) are
migratable. ``previous_stars`` keeps the pre-V2 value so a migration is
reversible; ``rating_migration_id`` ties a change to one apply run.

Revision ID: 045_tracks_rating_provenance
Revises: 044_tracks_genre_provenance
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "045_tracks_rating_provenance"
down_revision: Union[str, None] = "044_tracks_genre_provenance"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"

_COLUMNS: dict[str, Any] = {
    "rating_source": sa.String(),
    "rating_engine_version": sa.Integer(),
    "rating_updated_at": sa.DateTime(),
    "rating_migration_id": sa.String(),
    "previous_stars": sa.Integer(),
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
        if name in existing:
            try:
                op.drop_column(_TABLE, name)
            except Exception:
                pass

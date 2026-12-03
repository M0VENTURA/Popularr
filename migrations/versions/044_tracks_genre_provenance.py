"""Add genre provenance and a one-time pre-rebuild backup.

``genre_source`` records whether a track's ``genres`` value is a genuine user
edit (``user_manual``), Popularr-generated output (``popularr_generated``) or
legacy/imported (NULL). A rebuild preserves ``user_manual`` rows and may purge
unsupported generated/legacy values.

``genres_backup`` stores the value as it was BEFORE the first rebuild
(``COALESCE(genres_backup, genres)`` on write), so the rebuild is reversible.

Revision ID: 044_tracks_genre_provenance
Revises: 043_tracks_rating_manual
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "044_tracks_genre_provenance"
down_revision: Union[str, None] = "043_tracks_rating_manual"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"

_COLUMNS: dict[str, Any] = {
    "genre_source": sa.String(),
    "genres_backup": sa.Text(),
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

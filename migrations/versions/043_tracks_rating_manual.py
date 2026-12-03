"""Add ``tracks.rating_manual``: distinguish genuine user ratings from legacy freezes.

Revision ID: 043_tracks_rating_manual
Revises: 042_rating_v2_audit
Create Date: 2026-12-03

Rating Engine V2 used ``popularity_frozen`` to mean "user chose this rating", but
that flag is also set automatically for mature tracks (and by legacy V1
behaviour). ``single_confidence == 'user'`` was the only "user" marker and it is a
single-detection field, not a star-rating source — so genuine Navidrome
``userRating`` values were not exempt while legacy freezes were.

``rating_manual`` records the real thing. It is set when a user rating is
observed (Navidrome ``userRating`` on import, or a manual star edit in the app),
and V2 preserves ONLY these rows. Existing genuine ratings are backfilled on the
next import from Navidrome's ``userRating``; a historical rating that Navidrome
no longer reports cannot be reconstructed, so it remains eligible for the
one-time legacy migration (which is preview-first and opt-in).
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "043_tracks_rating_manual"
down_revision: Union[str, None] = "042_rating_v2_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"


def _existing_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(_TABLE):
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    if "rating_manual" in _existing_columns():
        return
    op.add_column(
        _TABLE,
        sa.Column(
            "rating_manual",
            sa.Boolean(),
            nullable=True,
            server_default=sa.text("FALSE"),
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    if "rating_manual" not in _existing_columns():
        return
    try:
        op.drop_column(_TABLE, "rating_manual")
    except Exception:
        pass

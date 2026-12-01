"""Make ``final_score`` the catalogue-comparable raw popularity again.

Album-relative normalization used to overwrite both ``popularity`` and
``final_score``. ``popularity`` is the album/artist-relative column used for
star decisions; ``final_score`` must stay the pre-remap blend so a track's
score can be compared ACROSS albums. Rows written before this migration still
hold the remapped value in ``final_score``; ``raw_score`` preserves the blend.

Idempotent: rows without a positive raw score are left alone.

Revision ID: 040_final_score_raw
Revises: 039_upcoming_release_genres
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "040_final_score_raw"
down_revision: Union[str, None] = "039_upcoming_release_genres"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("tracks"):
        return
    columns = {col["name"] for col in inspector.get_columns("tracks")}
    if not {"final_score", "raw_score"}.issubset(columns):
        return
    bind.execute(
        sa.text(
            "UPDATE tracks SET final_score = raw_score "
            "WHERE raw_score IS NOT NULL AND raw_score > 0"
        )
    )


def downgrade() -> None:
    # The previous values were derived, not authoritative; no safe inverse.
    pass

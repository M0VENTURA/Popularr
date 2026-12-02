"""Add Rating Engine V2 diagnostic columns to ``tracks``.

V2 runs beside V1: these columns record the V2 verdict and its evidence, while
``stars``/``star_rating`` stay owned by whichever engine is enabled. A rollback
to V1 therefore needs no schema change.

Revision ID: 041_rating_v2
Revises: 040_final_score_raw
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "041_rating_v2"
down_revision: Union[str, None] = "040_final_score_raw"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"

_COLUMNS: dict[str, Any] = {
    "v2_stars": sa.Integer(),
    "v2_reason": sa.Text(),
    "v2_catalogue_percentile": sa.Double(),
    "v2_album_percentile": sa.Double(),
    "v2_adjusted_score": sa.Double(),
    "v2_album_strength": sa.Double(),
    "v2_album_tier": sa.String(16),
    "v2_lb_signal": sa.Double(),
    "v2_age_adjusted_signal": sa.Double(),
    "v2_age_cohort_median": sa.Double(),
    "v2_age_cohort_label": sa.String(32),
    "v2_single_confidence": sa.String(16),
    "v2_five_star_route": sa.String(64),
    "v2_five_star_slot_rank": sa.Integer(),
    "v2_upper_tier_count": sa.Integer(),
    "v2_upper_tier_max": sa.Integer(),
    "v2_coverage_ok": sa.Boolean(),
    "v2_diagnostic": sa.String(32),
    "v2_computed_at": sa.DateTime(),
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
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tracks_v2_stars ON tracks (v2_stars DESC)"
    )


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
            # SQLite cannot DROP COLUMN; the migration chain only needs to be a
            # no-op there.
            pass

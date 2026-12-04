"""SPEC Phase 1: identity, single dimensions and diagnostic foundations.

Revision ID: 047_identity_and_diagnostics
Revises: 046_rating_v2_progress
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Any, Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "047_identity_and_diagnostics"
down_revision: Union[str, None] = "046_rating_v2_progress"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"

_COLUMNS: dict[str, Any] = {
    # Identity (SPEC §1.2 / §9)
    "canonical_song_id": sa.Text(),
    "recording_id": sa.Text(),
    "version_class": sa.Text(),
    "core_album_id": sa.Text(),
    "is_core_track": sa.Boolean(),
    # Single dimensions (SPEC §12)
    "single_identity_confidence": sa.Float(),
    "single_campaign_confidence": sa.Float(),
    "single_confidence_class": sa.Text(),
    "single_timing_class": sa.Text(),
    "single_match_type": sa.Text(),
    "single_release_date": sa.Text(),
    "single_cap_exception": sa.Boolean(),
    # Rating diagnostics + hashes (SPEC §37 / §38)
    "rating_config_version": sa.Text(),
    "rating_mode": sa.Text(),
    "lb_sample_confidence": sa.Text(),
    "age_cohort_id": sa.Text(),
    "age_cohort_version": sa.Text(),
    "shrunk_catalogue_percentile": sa.Float(),
    "album_percentile_status": sa.Text(),
    "five_star_candidate": sa.Boolean(),
    "upper_tier_rank": sa.Integer(),
    "version_collision": sa.Boolean(),
    "rating_confidence": sa.Float(),
    "rating_input_hash": sa.Text(),
    "provider_snapshot_at": sa.DateTime(),
    "genre_input_hash": sa.Text(),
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
    for name in ("canonical_song_id", "recording_id", "rating_input_hash",
                 "genre_input_hash"):
        if name in _COLUMNS:
            try:
                op.create_index(f"idx_tracks_{name}", _TABLE, [name])
            except Exception:
                pass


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

"""Add Rating V2 provenance, LB identity, album-class and final-star diagnostics.

Revision ID: 071_rating_v2_provenance_diagnostics
Revises: 070_release_group_disambiguation_cache
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "071_rating_v2_provenance_diagnostics"
down_revision: Union[str, None] = "070_release_group_disambiguation_cache"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "tracks"
_TEXT_COLUMNS = (
    "rating_origin",
    "lb_signal_source",
    "lb_identity_reason",
    "album_class",
)
_INT_COLUMNS = ("v2_route_stars", "v2_final_stars")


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
    for name in _TEXT_COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.Text(), nullable=True))
    for name in _INT_COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.Integer(), nullable=True))
    if "lb_identity_suspect" not in existing:
        op.add_column(
            _TABLE,
            sa.Column(
                "lb_identity_suspect",
                sa.Boolean(),
                server_default=sa.text("FALSE"),
                nullable=True,
            ),
        )
    if "stored_score_inputs" not in existing:
        op.add_column(
            _TABLE,
            sa.Column("stored_score_inputs", _json_type(), nullable=True),
        )
    _migrate_legacy_origins()


def _migrate_legacy_origins() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(_TABLE):
        return
    columns = {col["name"] for col in sa.inspect(bind).get_columns(_TABLE)}
    if "rating_origin" not in columns:
        return
    try:
        conditions: list[str] = []
        if "rating_source" in columns:
            conditions.append(
                "LOWER(COALESCE(rating_source, '')) IN "
                "('legacy', 'legacy_popularr_v1', 'legacy_popularr_rating')"
            )
        if "v2_diagnostic" in columns:
            conditions.append(
                "UPPER(COALESCE(v2_diagnostic, '')) = 'LEGACY_FROZEN_MIGRATED'"
            )
        if "v2_reason" in columns:
            conditions.append(
                "UPPER(COALESCE(v2_reason, '')) LIKE '%LEGACY_FROZEN_MIGRATED%'"
            )
        if "popularity_frozen" in columns:
            conditions.append("COALESCE(popularity_frozen, FALSE) = TRUE")
        row_guard = []
        if "rating_manual" in columns:
            row_guard.append("COALESCE(rating_manual, FALSE) = FALSE")
        if "rating_source" in columns:
            row_guard.append("LOWER(COALESCE(rating_source, '')) <> 'user'")
        if conditions:
            guard_sql = (
                " AND ".join(row_guard)
                if row_guard
                else "1 = 1"
            )
            bind.execute(
                sa.text(
                    f"""
                    UPDATE tracks
                    SET rating_origin = 'legacy'
                    WHERE COALESCE(rating_origin, '') = ''
                      AND {guard_sql}
                      AND ({' OR '.join(conditions)})
                    """
                )
            )
        if "rating_manual" in columns:
            bind.execute(
                sa.text(
                    """
                    UPDATE tracks
                    SET rating_origin = 'user'
                    WHERE COALESCE(rating_origin, '') = ''
                      AND COALESCE(rating_manual, FALSE) = TRUE
                    """
                )
            )
        elif "rating_source" in columns:
            bind.execute(
                sa.text(
                    """
                    UPDATE tracks
                    SET rating_origin = 'user'
                    WHERE COALESCE(rating_origin, '') = ''
                      AND LOWER(COALESCE(rating_source, '')) = 'user'
                    """
                )
            )
        if "popularity_frozen" in columns:
            clear_guard = []
            if "rating_manual" in columns:
                clear_guard.append("COALESCE(rating_manual, FALSE) = FALSE")
            if "rating_source" in columns:
                clear_guard.append("LOWER(COALESCE(rating_source, '')) <> 'user'")
            if clear_guard:
                bind.execute(
                    sa.text(
                        f"""
                        UPDATE tracks
                        SET popularity_frozen = FALSE
                        WHERE COALESCE(popularity_frozen, FALSE) = TRUE
                          AND {' AND '.join(clear_guard)}
                        """
                    )
                )
    except Exception:
        # A fresh/partial tracks table may not yet carry every legacy column;
        # the V2 engine derives the same provenance at run time.
        pass


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        return
    existing = _existing()
    for name in (
        "stored_score_inputs",
        "lb_identity_suspect",
        *_INT_COLUMNS,
        *_TEXT_COLUMNS,
    ):
        if name in existing:
            try:
                op.drop_column(_TABLE, name)
            except Exception:
                pass

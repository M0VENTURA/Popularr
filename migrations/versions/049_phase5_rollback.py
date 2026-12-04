"""Phase 5 rollback snapshots for rating/genre migration.

Revision ID: 049_phase5_rollback
Revises: 048_genre_diagnostics
Create Date: 2026-12-04
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "049_phase5_rollback"
down_revision: Union[str, None] = "048_genre_diagnostics"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("rating_migration_runs"):
        op.create_table(
            "rating_migration_runs",
            sa.Column("run_id", sa.Text(), primary_key=True),
            sa.Column("scope", sa.Text()),
            sa.Column("created_at", sa.DateTime()),
            sa.Column("status", sa.Text()),
            sa.Column("notes", sa.Text()),
        )
    if not inspector.has_table("rating_migration_snapshots"):
        op.create_table(
            "rating_migration_snapshots",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("run_id", sa.Text(), nullable=False),
            sa.Column("track_id", sa.Text(), nullable=False),
            sa.Column("previous_stars", sa.Integer()),
            sa.Column("previous_rating_source", sa.Text()),
            sa.Column("previous_rating_engine_version", sa.Integer()),
            sa.Column("previous_rating_updated_at", sa.Text()),
            sa.Column("previous_rating_migration_id", sa.Text()),
            sa.Column("previous_genres", sa.Text()),
            sa.Column("previous_genre_source", sa.Text()),
            sa.Column("previous_playlists_included_in", sa.Text()),
            sa.Column("previous_file_tag_json", sa.Text()),
            sa.Column("created_at", sa.DateTime()),
            sa.UniqueConstraint("run_id", "track_id"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in ("rating_migration_snapshots", "rating_migration_runs"):
        if inspector.has_table(table):
            op.drop_table(table)

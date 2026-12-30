"""Store release-group disambiguation and keep same-title releases distinct.

Revision ID: 070_release_group_disambiguation_cache
Revises: 069_genre_evidence_model
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "070_release_group_disambiguation_cache"
down_revision: Union[str, None] = "069_genre_evidence_model"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = {
    "missing_releases": "disambiguation",
    "artist_release_cache": "disambiguation",
}


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(table):
        return set()
    return {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    for table, column in _COLUMNS.items():
        if table in sa.inspect(op.get_bind()).get_table_names():
            if column not in _columns(table):
                op.add_column(table, sa.Column(column, sa.Text(), nullable=True))

    if op.get_bind().dialect.name == "postgresql":
        inspector = sa.inspect(op.get_bind())
        if inspector.has_table("artist_release_cache"):
            names = {c["name"] for c in inspector.get_unique_constraints("artist_release_cache")}
            if "uq_artist_release_artist_title_source" in names:
                op.execute(
                    "ALTER TABLE artist_release_cache "
                    "DROP CONSTRAINT uq_artist_release_artist_title_source"
                )
            if "uq_artist_release_artist_title_source_release" not in names:
                op.execute(
                    "ALTER TABLE artist_release_cache "
                    "ADD CONSTRAINT uq_artist_release_artist_title_source_release "
                    "UNIQUE (artist, title, source, release_id)"
                )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        inspector = sa.inspect(op.get_bind())
        if inspector.has_table("artist_release_cache"):
            names = {c["name"] for c in inspector.get_unique_constraints("artist_release_cache")}
            if "uq_artist_release_artist_title_source_release" in names:
                op.execute(
                    "ALTER TABLE artist_release_cache "
                    "DROP CONSTRAINT uq_artist_release_artist_title_source_release"
                )
            if "uq_artist_release_artist_title_source" not in names:
                op.execute(
                    "ALTER TABLE artist_release_cache "
                    "ADD CONSTRAINT uq_artist_release_artist_title_source "
                    "UNIQUE (artist, title, source)"
                )

    for table, column in _COLUMNS.items():
        if table in sa.inspect(op.get_bind()).get_table_names():
            if column in _columns(table):
                try:
                    op.drop_column(table, column)
                except Exception:
                    pass

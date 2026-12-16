"""Backfill provider genre lookup stamps for existing library rows.

MusicBrainz and Discogs genre lookups now honour their own configurable day
windows via ``tracks.musicbrainz_last_updated`` / ``discogs_last_updated``.
Existing rows already hold genres but predate those stamps; stamp them once at
deploy so the first scan does not re-query every provider row immediately.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "060_backfill_genre_lookup_stamps"
down_revision: Union[str, None] = "059_reset_album_file_tag_stamps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("tracks"):
        return
    columns = {col["name"] for col in inspector.get_columns("tracks")}
    required = {
        "musicbrainz_genres",
        "discogs_genres",
        "musicbrainz_last_updated",
        "discogs_last_updated",
    }
    if not required.issubset(columns):
        return

    for genre_col, stamp_col in (
        ("musicbrainz_genres", "musicbrainz_last_updated"),
        ("discogs_genres", "discogs_last_updated"),
    ):
        op.execute(
            sa.text(
                f"UPDATE tracks SET {stamp_col} = CURRENT_TIMESTAMP "
                f"WHERE {stamp_col} IS NULL "
                f"AND {genre_col} IS NOT NULL "
                f"AND LOWER(TRIM(CAST({genre_col} AS TEXT))) "
                f"NOT IN ('', '[]', '{{}}', 'null', 'none')"
            )
        )


def downgrade() -> None:
    pass

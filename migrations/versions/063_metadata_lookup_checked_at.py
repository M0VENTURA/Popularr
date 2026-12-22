"""Durable confirmed-miss timestamps for album metadata lookups.

A provider outage must not be recorded as a confirmed miss (the next scan has
to retry), while a successful lookup that genuinely found no album type,
release group, or Discogs album id must stop forcing that album through every
scan forever.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "063_metadata_lookup_checked_at"
down_revision: Union[str, None] = "062_musicbrainz_retry_queue"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    "musicbrainz_albumtype_checked_at",
    "release_group_checked_at",
    "discogs_album_id_checked_at",
)


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("tracks"):
        return
    existing = {col["name"] for col in sa.inspect(op.get_bind()).get_columns("tracks")}
    for column in _COLUMNS:
        if column not in existing:
            op.add_column("tracks", sa.Column(column, sa.TIMESTAMP(), nullable=True))


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("tracks"):
        return
    for column in _COLUMNS:
        try:
            op.drop_column("tracks", column)
        except Exception:
            pass

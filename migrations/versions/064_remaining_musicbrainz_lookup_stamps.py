"""Durable confirmed-lookup timestamps for remaining MusicBrainz fields.

Album release id, album-artist id, track artist id and work id now participate
in the scan completeness gate. A timestamp records that a lookup was actually
attempted (and returned a value or confirmed nothing) so a genuinely missing
entity is retried only after the 30-day window while a provider outage (which
never stamps) retries on the next scan.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "064_remaining_musicbrainz_lookup_stamps"
down_revision: Union[str, None] = "063_metadata_lookup_checked_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS = (
    "release_mbid_checked_at",
    "album_artist_mbid_checked_at",
    "artist_mbid_checked_at",
    "work_mbid_checked_at",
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

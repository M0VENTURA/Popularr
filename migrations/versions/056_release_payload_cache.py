"""Add musicbrainz_release_payloads (lossless release-payload cache).

Revision ID: 056_release_payload_cache
Revises: 055_duplicate_verdict

WHY A NEW TABLE
---------------
``musicbrainz_releases`` / ``musicbrainz_release_tracks`` previously doubled as
a metadata cache, but could not be repaired in place:

  * that table is LOSSY — 8 content columns for the ~25 fields
    ``_flatten_release`` returns, so a cache hit silently dropped
    ``artist_mbid``, ``release_track_mbid``, ``work_mbid``,
    ``writer``/``composer``/``lyricist`` and the track/disc totals;
  * it is ALSO the download queue's tracking table (queue_id, status,
    file_path, FK to download_queue, pruned by ``db_cleanup_service``), and its
    cache-fill does ``DELETE ... WHERE release_id`` — which deletes the queue's
    rows for that release.

This table stores the flattened payload VERBATIM as JSONB, keyed by release id,
so a cache hit is identical to a live fetch and cannot drift when
``_flatten_release`` grows a field.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "056_release_payload_cache"
down_revision: Union[str, None] = "055_duplicate_verdict"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("musicbrainz_release_payloads"):
        return
    op.create_table(
        "musicbrainz_release_payloads",
        sa.Column("release_id", sa.Text(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "fetched_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP")
        ),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("musicbrainz_release_payloads"):
        op.drop_table("musicbrainz_release_payloads")

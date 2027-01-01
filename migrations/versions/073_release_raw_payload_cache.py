"""Add musicbrainz_release_raw_payloads (raw release document cache).

Revision ID: 073_release_raw_payload_cache
Revises: 072_tracks_track_artist_norm_idx

WHY A SECOND PAYLOAD TABLE
--------------------------
``musicbrainz_release_payloads`` stores the FLATTENED payload (``_flatten_release``),
which cannot rebuild the scan's ``AlbumReleaseSnapshot`` — that parses
``media[].tracks[].recording`` off the raw MusicBrainz release document. The
scan used to re-fetch the raw document through the HTTP cache on every scan
(and after its TTL), and a release never looked up by the download path had no
durable cache at all.

This table stores the raw document verbatim, keyed by release id, written the
first time any lookup fetches the release (scan guard, album page, download,
missing tracks). Future scans and download matching read it from the database
instead of asking MusicBrainz again. Same 30-day freshness window as the
flattened payload cache.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "073_release_raw_payload_cache"
down_revision: Union[str, None] = "072_tracks_track_artist_norm_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("musicbrainz_release_raw_payloads"):
        return
    op.create_table(
        "musicbrainz_release_raw_payloads",
        sa.Column("release_id", sa.Text(), primary_key=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column(
            "fetched_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP")
        ),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("musicbrainz_release_raw_payloads"):
        op.drop_table("musicbrainz_release_raw_payloads")

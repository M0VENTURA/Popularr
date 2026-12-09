"""Add album_scan_state — one row per (scan_type, artist, album), last scan time.

Revision ID: 057_album_scan_state
Revises: 056_release_payload_cache

WHY
---
Every scan decides "is this album due for <scan_type>?" once per album, and the
answer comes from ``was_album_scanned`` — which probes ``scan_history`` **1-3
times per album**. On a 5,526-album library that is ~5,500-16,000 round trips
per scan just to decide what to skip. The function's own docstring records the
cost: "~45s of dead time between an album's header line and its first track".

``scan_history`` cannot answer this cheaply at scale:

  * it is UNBOUNDED — ``record_scan`` writes a 'started' row and a 'completed'
    row per album per scan type, and nothing ever prunes it;
  * the tolerant match wraps ``artist``/``album`` in ``LOWER(COALESCE(...))``,
    an expression predicate that cannot use ``idx_scan_history_scope``, so the
    planner may seq-scan the whole table for EVERY album.

So the "last completed scan" for each (scan_type, artist, album) is projected
into a small table that a whole scan can read in ONE query.

⚠️ NOT A NEW COLUMN ON ``tracks``. A per-scan-type timestamp on ``tracks``
would duplicate 5,526 albums x N scan types of timestamps across 69k track
rows, and it still could not answer "when was this ALBUM last scanned by the
Singles pass" without an aggregate.

⚠️ KEYS ARE CASEFOLDED. The tolerant lookup in ``was_album_scanned`` matched
case-insensitively; storing ``artist_key``/``album_key`` (casefolded, trimmed)
keeps that behaviour AND makes the primary key deterministic, so the same album
spelled two ways updates one row instead of creating two.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "057_album_scan_state"
down_revision: Union[str, None] = "056_release_payload_cache"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("album_scan_state"):
        op.create_table(
            "album_scan_state",
            sa.Column("scan_type", sa.Text(), primary_key=True),
            sa.Column("artist_key", sa.Text(), primary_key=True),
            sa.Column("album_key", sa.Text(), primary_key=True),
            sa.Column("artist", sa.Text()),
            sa.Column("album", sa.Text()),
            sa.Column("last_status", sa.Text()),
            sa.Column("last_scanned_at", sa.DateTime()),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
        )

    # ⚠️ BACKFILL FROM HISTORY, OR THE FIRST SCAN AFTER THIS MIGRATION WOULD
    # CONSIDER EVERY ALBUM NEVER-SCANNED AND RE-PROCESS THE WHOLE LIBRARY.
    # That is correct but very slow, and it would contradict every configured
    # window. Only COMPLETED rows count — ``was_album_scanned`` ignores
    # started/failed, and so must the projection.
    if inspector.has_table("scan_history"):
        op.execute(
            sa.text(
                """
                INSERT INTO album_scan_state
                    (scan_type, artist_key, album_key, artist, album,
                     last_status, last_scanned_at)
                SELECT scan_type,
                       LOWER(TRIM(COALESCE(artist, ''))),
                       LOWER(TRIM(COALESCE(album, ''))),
                       MAX(artist),
                       MAX(album),
                       'completed',
                       MAX(started_at)
                FROM scan_history
                WHERE status = 'completed'
                  AND TRIM(COALESCE(artist, '')) <> ''
                  AND TRIM(COALESCE(album, '')) <> ''
                  AND scan_type IS NOT NULL
                GROUP BY scan_type,
                         LOWER(TRIM(COALESCE(artist, ''))),
                         LOWER(TRIM(COALESCE(album, '')))
                ON CONFLICT (scan_type, artist_key, album_key) DO NOTHING
                """
            )
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("album_scan_state"):
        op.drop_table("album_scan_state")

"""Index ``LOWER(COALESCE(NULLIF(artist, ''), album_artist))`` for queue reconciliation.

Revision ID: 072_tracks_track_artist_norm_idx
Revises: 071_rating_v2_provenance_diagnostics
Create Date: 2026-12-31

Why
---
``_candidate_rows`` (``services/downloads/library_copy_service.py``) is called
once per queue row by the library-copy path and by the maintenance pass
``reconcile_queue_items_in_target_album`` (up to 500 rows per pass). Its filter
is a two-arm OR:

    WHERE (
        LOWER(COALESCE(NULLIF(artist, ''), album_artist)) = :artist
     OR LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = :artist
    )

The second arm is served by ``idx_tracks_artist_norm`` (db/schema.py). The
FIRST has no index, so the planner cannot form a complete BitmapOr and falls
back to a sequential scan of ``tracks`` per queue row — the reported
``Maintenance hook timed out ... still_running=True`` (120 s) on the queue
batch. This index closes that gap.

Dialect-guarded like 037/038: the SQLite test engine cannot build an expression
index reliably and does not have the row counts that make one matter.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "072_tracks_track_artist_norm_idx"
down_revision: Union[str, None] = "071_rating_v2_provenance_diagnostics"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "idx_tracks_track_artist_norm"
_EXPR = "LOWER(COALESCE(NULLIF(artist, ''), album_artist))"


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("tracks"):
        return
    if bind.dialect.name != "postgresql":
        return
    op.execute(f"CREATE INDEX IF NOT EXISTS {_INDEX} ON tracks ({_EXPR})")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")

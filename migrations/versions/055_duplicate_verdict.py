"""Add tracks.duplicate_verdict / duplicate_reason / duplicate_checked_at.

Revision ID: 055_duplicate_verdict
Revises: 054_single_date_precision

WHY THIS EXISTS
---------------
``recommend_duplicate_keeper`` already decides which copy of a duplicated track
to keep and why — but it was computed on demand, per page render, and thrown
away. So:

  * the album page could only show the verdict if it re-ran the whole scoring
    pass every time (reading every copy's audio file for quality);
  * a NEWLY imported copy had no verdict at all until something re-requested
    the duplicate list;
  * nothing could answer "is this row the wrong copy?" from the database.

Storing the verdict makes it a durable fact about the row, so the page, the
import and any later reconciliation read the same answer without re-scoring.

⚠️ Advisory only. These columns never cause a delete. ``duplicate_verdict`` is
``'keep'`` / ``'delete'`` / NULL, and deleting remains an explicit user action
(which now also happens automatically when a "Redownload correct version"
import replaces the old file — see ``replace_track_id``).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "055_duplicate_verdict"
down_revision: Union[str, None] = "054_single_date_precision"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("duplicate_verdict", sa.Text()),
    ("duplicate_reason", sa.Text()),
    ("duplicate_checked_at", sa.DateTime()),
    #: The copies this row was judged against, comma-separated track ids. Kept
    #: so a verdict can be invalidated when the GROUP changes (a new copy
    #: imported, or one removed) without re-scoring every album.
    ("duplicate_group_ids", sa.Text()),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("tracks"):
        return
    existing = {c["name"] for c in inspector.get_columns("tracks")}
    for name, column_type in _COLUMNS:
        if name not in existing:
            op.add_column("tracks", sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("tracks"):
        return
    existing = {c["name"] for c in inspector.get_columns("tracks")}
    for name, _column_type in _COLUMNS:
        if name in existing:
            op.drop_column("tracks", name)

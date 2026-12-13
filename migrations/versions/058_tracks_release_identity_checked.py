"""Durable release-identity reconciliation stamp on tracks.

WHY
---
A release-bound album (a unique ``musicbrainz_album_mbid`` or
``musicbrainz_releasegroupid``) can be skipped by a non-forced scan even though
its tracks are missing the identity the release already carries:
``musicbrainz_releasetrackid`` and ``musicbrainz_artistid``. ``is_album_incomplete``
did not require those fields, so the album was "complete" and the release
snapshot was never applied. A manual album lookup filled them immediately — the
evidence was there, the skip gate just never asked for it.

THE GUARD
---------
Requiring those fields outright would rerun every album whose folder holds
extras that no release track can map (a 15-track folder bound to a 12-track
release), forever. So track_stage stamps ``release_identity_checked_at`` whenever
the scan actually resolved the album's release and processed the track — mapped
or not. A fresh stamp means "this row was checked against the release and has no
release-track id"; the gate then stops forcing the album. The stamp ages out
(30 days) so a corrected release or a newly added edition is retried.

Column is TIMESTAMP (matching the other freshness columns) and nullable; a row
that predates it reads as "never checked", which forces exactly one pass.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "058_tracks_release_identity_checked"
down_revision: Union[str, None] = "057_album_scan_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The tracks table is created by the schema BOOTSTRAP (db/schema.py), not by
    # this chain — a missing table means there is nothing to add.
    if not sa.inspect(op.get_bind()).has_table("tracks"):
        return
    bind = op.get_bind()
    existing = {col["name"] for col in sa.inspect(bind).get_columns("tracks")}
    if "release_identity_checked_at" not in existing:
        # Inspector-guarded + dialect-portable: ``ADD COLUMN IF NOT EXISTS`` is
        # PostgreSQL-only and the chain also runs on the SQLite test engine.
        op.add_column(
            "tracks",
            sa.Column("release_identity_checked_at", sa.TIMESTAMP(), nullable=True),
        )


def downgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("tracks"):
        return
    try:
        op.drop_column("tracks", "release_identity_checked_at")
    except Exception:
        # SQLite cannot ALTER/DROP a column; the chain only needs to be a no-op.
        pass

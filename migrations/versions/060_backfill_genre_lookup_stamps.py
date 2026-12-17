"""Marker for provider genre lookup stamp initialization.

A mass backfill of ``musicbrainz_last_updated`` / ``discogs_last_updated`` over
the whole tracks table is intentionally not run at startup: the UPDATE would
rewrite every row and maintain every index while the container is waiting for
migrations. Tracks that already have provider genres but no timestamp are
treated as fresh by the runtime genre pass and stamped when next visited.
"""

from __future__ import annotations

from typing import Sequence, Union

revision: str = "060_backfill_genre_lookup_stamps"
down_revision: Union[str, None] = "059_reset_album_file_tag_stamps"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass

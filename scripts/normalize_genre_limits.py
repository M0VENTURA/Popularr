"""Clamp legacy stored genre lists to the configured core/marker limits.

The 2026-12-14 popularity report still contained 1,104 rows above the configured
three core genres (76 with more than six, up to 24). Some are old no-evidence
values the resync leaves unchanged; some are held family changes. This pass
canonicalises the stored value and trims it without calling any provider, so it
is safe to run over the whole library.

Dry-run by default::

    python scripts/normalize_genre_limits.py
    python scripts/normalize_genre_limits.py --artist "Placebo"
    python scripts/normalize_genre_limits.py --apply
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from sqlalchemy import text

from db.engine import db_session


def normalize_genre_limits(
    *,
    artist: str | None = None,
    album: str | None = None,
    apply: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    from helpers.config_helpers import get_genre_track_limit
    from services.enrichment.genre_aggregation_service import _marker_append_limit
    from services.enrichment.genre_resync_service import normalize_genre_value

    max_core = max(1, int(get_genre_track_limit()))
    max_markers = _marker_append_limit()

    where = ["genres IS NOT NULL", "TRIM(genres) <> ''"]
    params: dict[str, Any] = {}
    if artist:
        where.append(
            "LOWER(COALESCE(NULLIF(album_artist, ''), artist)) = LOWER(:artist)"
        )
        params["artist"] = artist
    if album:
        where.append("LOWER(album) = LOWER(:album)")
        params["album"] = album
    sql = (
        "SELECT id, artist, album, title, genres, genre_source FROM tracks "
        "WHERE " + " AND ".join(where) +
        " ORDER BY COALESCE(NULLIF(album_artist, ''), artist), album, "
        "disc_number, track_number"
    )
    if limit:
        sql += " LIMIT :limit"
        params["limit"] = int(limit)

    with db_session() as session:
        rows = [
            dict(row._mapping)
            for row in session.execute(text(sql), params).fetchall() or []
        ]

    changed: list[tuple[str, str, str]] = []
    groups_by_id: dict[str, str] = {}
    skipped_manual = 0
    for row in rows:
        if str(row.get("genre_source") or "").strip().casefold() == "user_manual":
            skipped_manual += 1
            continue
        before = str(row.get("genres") or "").strip()
        try:
            from services.enrichment.genre_finalise import (
                finalise_genres,
                render_genre_output,
            )

            _final = finalise_genres(before, row=row, album_context={"album": row.get("album") or ""})
            after = render_genre_output(_final.get("genres") or [])
            _groups = json.dumps(
                _final.get("genre_source_groups") or {}, ensure_ascii=False
            )
        except Exception:
            after = normalize_genre_value(before, max_core, max_markers)
            _groups = json.dumps({}, ensure_ascii=False)
        if after and after != before:
            changed.append((str(row["id"]), before, after))
            groups_by_id[str(row["id"])] = _groups

    written = 0
    if apply and changed:
        with db_session() as session:
            for track_id, _before, after in changed:
                session.execute(
                    text(
                        "UPDATE tracks SET genres = :genres, "
                        "genre_source = 'popularr_generated', "
                        "genre_source_groups = :genre_source_groups "
                        "WHERE CAST(id AS TEXT) = :id"
                    ),
                    {
                        "genres": after,
                        "genre_source_groups": groups_by_id.get(track_id, "{}"),
                        "id": track_id,
                    },
                )
                written += 1
            session.commit()

    return {
        "scanned": len(rows),
        "would_change": len(changed),
        "written": written,
        "skipped_user_manual": skipped_manual,
        "max_core": max_core,
        "max_markers": max_markers,
        "dry_run": not apply,
        "sample": [
            {
                "id": track_id,
                "before": before,
                "after": after,
            }
            for track_id, before, after in changed[:10]
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artist")
    parser.add_argument("--album")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--apply", action="store_true", help="write the clamped values")
    args = parser.parse_args()
    result = normalize_genre_limits(
        artist=args.artist,
        album=args.album,
        apply=args.apply,
        limit=args.limit,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

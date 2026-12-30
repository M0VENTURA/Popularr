"""Repair stale album-level genre blends stored before 968c10d1.

Those rows hold 20-67 provider genres because an album-level overwrite wrote
one blend onto every sibling track. They keep feeding playlist pools, so they
are re-derived from the track's OWN evidence through the canonical pipeline.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)
_STALE_BLEND_THRESHOLD = 12


def repair_stale_blends(*, dry_run: bool = True, limit: int = 500) -> dict[str, Any]:
    """Re-pool stale blends from the track's own evidence. Returns a summary."""
    from services.enrichment.genre_aggregation_service import (
        MAX_POOL_GENRES,
        playlist_pool_genres,
    )
    from services.enrichment.genre_sources import GENRE_EVIDENCE_SOURCES

    sources = list(GENRE_EVIDENCE_SOURCES)
    columns = ", ".join(dict.fromkeys(column for _, column in sources))
    with db_session() as session:
        rows = session.execute(
            text(
                "SELECT id, genres, " + columns + " FROM tracks"
                " WHERE genres IS NOT NULL AND genres <> ''"
                f" LIMIT {int(limit)}"
            )
        ).fetchall() or []

    stale: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row._mapping)
        raw = str(data.get("genres") or "")
        tokens = [t.strip() for t in raw.replace("|", ",").split(",") if t.strip()]
        if len(tokens) <= _STALE_BLEND_THRESHOLD:
            continue
        source_map: dict[str, list[str]] = {}
        for source, column in sources:
            value = data.get(column)
            if not value:
                continue
            items = value if isinstance(value, list) else str(value).split(",")
            cleaned = [str(item).strip() for item in items if str(item).strip()]
            if cleaned:
                source_map[source] = cleaned
        stale.append({
            "id": str(data["id"]),
            "found": len(tokens),
            "source_map": source_map,
        })

    repaired = 0
    if not dry_run and stale:
        from services.enrichment.genre_pipeline import run_genre_pipeline

        with db_session() as session:
            for entry in stale:
                if not entry["source_map"]:
                    continue
                result = run_genre_pipeline(
                    entry["source_map"],
                    row={"id": entry["id"]},
                )
                genres = playlist_pool_genres(
                    result.get("genres") or [], limit=MAX_POOL_GENRES
                )
                if not genres:
                    continue
                session.execute(
                    text(
                        "UPDATE tracks SET genres = :genres,"
                        " genre_source = 'popularr_generated',"
                        " genre_source_groups = :genre_source_groups,"
                        " genre_pipeline_version = '3' WHERE id = :id"
                    ),
                    {
                        "genres": "; ".join(genres),
                        "genre_source_groups": json.dumps(
                            result.get("genre_source_groups") or {},
                            ensure_ascii=False,
                        ),
                        "id": entry["id"],
                    },
                )
                repaired += 1
            session.commit()
        logger.info("Repaired stale genre blends", found=len(stale), repaired=repaired)

    return {
        "scanned": len(rows),
        "stale": len(stale),
        "repaired": repaired,
        "dry_run": dry_run,
        "sample": stale[:10],
    }


def main() -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write repairs")
    parser.add_argument("--limit", type=int, default=500)
    args = parser.parse_args()
    result = repair_stale_blends(dry_run=not args.apply, limit=args.limit)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

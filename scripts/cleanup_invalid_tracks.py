"""Find and remove empty/duplicate track rows left by older imports.

The 2026-12-14 export contained 44 completely blank rows and 501 duplicate
artist/album/title groups. This tool is dry-run by default. It can:

* delete rows whose title, artist AND album are all blank;
* delete duplicates only when they share the SAME artist, album, title, disc
  and track position, keeping the strongest-rated/newest row.

Tracks such as the multiple ``[silence]`` entries with different positions are
reported but never treated as duplicates.

    python scripts/cleanup_invalid_tracks.py
    python scripts/cleanup_invalid_tracks.py --apply --delete-empty --dedupe
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from typing import Any

from sqlalchemy import text

from db.engine import db_session


def _norm(value: Any) -> str:
    return str(value or "").strip().casefold()


def inspect_and_cleanup(
    *,
    apply: bool = False,
    delete_empty: bool = False,
    dedupe: bool = False,
) -> dict[str, Any]:
    from db.repositories.tracks import delete_tracks_by_id

    with db_session() as session:
        rows = [
            dict(row._mapping)
            for row in session.execute(
                text(
                    "SELECT id, title, artist, album, album_artist, disc_number, "
                    "track_number, stars, v2_stars, last_scanned, file_path "
                    "FROM tracks"
                )
            ).fetchall() or []
        ]

    empty = [
        row for row in rows
        if not _norm(row.get("title"))
        and not _norm(row.get("artist"))
        and not _norm(row.get("album"))
    ]

    duplicate_groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row in empty:
            continue
        duplicate_groups[
            (
                _norm(row.get("album_artist") or row.get("artist")),
                _norm(row.get("album")),
                _norm(row.get("title")),
                _norm(row.get("disc_number") or "1"),
                _norm(row.get("track_number")),
            )
        ].append(row)
    duplicates = {
        key: group for key, group in duplicate_groups.items()
        if len(group) > 1 and key[-1]
    }

    to_delete: set[str] = set()
    if delete_empty:
        to_delete.update(str(row["id"]) for row in empty if row.get("id"))

    kept: list[dict[str, Any]] = []
    if dedupe:
        for key, group in duplicates.items():
            ordered = sorted(
                group,
                key=lambda row: (
                    int(row.get("v2_stars") or row.get("stars") or 0),
                    str(row.get("last_scanned") or ""),
                ),
                reverse=True,
            )
            keeper = ordered[0]
            kept.append({"key": key, "id": str(keeper["id"])})
            for row in ordered[1:]:
                if row.get("id"):
                    to_delete.add(str(row["id"]))

    deleted = 0
    if apply and to_delete:
        deleted = int(
            delete_tracks_by_id(
                to_delete, context="invalid/duplicate row cleanup"
            )
        )

    title_groups: dict[tuple[str, str, str], int] = defaultdict(int)
    for row in rows:
        title_groups[
            (
                _norm(row.get("artist")),
                _norm(row.get("album")),
                _norm(row.get("title")),
            )
        ] += 1

    return {
        "tracks": len(rows),
        "empty_rows": len(empty),
        "duplicate_title_groups": sum(1 for count in title_groups.values() if count > 1),
        "duplicate_position_groups": len(duplicates),
        "duplicate_position_rows": sum(len(group) for group in duplicates.values()),
        "delete_candidates": len(to_delete),
        "deleted": deleted,
        "dry_run": not apply,
        "sample_empty": empty[:5],
        "sample_duplicates": [
            {
                "key": key,
                "ids": [str(row.get("id")) for row in group[:4]],
                "titles": [str(row.get("title")) for row in group[:4]],
            }
            for key, group in list(duplicates.items())[:5]
        ],
        "kept": kept[:5],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--delete-empty", action="store_true")
    parser.add_argument("--dedupe", action="store_true")
    args = parser.parse_args()
    result = inspect_and_cleanup(
        apply=args.apply,
        delete_empty=args.delete_empty,
        dedupe=args.dedupe,
    )
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

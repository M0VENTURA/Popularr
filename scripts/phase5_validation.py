"""Phase 5 production validation CLI.

Usage:
  python -m scripts.phase5_validation snapshot --run-id <id> [--artist A]
  python -m scripts.phase5_validation dry-run --out <csv> [--run-id <id>]
  python -m scripts.phase5_validation migrate-provenance --run-id <id>
  python -m scripts.phase5_validation rollback --run-id <id>
  python -m scripts.phase5_validation report --out <json>

No command changes thresholds. ``dry-run`` never writes stars/files.
"""

from __future__ import annotations

import argparse
import json

from services.popularity.rating_v2 import phase5_validation as p5
from services.popularity.rating_v2.config import get_rating_v2_config
from services.popularity.rating_v2.engine import rate_library
from services.popularity.rating_v2.service import load_rating_v2_rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot")
    snap.add_argument("--run-id")
    snap.add_argument("--artist")

    dry = sub.add_parser("dry-run")
    dry.add_argument("--out", required=True)
    dry.add_argument("--run-id")
    dry.add_argument("--artist")
    dry.add_argument("--album")

    prov = sub.add_parser("migrate-provenance")
    prov.add_argument("--run-id")
    prov.add_argument(
        "--confirm-write", action="store_true",
        help="Required: provenance migration writes rating_source.",
    )
    backfill = sub.add_parser("backfill-rating-provenance")
    backfill.add_argument("--confirm-write", action="store_true")

    roll = sub.add_parser("rollback")
    roll.add_argument("--run-id", required=True)

    report = sub.add_parser("report")
    report.add_argument("--out", required=True)
    report.add_argument("--artist")
    report.add_argument("--album")

    genre = sub.add_parser("genre-dry-run")
    genre.add_argument("--out", required=True)
    genre.add_argument("--artist")
    genre.add_argument("--album")
    genre.add_argument("--limit", type=int)

    args = parser.parse_args()
    if args.command == "snapshot":
        result = p5.create_snapshot(
            args.run_id, scope={"artist": args.artist} if args.artist else None
        )
    elif args.command == "dry-run":
        result = p5.export_dry_run(
            args.out, run_id=args.run_id, artist=args.artist, album=args.album
        )
    elif args.command == "migrate-provenance":
        if not args.confirm_write:
            parser.error(
                "migrate-provenance writes rating_source; pass --confirm-write "
                "only after snapshot + dry-run + report have been reviewed"
            )
        result = p5.migrate_provenance(args.run_id)
    elif args.command == "backfill-rating-provenance":
        if not args.confirm_write:
            parser.error("backfill-rating-provenance writes rating_source; pass --confirm-write")
        result = p5.backfill_rating_provenance()
    elif args.command == "rollback":
        result = p5.rollback(args.run_id)
    elif args.command == "genre-dry-run":
        from services.enrichment.genre_resync_service import preview_genres

        result = preview_genres(
            artist=args.artist, album=args.album, limit_tracks=args.limit
        )
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2, default=str)
    else:
        rows = load_rating_v2_rows(artist=args.artist, album=args.album)
        results = rate_library(rows)
        cfg = get_rating_v2_config()
        result = {
            "rating_distribution": p5.rating_distribution(rows, results),
            "album_caps": p5.validate_album_caps(rows, results, cfg),
            "singles": p5.validate_singles(rows, results),
            "playlists": p5.validate_generated_playlists(),
            "playlist_invariants": p5.validate_playlist_invariants(),
            "genres": p5.validate_genre_provenance(),
        }
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(result, handle, indent=2, default=str)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

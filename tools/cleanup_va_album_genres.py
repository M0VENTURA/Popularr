"""Clear album-level genres stored on Various Artists compilation tracks.

The scan now uses only a recording's own MusicBrainz genres (and never the
compilation's release-group or Discogs release genres) for VA tracks. This
repairs the values written before that fix.

Dry run (default):

    python tools/cleanup_va_album_genres.py --album "Hottest 100 (1999)"

Apply, then rebuild the final genres/tags with the normal Genre Resync:

    python tools/cleanup_va_album_genres.py --album "Hottest 100 (1999)" --apply

A scan in progress owns the shared MusicBrainz budget; stop it first, or pass
``--force`` to compete with it.
"""

from __future__ import annotations

import argparse
import json

from services.enrichment.va_genre_cleanup_service import cleanup_va_album_genres


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Clear album-derived genres from Various Artists compilation tracks "
            "and refresh MusicBrainz from each recording's own genres."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the changes (default is a dry run)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="maximum number of VA tracks to examine",
    )
    parser.add_argument("--artist", default=None, help="only tracks by this track artist")
    parser.add_argument("--album", default=None, help="only this album")
    parser.add_argument(
        "--force",
        action="store_true",
        help="run even while a scan is active (both share the MB limiter)",
    )
    args = parser.parse_args(argv)

    if not args.force:
        try:
            from services.scanning.scan_activity import scan_is_running

            if scan_is_running():
                print(
                    "A scan is running and owns the shared MusicBrainz budget. "
                    "Stop it first, or pass --force."
                )
                return 2
        except Exception:
            pass

    summary = cleanup_va_album_genres(
        apply=args.apply,
        limit=args.limit,
        artist=args.artist,
        album=args.album,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if not args.apply:
        print("\nDry run only. Re-run with --apply, then run the Genre Resync.")
    else:
        print("\nApplied. Run the Genre Resync/tag sync to rebuild final genres and files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

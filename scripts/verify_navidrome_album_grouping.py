#!/usr/bin/env python
"""Trigger a Navidrome full rescan and verify an album is one release.

Example:
  python scripts/verify_navidrome_album_grouping.py \
      --artist "Various Artists" --album "Hottest 100 (1999)"
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artist", required=True)
    parser.add_argument("--album", required=True)
    parser.add_argument("--no-rescan", action="store_true")
    parser.add_argument("--wait-seconds", type=float, default=1800.0)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    from services.scanning.navidrome_scan_service import get_nav_client

    try:
        client = get_nav_client()
    except Exception as exc:
        print(f"Navidrome is not configured: {exc}")
        return 2
    if client is None:
        print("Navidrome is not configured")
        return 2

    scan_ok = True
    if not args.no_rescan:
        scan_ok = bool(
            client.trigger_and_wait_for_scan(
                full_scan=True,
                max_wait_seconds=args.wait_seconds,
            )
        )

    artist_key = args.artist.strip().casefold()
    album_key = args.album.strip().casefold()
    albums = client.get_albums() or []
    matches = [
        a
        for a in albums
        if str(a.get("name") or a.get("title") or "").strip().casefold() == album_key
        and (
            not artist_key
            or str(a.get("artist") or "").strip().casefold() == artist_key
            or album_key
        )
    ]
    # The artist filter above is intentionally loose for VA albums (Navidrome
    # may expose the album artist as "Various Artists"); an exact album name is
    # the discriminator this script checks.
    result = {
        "scan_completed": scan_ok,
        "artist": args.artist,
        "album": args.album,
        "matching_albums": len(matches),
        "albums": [
            {
                "id": a.get("id"),
                "name": a.get("name") or a.get("title"),
                "artist": a.get("artist"),
                "musicBrainzId": a.get("musicBrainzId"),
                "songCount": a.get("songCount"),
            }
            for a in matches
        ],
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Scan completed: {scan_ok} | albums named {args.album!r}: "
            f"{len(matches)}"
        )
        for a in result["albums"]:
            print(
                f"  - {a['artist']} / {a['name']} (id={a['id']}, "
                f"songs={a.get('songCount')}, mb={a.get('musicBrainzId') or '-'})"
            )
    return 0 if scan_ok and len(matches) == 1 else 1


if __name__ == "__main__":
    raise SystemExit(main())

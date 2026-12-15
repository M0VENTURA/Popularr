#!/usr/bin/env python
"""List albums whose tracks disagree on album-level tags.

Examples:
  python scripts/audit_album_tag_consistency.py --json
  python scripts/audit_album_tag_consistency.py --artist "Various Artists"
  python scripts/audit_album_tag_consistency.py --artist "Various Artists" \
      --album "Hottest 100 (1999)"
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artist", default="")
    parser.add_argument("--album", default="")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="run the album tag sync for each disagreeing album (writes DB/files)",
    )
    args = parser.parse_args()

    from services.metadata.album_tag_audit import audit_album_tag_consistency

    result = audit_album_tag_consistency(
        artist=args.artist or None,
        album=args.album or None,
    )
    if result.get("error"):
        print(json.dumps(result, indent=2) if args.json else f"audit failed: {result['error']}")
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Scanned {result.get('tracks_scanned', 0)} track(s); "
            f"{result.get('count', 0)} album(s) disagree on album-level tags."
        )
        for item in result.get("albums") or []:
            print(f"\n{item['artist']} — {item['album']} ({item['tracks']} tracks)")
            for field, detail in (item.get("fields") or {}).items():
                values = detail.get("values") or {}
                expected = detail.get("expected")
                suffix = f" expected={expected}" if expected is not None else ""
                print(f"  {field}: {values}{suffix}")

    if args.apply and result.get("albums"):
        from services.metadata.album_tag_sync_service import sync_album_file_tags

        for item in result["albums"]:
            try:
                sync_album_file_tags(item["artist"], item["album"])
                print(f"Synced: {item['artist']} — {item['album']}")
            except Exception as exc:
                print(f"Sync failed for {item['artist']} — {item['album']}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

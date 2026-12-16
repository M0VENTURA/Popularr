#!/usr/bin/env python
"""Clear false cover-check stamps so the deep cover detector runs again.

The track-stage shallow check previously stamped `no_match` as checked, so
the deep detector skipped those tracks for the recheck window. Use this for
Various Artists compilations after upgrading.

Examples:
  python scripts/reset_cover_check_stamps.py --va-only
  python scripts/reset_cover_check_stamps.py --va-only --apply
  python scripts/reset_cover_check_stamps.py --artist "Various Artists" --album "Chef Aid" --apply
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
    parser.add_argument("--va-only", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    from services.enrichment.cover_verdict_repair_service import reset_cover_check_stamps

    result = reset_cover_check_stamps(
        artist=args.artist or None,
        album=args.album or None,
        va_only=args.va_only,
        apply=args.apply,
    )
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        if result.get("error"):
            print(f"Cover stamp audit failed: {result['error']}")
            return 1
        print(
            f"Affected negative cover checks: {result.get('affected', 0)}; "
            f"reset: {result.get('applied', 0)}"
        )
        for row in result.get("sample") or []:
            print(
                f"  {row.get('album_artist') or row.get('artist')} — "
                f"{row.get('album')} / {row.get('title')}"
            )
    return 0 if not result.get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())

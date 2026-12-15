#!/usr/bin/env python
"""Audit (and optionally repair) Various Artists track artist MBIDs.

Examples:
  python scripts/audit_va_artist_ids.py
  python scripts/audit_va_artist_ids.py --json
  python scripts/audit_va_artist_ids.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    from services.metadata.va_artist_id_audit import audit_va_track_artist_ids

    result = audit_va_track_artist_ids(apply=args.apply)
    if not result.get("success"):
        print(json.dumps(result, indent=2) if args.json else f"audit failed: {result.get('error')}")
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        counts = result.get("counts") or {}
        print(
            "VA tracks: {va_tracks} | contaminated: {contaminated} | "
            "missing: {missing} | ok: {ok}".format(**counts)
        )
        for item in result.get("findings") or []:
            print(
                f"  [{item['status']}] {item.get('artist')} — {item.get('title')} "
                f"current={item.get('current_artist_mbid') or '-'} "
                f"expected={item.get('expected_artist_mbid') or '-'}"
            )
        if args.apply:
            print(f"Applied repairs: {result.get('applied', 0)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

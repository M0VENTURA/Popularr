"""Migrate a stale legacy full genre-vocabulary override into a base-versioned diff.

A legacy full override whose ``version`` differs from the shipped vocabulary is
ignored (the shipped default wins) and reported as a conflict. This tool diffs
it against the current shipped vocabulary and (with ``--write``) stores the
result as a base-versioned override, backing the legacy file up first.

Run inside the app container:

    python tools/migrate_genre_vocabulary_override.py          # dry run: list what would carry over
    python tools/migrate_genre_vocabulary_override.py --write  # write the diff (legacy file backed up)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.enrichment import genre_vocabulary as gv  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="write the migrated diff override (the legacy file is backed up)",
    )
    args = parser.parse_args(argv)
    result = gv.migrate_legacy_override(write=args.write)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""One-off audit: which Config schema keys are actually read?

This is a development tool, not part of the app. It parses the declarative
Config schema and searches the runtime sources for each key. Keys it cannot find
are candidates for removal; keys found only by their leaf segment are marked
REVIEW because they may be read indirectly (a helper returning a whole block).

Usage:  py -3 scripts/config_usage_audit.py [section ...]
Default sections: rating_v2 single_detection popularity playlists
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECTIONS = ("rating_v2", "single_detection", "popularity", "playlists")
EXCLUDED_DIRS = {".git", "__pycache__", "old_system", "tests", "node_modules",
                 ".venv", "venv", "migrations"}
EXCLUDED_FILES = {
    "helpers/config_schema.py",
    "scripts/config_usage_audit.py",
}


def _sources() -> list[Path]:
    files: list[Path] = []
    for base, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        for name in names:
            if not name.endswith((".py", ".html", ".js")):
                continue
            path = Path(base) / name
            rel = path.relative_to(ROOT).as_posix()
            if rel in EXCLUDED_FILES:
                continue
            files.append(path)
    return files


def main(argv: list[str]) -> int:
    sys.path.insert(0, str(ROOT))
    from helpers.config_schema import SCHEMA

    sections = tuple(argv[1:]) or SECTIONS
    files = _sources()
    texts = {path: path.read_text(encoding="utf-8", errors="ignore") for path in files}

    for section in sections:
        fields = SCHEMA.get(section, ())
        if not fields:
            print(f"\n## {section}: (no fields)")
            continue
        print(f"\n## {section}")
        for field in fields:
            key = str(field.key)
            leaf = key.rsplit(".", 1)[-1]
            exact = re.compile(rf"(?<![A-Za-z0-9_.]){re.escape(key)}(?![A-Za-z0-9_])")
            leaf_re = re.compile(rf"[\"']{re.escape(leaf)}[\"']")
            exact_hits = [(p, t) for p, t in texts.items() if exact.search(t)]
            leaf_hits = [(p, t) for p, t in texts.items() if leaf_re.search(t)]
            if exact_hits:
                state = "USED"
                where = ", ".join(
                    f"{p.relative_to(ROOT).as_posix()}"
                    for p, _ in exact_hits[:4]
                )
            elif leaf_hits:
                state = "REVIEW"
                where = ", ".join(
                    f"{p.relative_to(ROOT).as_posix()}"
                    for p, _ in leaf_hits[:4]
                )
            else:
                state = "DEAD"
                where = ""
            print(f"{state:6} | {field.group:24} | {key:55} | {where}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

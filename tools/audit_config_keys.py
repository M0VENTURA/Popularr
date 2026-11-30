"""Report config keys that no production code reads.

Why this exists
---------------
The Config page has accumulated knobs over time. Some were superseded by a
single canonical setting, some were rendered but never read, and some are only
read by tests. Deleting a key blindly is unsafe, so the first step is an audit.

This is a HEURISTIC, not proof. It searches non-test, non-legacy Python for the
leaf key as a quoted string. A key accessed through a shared constant, a
mapping, or a differently-named config section will be reported even though it
is used — always confirm before removing.

Usage::

    py tools/audit_config_keys.py config.yaml
    py tools/audit_config_keys.py --keys playlists.covers_min_stars ...
    py tools/audit_config_keys.py config.json --json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Iterable

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"old_system", "tests", "__pycache__", "migrations", ".git", "tools"}
#: These files DECLARE settings (defaults/normalisation/export). A reference
#: here is not a consumer: a key can be listed forever with nothing reading it.
_PLUMBING = {
    "helpers/config_helpers.py",
    "helpers/config_export.py",
}


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Dotted path -> leaf value. Lists are a single leaf (their shape matters)."""
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, child in value.items():
            out.update(flatten(child, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        out[prefix] = value
    else:
        out[prefix] = value
    return out


def production_sources() -> dict[Path, str]:
    sources: dict[Path, str] = {}
    for path in REPO_ROOT.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        try:
            sources[path] = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
    return sources


#: Keys too generic to audit by name: every module says "enabled"/"name".
_GENERIC = {
    "enabled", "name", "mode", "key", "token", "password", "user", "host", "url",
    "limit", "value", "type", "format", "path", "threshold", "max", "min",
}


def key_is_referenced(key: str, sources: dict[Path, str]) -> list[Path]:
    needle = f'"{key}"'
    alternate = f"'{key}'"
    return [path for path, text in sources.items()
            if needle in text or alternate in text]


def load_config(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {}
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    return yaml.safe_load(text) or {}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", help="config.yaml or config.json")
    parser.add_argument(
        "--keys", nargs="*", default=[],
        help="explicit dotted keys to audit (no config file needed)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--include-generic", action="store_true",
        help="also audit very generic key names (noisy)",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    candidates: list[str] = []
    if args.config:
        flat = flatten(load_config(Path(args.config)))
        candidates.extend(flat.keys())
    candidates.extend(args.keys)

    if not candidates:
        parser.error("provide a config file and/or --keys")

    sources = production_sources()
    findings = []
    for dotted in candidates:
        key = str(dotted).split(".")[-1].strip("[]0123456789")
        if not key:
            continue
        if key in _GENERIC and not args.include_generic:
            continue
        refs = key_is_referenced(key, sources)
        files = sorted(p.relative_to(REPO_ROOT).as_posix() for p in refs)
        consumers = [path for path in files if path not in _PLUMBING]
        findings.append({
            "key": dotted,
            "leaf": key,
            "referenced": bool(consumers),
            "declared_only": bool(files) and not consumers,
            "files": files,
            "consumers": consumers,
        })

    unread = [f for f in findings if not f["referenced"]]
    if args.json:
        print(json.dumps({"unread": unread, "read": findings}, indent=2))
    else:
        print(f"Audited {len(findings)} key(s); {len(unread)} not found in production code.\n")
        if unread:
            declared_only = [f for f in unread if f.get("declared_only")]
            never_seen = [f for f in unread if not f.get("files")]
            print("DECLARED BUT NOT CONSUMED (config_helpers/defaults only —"
                  " strongest removal candidates):")
            for item in sorted(declared_only, key=lambda f: f["key"]):
                print(f"  {item['key']}")
            print()
            print("NOT FOUND ANYWHERE (confirm the name before removing):")
            for item in sorted(never_seen, key=lambda f: f["key"]):
                print(f"  {item['key']}")
        print()
        print("Referenced:")
        for item in sorted(findings, key=lambda f: f["key"]):
            if item["referenced"]:
                print(f"  {item['key']}  <- {', '.join(item['files'][:2])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

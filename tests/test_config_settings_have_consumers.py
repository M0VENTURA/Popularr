"""Guard: every setting rendered on the Config page must be read somewhere.

Why this test exists
--------------------
The Last.fm Advanced settings (min_artist_plays, min_similarity_score,
max_similar_per_artist, max_albums_per_artist, recent_months, cache_ttl_hours,
retry_backoff, rate_limit_delay) sat on the Config page for a long time and
were plumbed into config_helpers' defaults dict — but no service ever read
them. Changing them had no effect, and nothing noticed because the schema,
the form and the defaults dict all agreed with each other.

This test cross-checks the schema against the code that actually consumes
configuration:

  * a plain key must appear as a string literal in service/route/helper code
    (excluding the schema itself and config_helpers' defaults plumbing);
  * a dotted key (``section.field``) is accepted when its SECTION name appears
    in consumer code (nested dicts are read by key path, not by the joined
    string);
  * a key absent from consumers is still accepted when it is read inside a
    ``config_helpers`` getter that consumer code calls.

A setting that fails all three is a control with no reader — dead UI.
"""
from __future__ import annotations

import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONSUMER_DIRS = ("helpers", "routes", "services", "api_clients", "db")
SKIP_FILES = {"config_schema.py", "config_helpers.py"}


def _schema_keys() -> list[str]:
    from helpers import config_schema as cs

    schema = getattr(cs, "SCHEMA", {})
    keys: list[str] = []
    for section in schema.values():
        for field in section:
            key = getattr(field, "key", "")
            if key:
                keys.append(str(key))
    return sorted(set(keys))


def _consumer_blob() -> str:
    parts: list[str] = []
    for d in CONSUMER_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if path.name in SKIP_FILES or "__pycache__" in path.parts:
                continue
            try:
                parts.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
    return "\n".join(parts)


def _helper_functions_reading(blob_helpers: str) -> dict[str, set[str]]:
    """Map key literal -> names of config_helpers functions that mention it."""
    mapping: dict[str, set[str]] = {}
    try:
        tree = ast.parse(blob_helpers)
    except SyntaxError:
        return mapping
    lines = blob_helpers.splitlines()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        segment = "\n".join(lines[node.lineno - 1 : node.end_lineno])
        for literal in re.findall(r'["\']([a-z][a-z0-9_]*)["\']', segment):
            mapping.setdefault(literal, set()).add(node.name)
    return mapping


def _is_alive(key: str, consumers: str, helpers_map: dict[str, set[str]]) -> bool:
    if "." in key:
        head = key.split(".", 1)[0]
        if f'"{head}"' in consumers or f"'{head}'" in consumers:
            return True
    if f'"{key}"' in consumers or f"'{key}'" in consumers:
        return True
    for fn in helpers_map.get(key, ()):
        if re.search(r"\b" + re.escape(fn) + r"\s*\(", consumers):
            return True
    return False


def test_every_config_setting_has_a_consumer() -> None:
    keys = _schema_keys()
    assert keys, "config schema produced no keys — the import path changed?"

    consumers = _consumer_blob()
    helpers_text = (ROOT / "helpers" / "config_helpers.py").read_text(
        encoding="utf-8", errors="ignore"
    )
    helpers_map = _helper_functions_reading(helpers_text)

    dead = [k for k in keys if not _is_alive(k, consumers, helpers_map)]
    assert not dead, (
        "Config settings with no reader (dead UI — remove from the schema or "
        "wire them up): " + ", ".join(dead)
    )


def test_no_known_dead_lastfm_settings_return() -> None:
    """The removed Last.fm Advanced knobs must not come back."""
    keys = set(_schema_keys())
    for dead in (
        "min_artist_plays",
        "min_similarity_score",
        "max_similar_per_artist",
        "max_albums_per_artist",
        "recent_months",
        "cache_ttl_hours",
        "rate_limit_delay",
    ):
        assert dead not in keys, f"{dead} is back in the config schema with no reader"

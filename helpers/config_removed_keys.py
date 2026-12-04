"""Config keys removed when Rating V2 became the only engine.

``save_config`` strips these before writing YAML, so an old config.yaml is
cleaned on its next save instead of carrying settings nothing reads.
"""

from __future__ import annotations

from typing import Any


def removed_config_keys() -> dict[str, tuple[str, ...]]:
    """section -> dotted paths that no longer exist."""
    keys: dict[str, list[str]] = {
        "rating_v2": ["enabled"],
        "popularity": [
            "velocity.enabled",
            "velocity.weight",
            "velocity.collision_damping",
            "velocity.collision_min_listens",
        ],
        "single_detection": ["star_resync.albums_per_batch"],
    }
    try:
        from helpers.config_schema import (
            _SINGLE_DETECTION_FIELDS,
            _V1_SINGLE_DETECTION_GROUPS,
        )

        for field in _SINGLE_DETECTION_FIELDS:
            if field.group in _V1_SINGLE_DETECTION_GROUPS:
                keys["single_detection"].append(str(field.key))
    except Exception:
        pass
    return {section: tuple(dict.fromkeys(paths)) for section, paths in keys.items()}


def _drop(block: dict[str, Any], dotted: str) -> None:
    parts = dotted.split(".")
    current: Any = block
    parents: list[tuple[dict[str, Any], str]] = []
    for part in parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            return
        parents.append((current, part))
        current = nxt
    current.pop(parts[-1], None)
    # Remove now-empty parents, innermost first.
    for parent, part in reversed(parents):
        child = parent.get(part)
        if isinstance(child, dict) and not child:
            parent.pop(part, None)


def purge_removed_config_keys(config: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *config* without the removed Rating-V1 settings."""
    if not isinstance(config, dict):
        return config
    import copy

    cleaned = copy.deepcopy(config)
    for section, paths in removed_config_keys().items():
        block = cleaned.get(section)
        if not isinstance(block, dict):
            continue
        for dotted in paths:
            _drop(block, dotted)
        if not block:
            cleaned.pop(section, None)
    return cleaned

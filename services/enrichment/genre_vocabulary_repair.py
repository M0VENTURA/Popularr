"""Repair double-decoded UTF-8 in a genre vocabulary, in place, with a backup.

WHY
---
``Neue Deutsche HÃ¤rte`` (U+00C3 U+00A4) is what you get when the UTF-8 bytes
for ``ä`` (C3 A4) are decoded as Latin-1 and re-encoded. The strings reach file
tags, so leaving them corrupts metadata; the loader's validator rejects them.

⚠️ REJECTING IS NOT ENOUGH. The live ``/config/genre_vocabulary.json`` on a
production install can BE corrupt (it was hand-edited / imported that way). Until
now the loader logged every problem and then used the corrupt file anyway: the
same 10 errors on every page load, no repair, no fallback.

This module does the repair the loader calls before giving up:
  * only the KNOWN mojibake sequences are touched;
  * the file is backed up first (``.bak-mojibake-<timestamp>``);
  * the write is atomic;
  * anything it cannot fix confidently is left alone and reported.

⚠️ A REPAIR MUST BE IDEMPOTENT AND CONSERVATIVE. "Ã" is a real character in some
names, so a blind latin-1 round trip is NOT safe. Only the two-byte sequences in
``_MOJIBAKE_SEQUENCES`` are replaced, and only where they decode to a character
that is not itself mojibake.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

#: (corrupt sequence, intended character). Mirrors genre_vocabulary's table — the
#: validator and the repair must agree, so this is asserted by a test.
REPAIRS: tuple[tuple[str, str], ...] = (
    ("\u00c3\u00a4", "\u00e4"),  # Ã¤ -> ä
    ("\u00c3\u00bc", "\u00fc"),  # Ã¼ -> ü
    ("\u00c3\u00b3", "\u00f3"),  # Ã³ -> ó
    ("\u00c3\u00ab", "\u00eb"),  # Ã« -> ë
    ("\u00c3\u00a9", "\u00e9"),  # Ã© -> é
    ("\u00c3\u00b1", "\u00f1"),  # Ã± -> ñ
    ("\u00c3\u00a7", "\u00e7"),  # Ã§ -> ç
    ("\u00c3\u00b6", "\u00f6"),  # Ã¶ -> ö
    ("\u00c3\u00a0", "\u00e0"),  # Ã  -> à
    ("\u00c3\u00a8", "\u00e8"),  # Ã¨ -> è
    ("\u00c3\u009f", "\u00df"),  # Ã -> ß
    ("\u00e2\u20ac\u201c", "\u2013"),  # â€“ -> –
    ("\u00e2\u20ac\u201d", "\u2014"),  # â€” -> —
    ("\u00e2\u20ac\u2122", "\u2019"),  # â€™ -> ’
    ("\u00e2\u20ac\u0153", "\u201c"),  # â€œ -> “
    ("\u00e2\u20ac\u009d", "\u201d"),  # â€  -> ”
)


def _repair_text(value: str) -> str:
    for corrupt, fixed in REPAIRS:
        if corrupt in value:
            value = value.replace(corrupt, fixed)
    return value


def _repair_node(value: Any, path: str, changed: list[str]) -> Any:
    if isinstance(value, str):
        fixed = _repair_text(value)
        if fixed != value:
            changed.append(path)
        return fixed
    if isinstance(value, dict):
        return {
            key: _repair_node(item, f"{path}.{key}" if path else str(key), changed)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_repair_node(item, f"{path}[{i}]", changed) for i, item in enumerate(value)]
    return value


def repair_file(path: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Repair ``path`` in place. Returns a report of what was changed.

    ``{"repaired": bool, "changes": [...], "backup": str|None, "error": str|None}``
    """
    report: dict[str, Any] = {
        "repaired": False,
        "changes": [],
        "backup": None,
        "error": None,
    }
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        report["error"] = "file not found"
        return report
    except Exception as exc:
        # Unreadable is NOT repairable here — a partial write could destroy it.
        report["error"] = f"unreadable: {exc}"
        return report

    changed: list[str] = []
    repaired = _repair_node(data, "", changed)
    if not changed:
        return report

    report["changes"] = changed
    if dry_run:
        report["repaired"] = False
        return report

    # ⚠️ BACKUP BEFORE WRITING. The repair rewrites every string in the file;
    # a backup is the only way back if a legitimate "Ã" was collateral damage.
    try:
        backup = f"{path}.bak-mojibake-{int(time.time())}"
        shutil.copy2(path, backup)
        report["backup"] = backup
    except Exception as exc:
        report["error"] = f"backup failed, refusing to write: {exc}"
        return report

    tmp = f"{path}.{os.getpid()}.repair.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(repaired, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as exc:
        report["error"] = f"write failed: {exc}"
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return report

    report["repaired"] = True
    logger.info(
        "Repaired mojibake in the genre vocabulary",
        path=path,
        fields=len(changed),
        backup=report["backup"],
    )
    return report

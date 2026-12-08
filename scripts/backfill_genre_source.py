"""Backfill ``genre_source`` for rows the pipeline has never provenance-stamped.

WHY THIS EXISTS
---------------
The genre report showed 51,174 rows (74%) with an EMPTY ``genre_source`` against
only 18,365 ``popularr_generated``. That made coverage unmeasurable: a row with
no source could be "never processed", "processed and produced no evidence", or a
legacy file value — and the report could not tell them apart.

The resync deliberately does NOT stamp a source on a row with no provider
evidence (see ``genre_resync_service`` — stamping it would make a
never-processed row indistinguishable from deliberate output). So the NULL
population is expected; what was missing was a way to LABEL it so coverage has a
denominator.

WHAT THIS DOES
--------------
Classifies every row with an empty ``genre_source`` into exactly one bucket and
stamps it:

  * ``original_file`` — has a non-empty ``genres`` value but NO provider
    evidence in any allowlisted column. The genres came from the file/import,
    not from this pipeline.
  * ``no_data`` — no ``genres`` and no provider evidence at all. Genuinely
    nothing to attribute.
  * ``user_manual`` — the row HAS manual genres. Instrumented separately because
    a genuine user edit must never be reclassified as machine output.

Rows that already carry a source are left untouched, so this is idempotent and
safe to re-run.

⚠️ ADVISORY LABELLING ONLY. This writes provenance, never a genre value. It does
not change any ``genres``, and it cannot make a row look "generated" when it was
not: ``original_file`` means exactly "this value did not come from the pipeline".

Usage::

    python -m scripts.backfill_genre_source            # report only
    python -m scripts.backfill_genre_source --apply    # write the labels
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from db.engine import db_session

logger = logging.getLogger(__name__)

#: Allowlisted provider columns. A row is only ``original_file`` when NONE of
#: these has a value — otherwise the resync would (correctly) own it.
_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "musicbrainz_genres",
    "discogs_genres",
    "listenbrainz_genres",
    "wikidata_genres",
    "audiodb_genres",
)


def _has_value(raw: Any) -> bool:
    """True when a stored genre column carries real content.

    ``[]`` / ``{}`` / ``'null'`` / whitespace are all "empty" as far as the
    resync's own ``_has_value`` is concerned, so they count as no evidence here
    too — otherwise a row with ``'[]'`` would be labelled ``original_file`` and
    then never picked up by a later resync.
    """
    if raw is None:
        return False
    if isinstance(raw, (list, tuple, set, dict)):
        return bool(raw)
    return str(raw).strip().lower() not in {"", "[]", "{}", "null", "none", "—"}


def classify_unsourced(*, limit: int | None = None) -> dict[str, Any]:
    """Bucket every row whose ``genre_source`` is empty. Read-only.

    Returns ``{"total", "original_file", "no_data", "user_manual", "sample"}``.
    """
    columns = ", ".join(_EVIDENCE_COLUMNS)
    sql = (
        "SELECT id, genres, manual_genres, " + columns + " FROM tracks "
        "WHERE COALESCE(TRIM(genre_source), '') = ''"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"

    with db_session() as session:
        rows = session.execute(text(sql)).mappings().all() or []

    buckets: dict[str, list[str]] = {
        "original_file": [],
        "no_data": [],
        "user_manual": [],
    }
    for row in rows:
        track_id = str(row.get("id") or "").strip()
        if not track_id:
            continue
        # A genuine user edit is labelled as such, never as machine output.
        if _has_value(row.get("manual_genres")):
            buckets["user_manual"].append(track_id)
            continue
        if any(_has_value(row.get(column)) for column in _EVIDENCE_COLUMNS):
            # Provider evidence exists — the resync owns this row; do NOT
            # pre-empt it with a provenance label it would have to undo.
            continue
        if str(row.get("genres") or "").strip():
            buckets["original_file"].append(track_id)
        else:
            buckets["no_data"].append(track_id)

    return {
        "total": len(rows),
        "original_file": len(buckets["original_file"]),
        "no_data": len(buckets["no_data"]),
        "user_manual": len(buckets["user_manual"]),
        "sample": {
            name: ids[:5] for name, ids in buckets.items() if ids
        },
        "_ids": buckets,
    }


def backfill_genre_source(*, dry_run: bool = True) -> dict[str, Any]:
    """Classify and (unless ``dry_run``) stamp unsourced rows. Idempotent."""
    result = classify_unsourced()
    ids = result.pop("_ids", {})

    if dry_run:
        result["applied"] = 0
        result["dry_run"] = True
        return result

    applied = 0
    # ``original_file`` / ``no_data`` are the machine-origin labels. A row with
    # manual genres is stamped ``user_manual`` so the resync protects it.
    labels = {
        "original_file": "original_file",
        "no_data": "no_data",
        "user_manual": "user_manual",
    }
    with db_session() as session:
        for bucket, label in labels.items():
            track_ids = ids.get(bucket) or []
            for start in range(0, len(track_ids), 1000):
                chunk = track_ids[start : start + 1000]
                session.execute(
                    text(
                        "UPDATE tracks SET genre_source = :label "
                        "WHERE CAST(id AS TEXT) = :id "
                        "  AND COALESCE(TRIM(genre_source), '') = ''"
                    ),
                    [{"label": label, "id": track_id} for track_id in chunk],
                )
                applied += len(chunk)
        session.commit()

    result["applied"] = applied
    result["dry_run"] = False
    # ⚠️ ``logging`` (stdlib), not structlog: it accepts NO keyword arguments.
    # Passing them raised "Logger._log() got an unexpected keyword argument",
    # which fails at the very END — after every label has been written.
    logger.info(
        "Genre source backfill complete: applied=%s total=%s original_file=%s "
        "no_data=%s user_manual=%s",
        applied,
        result["total"],
        result["original_file"],
        result["no_data"],
        result["user_manual"],
    )
    return result


def main() -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply", action="store_true", help="write the provenance labels"
    )
    args = parser.parse_args()
    print(json.dumps(backfill_genre_source(dry_run=not args.apply), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
